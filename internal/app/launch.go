package app

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/auth"
	"cogcraft.top/launcher/internal/banstate"
	"cogcraft.top/launcher/internal/delstate"
	"cogcraft.top/launcher/internal/jvm"
	"cogcraft.top/launcher/internal/launch"
	"cogcraft.top/launcher/internal/logging"
	"cogcraft.top/launcher/internal/manifest"
	"cogcraft.top/launcher/internal/pipeline"
	"cogcraft.top/launcher/internal/platform"
	"cogcraft.top/launcher/internal/redact"
	"cogcraft.top/launcher/internal/store"
)

// ── 单并发闸门（对应 1.x self._busy：同一时间只允许一个准备/启动任务）──

func (a *App) tryBusy() bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.busy {
		return false
	}
	a.busy = true
	return true
}

func (a *App) releaseBusy() {
	a.mu.Lock()
	a.busy = false
	a.runCancel = nil
	a.mu.Unlock()
}

// ── launch / start / cancel（对齐 1.x）──

func (a *App) blockedByBanOrDelete() map[string]any {
	if info := banstate.Load(a.dataDir); info != nil {
		return map[string]any{"ok": false, "banned": true, "error": a.BanErrorText(info), "ban": info}
	}
	if info := delstate.Load(a.dataDir); info != nil {
		return map[string]any{"ok": false, "deleting": true, "error": a.DeleteErrorText(info), "deleting_info": info}
	}
	return nil
}

// QQ 绑定闸门：没登录、没绑定、查不到状态一律不放行（查不到宁可让玩家重试，
// 也不能因为一次网络抖动就放行）。登录过期/没登录的原话直接透出来，别用统一话术盖掉。
// 前端置灰只是体验，直接调 RPC 绕不过这一道 —— 准备资源和启动游戏都走它。
func (a *App) requireQQBound(fallback string) map[string]any {
	st := a.AuthBindStatus()
	ok, _ := st["ok"].(bool)
	bound, _ := st["bound"].(bool)
	if ok && bound {
		return nil
	}
	reason, _ := st["error"].(string)
	if reason == "" {
		reason = fallback
	}
	return map[string]any{"ok": false, "error": reason}
}

// Launch 不检查文件，直接启动（界面「已就绪」状态下调用）。
func (a *App) Launch() map[string]any {
	if r := a.blockedByBanOrDelete(); r != nil {
		return r
	}
	if r := a.requireQQBound("还没绑定 QQ，把引导里的绑定做完再启动游戏。"); r != nil {
		return r
	}
	if !a.LoaderReady() {
		logging.Infof("launch", "加载器没装好，先补齐再启动")
		return a.Start()
	}
	if !a.tryBusy() {
		return map[string]any{"ok": false, "error": "任务已在进行中"}
	}
	go a.launchWrapper()
	return map[string]any{"ok": true}
}

func (a *App) launchWrapper() {
	defer a.releaseBusy()
	defer func() {
		if rec := recover(); rec != nil {
			logging.Errorf("launch", "panic: %v", rec)
			a.Emit("error", map[string]any{"text": fmt.Sprint(rec)})
		}
	}()
	java, err := store.FindJava(ptrStr(a.Settings().JavaPath))
	if err != nil {
		a.Emit("error", map[string]any{"text": err.Error()})
		return
	}
	a.launchNow(java)
}

// Start 下载/校验 + 启动。没绑定 QQ 连准备资源都不让做。
func (a *App) Start() map[string]any {
	if r := a.blockedByBanOrDelete(); r != nil {
		return r
	}
	if r := a.requireQQBound("还没绑定 QQ，先在账号面板绑定 QQ 号再准备游戏资源。"); r != nil {
		return r
	}
	if !a.tryBusy() {
		return map[string]any{"ok": false, "error": "任务已在进行中"}
	}
	a.Emit("phase", map[string]any{"phase": "prepare", "text": "开始检查"})
	go a.startWorker()
	return map[string]any{"ok": true}
}

func (a *App) startWorker() {
	defer a.releaseBusy()
	defer func() {
		if rec := recover(); rec != nil {
			logging.Errorf("start", "panic: %v", rec)
			a.Emit("error", map[string]any{"text": fmt.Sprint(rec)})
		}
	}()
	java, err := store.FindJava(ptrStr(a.Settings().JavaPath))
	if err != nil {
		a.Emit("error", map[string]any{"text": err.Error()})
		return
	}
	mf := a.EffectiveManifest()
	if mf == nil {
		a.Emit("error", map[string]any{"text": "还没有拉到客户端清单，稍等几秒再试"})
		return
	}
	ctx, cancel := context.WithCancel(context.Background())
	a.mu.Lock()
	a.runCancel = cancel
	a.mu.Unlock()
	defer cancel()

	family := a.VariantFamily()
	if family == "" {
		family = "full"
	}
	vid := a.ResolveVariantID(family, mf)
	a.mu.RLock()
	cache := copyCache(a.fileCache)
	a.mu.RUnlock()
	pipe, err := pipeline.New(pipeline.Options{
		GameDir:   a.GameDir(),
		Manifest:  mf,
		VariantID: vid,
		Tier:      a.Tier(),
		JavaExe:   java,
		Cache:     cache,
		Emit: func(step string, pct float64, msg string) {
			a.Emit("progress", map[string]any{
				"step": step, "pct": pct, "text": msg, "label": pipeline.StepLabels[step],
			})
		},
		Logf: logging.Infof,
		// InstallLoader 未接（loader 安装器改写还没移植）：加载器没装时 stepLoader 会报明确错误
	})
	if err != nil {
		a.Emit("error", map[string]any{"text": err.Error()})
		return
	}
	report, err := pipe.EnsureAll(ctx)
	if err != nil {
		if errors.Is(err, pipeline.ErrCancelled) {
			a.Emit("phase", map[string]any{"phase": "idle", "text": "已取消"})
			return
		}
		a.Emit("error", map[string]any{"text": err.Error()})
		return
	}
	a.Emit("progress", map[string]any{
		"step": "done", "pct": 1.0,
		"text":  fmt.Sprintf("准备完成（%.1f 秒）", report["total"]),
		"label": "准备完成",
	})
	a.launchNow(java)
}

// Cancel 界面上的「取消」：把正在跑的安装步骤掐掉。
func (a *App) Cancel() map[string]any {
	a.mu.Lock()
	c := a.runCancel
	a.mu.Unlock()
	if c != nil {
		c()
	}
	return map[string]any{"ok": true}
}

// ── 真正的启动（对齐 1.x _launch_now）──

func (a *App) purgeMods(gameDir string, rels []string) []string {
	stamp := time.Now().Format("20060102_150405")
	trash := filepath.Join(gameDir, ".cogcraft", "removed", stamp)
	var moved []string
	for _, rel := range rels {
		src := filepath.Join(gameDir, filepath.FromSlash(rel))
		dst := filepath.Join(trash, filepath.FromSlash(rel))
		if err := os.MkdirAll(filepath.Dir(dst), 0o755); err != nil {
			continue
		}
		if err := platform.RenameRetry(src, dst); err != nil {
			logging.Warnf("launch", "移走 %s 失败: %v", rel, err)
			continue
		}
		moved = append(moved, rel)
	}
	return moved
}

func baseNames(list []string, n int) string {
	if len(list) > n {
		list = list[:n]
	}
	out := make([]string, 0, len(list))
	for _, x := range list {
		out = append(out, filepath.Base(x))
	}
	return strings.Join(out, "、")
}

func (a *App) bumpLaunchCount() {
	a.mu.Lock()
	a.settings.LaunchCount++
	a.saveSettingsLocked()
	a.mu.Unlock()
}

func (a *App) launchNow(java string) {
	if info := banstate.Load(a.dataDir); info != nil {
		a.Emit("error", map[string]any{"text": a.BanErrorText(info), "banned": true})
		return
	}
	if info := delstate.Load(a.dataDir); info != nil {
		a.Emit("error", map[string]any{"text": a.DeleteErrorText(info), "deleting": true})
		return
	}

	a.mu.RLock()
	hw := a.hw
	benchRes := a.benchRes
	memCfg := a.settings.MemoryMB
	autoJoin := a.settings.AutoJoin
	windowed := a.settings.Windowed
	boostNext := a.settings.BoostPriorityNext
	a.mu.RUnlock()

	family := a.VariantFamily()
	if family == "" {
		family, _ = jvm.RecommendVariant(hw, benchRes)
	}
	rec := jvm.Recommend(hw, family, memCfg, benchRes)
	xmx, _ := rec["xmx_mb"].(int)
	jvmArgs, _ := rec["jvm_args"].([]string)

	srv := a.ServerChoice()
	addr := ""
	if aj, _ := srv["auto_join"].(bool); aj && autoJoin {
		addr, _ = srv["address"].(string)
	}

	mf := a.EffectiveManifest()
	if mf == nil {
		a.Emit("error", map[string]any{"text": "还没有拉到客户端清单"})
		return
	}
	loaderID := a.LoaderID()

	cred := auth.EnsureValid(context.Background(), a.dataDir, a.manifest)
	if cred == nil {
		a.Emit("phase", map[string]any{"phase": "need_login", "text": "账号登录已失效，请重新登录后再启动"})
		return
	}

	gd := a.GameDir()
	logging.Infof("launch", "资源目录=%s 加载器=%s", gd, loaderID)

	if v := manifest.PickVariant(mf, a.ResolveVariantID(family, mf), a.Tier()); v != nil {
		if junk := manifest.ExtraMods(v, gd); len(junk) > 0 {
			if moved := a.purgeMods(gd, junk); len(moved) > 0 {
				logging.Infof("launch", "移出清单外模组 %d 个：%s", len(moved), baseNames(moved, 6))
				more := ""
				if len(moved) > 4 {
					more = fmt.Sprintf(" 等 %d 个", len(moved))
				}
				a.Emit("notice", map[string]any{
					"text": fmt.Sprintf("已移出 %d 个清单外的模组（%s%s），整合包自带所需功能，不需要自己加", len(moved), baseNames(moved, 4), more),
				})
			}
		}
		if need := manifest.MissingMods(v, gd); len(need) > 0 {
			logging.Infof("launch", "拦下启动：mods/ 缺 %d 个模组（%s）", len(need), baseNames(need, 3))
			a.Emit("error", map[string]any{
				"text": fmt.Sprintf("还差 %d 个模组没准备好（%s），先点「开始准备」再进游戏", len(need), baseNames(need, 3)),
			})
			return
		}
	}

	extraJVM := auth.YggdrasilArgs(a.manifest)
	extraJVM = append(extraJVM, jvmArgs...)
	extraJVM = append(extraJVM, mf.JVM.ExtraArgs...)

	opts := launch.Options{
		PlayerName:      cred.PlayerName,
		UUID:            cred.UUID,
		AccessToken:     cred.AccessToken,
		UserType:        "mojang",
		MaxMemoryMB:     xmx,
		ServerAddress:   addr,
		LauncherVersion: Version,
		ExtraJVM:        extraJVM,
	}
	if platform.IsWindows() && windowed {
		// Windows 默认窗口化启动：给 --width/--height 触发 has_custom_resolution
		opts.Width, opts.Height = 1280, 720
	}
	cmd, _, err := launch.BuildCommand(gd, loaderID, java, opts)
	if err != nil {
		a.Emit("error", map[string]any{"text": err.Error()})
		return
	}

	a.Emit("phase", map[string]any{"phase": "launching", "text": "正在启动游戏…"})
	errPath := filepath.Join(a.dataDir, "game-stderr.log")
	var logFile *os.File
	if f, ferr := os.Create(errPath); ferr == nil {
		logFile = f
	}
	logging.Infof("launch", "%s", redact.Text(strings.Join(cmd, " ")))

	c := exec.CommandContext(context.Background(), cmd[0], cmd[1:]...)
	c.Dir = gd
	platform.HideWindow(c)
	if logFile != nil {
		c.Stdout = logFile
		c.Stderr = logFile
	}
	startedAt := time.Now().Unix()
	if err := c.Start(); err != nil {
		if logFile != nil {
			logFile.Close()
		}
		a.Emit("error", map[string]any{"text": "启动游戏失败：" + err.Error()})
		return
	}
	a.mu.Lock()
	a.gameRunning = true
	a.lastCrash = nil
	a.mu.Unlock()
	a.Emit("phase", map[string]any{"phase": "running", "text": "游戏已启动"})

	if platform.IsWindows() && boostNext {
		ok := platform.BoostPriority(c.Process.Pid)
		a.mu.Lock()
		a.settings.BoostPriorityNext = false
		a.saveSettingsLocked()
		a.mu.Unlock()
		logging.Infof("launch", "1%% low 偏低 → 本次启动提高进程优先级：%v", ok)
	}
	a.bumpLaunchCount()

	werr := c.Wait()
	if logFile != nil {
		logFile.Close()
	}
	a.mu.Lock()
	a.gameRunning = false
	a.mu.Unlock()
	code := 0
	if werr != nil {
		var ee *exec.ExitError
		if errors.As(werr, &ee) {
			code = ee.ExitCode()
		} else {
			code = -1
		}
	}
	if code != 0 {
		if b, err := os.ReadFile(errPath); err == nil && len(b) > 0 {
			tail := string(b)
			if len(tail) > 4000 {
				tail = tail[len(tail)-4000:]
			}
			logging.Infof("launch", "退出码 %d，子进程输出尾巴：\n%s", code, tail)
		}
	}

	if code != 0 {
		if rep := a.buildCrashExport(&code, startedAt); rep != nil {
			a.mu.Lock()
			a.lastCrash = rep
			a.mu.Unlock()
			logging.Infof("crash", "捕获崩溃现场：%s · %s（%s）", rep.Kind, rep.Reason, rep.Name)
		}
	}

	oom := jvm.ScanLogForOOM(filepath.Join(a.GameDir(), "logs", "latest.log"), 0)
	text := fmt.Sprintf("游戏已退出（代码 %d）", code)
	if code != 0 {
		text = fmt.Sprintf("启动失败（代码 %d）· 详细原因见 launcher.log", code)
	}
	payload := map[string]any{"phase": "exited", "code": code, "text": text}
	if code != 0 {
		payload["elapsed_s"] = int(time.Now().Unix() - startedAt)
	}
	a.mu.RLock()
	cr := a.lastCrash
	a.mu.RUnlock()
	if code != 0 && cr != nil {
		ck, _ := cr.Kind, cr.Reason
		if ck != "" && ck != "unknown" {
			text = fmt.Sprintf("游戏崩溃了：%s · %s", ck, cr.Reason)
			payload["text"] = text
		} else if ck != "" {
			payload["text"] = "游戏意外退出，未识别到具体原因 · 可把崩溃日志另存后发给管理员"
		}
		payload["crash"] = map[string]any{"kind": cr.Kind, "reason": cr.Reason, "name": cr.Name}
	}
	if oom != nil {
		if kind, _ := oom["kind"].(string); kind == "heap" {
			nxt, msg := jvm.NextXmxTry(xmx, hw, 0)
			payload["oom"] = "heap"
			payload["suggest_mb"] = nxt
			payload["text"] = msg
		} else {
			payload["oom"] = "system"
			payload["text"] = "系统可用内存不足，建议关闭其它程序或改用流畅版"
		}
	}
	a.Emit("phase", payload)
}
