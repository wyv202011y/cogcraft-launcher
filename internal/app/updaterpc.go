package app

import (
	"context"
	"fmt"
	"math"
	"os"
	"strconv"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/logging"
	"cogcraft.top/launcher/internal/manifest"
	"cogcraft.top/launcher/internal/platform"
	"cogcraft.top/launcher/internal/store"
	"cogcraft.top/launcher/internal/timex"
	"cogcraft.top/launcher/internal/update"
)

// FallbackDownloadURL 手动下载兜底页：官网 /client/ 是没有首页的静态目录（nginx 403），
// 指向 GitHub Release。
const FallbackDownloadURL = "https://github.com/wyv202011y/cogcraft-launcher/releases/latest"

func watchInterval() time.Duration {
	s := strings.TrimSpace(os.Getenv("COGCRAFT_UPDATE_INTERVAL"))
	if s != "" {
		if n, err := strconv.Atoi(s); err == nil && n > 0 {
			return time.Duration(n) * time.Second
		}
	}
	return 300 * time.Second
}

func copyMap(in map[string]any) map[string]any {
	out := make(map[string]any, len(in))
	for k, v := range in {
		out[k] = v
	}
	return out
}

func defaultSUState() map[string]any {
	return map[string]any{
		"phase": "idle", "pct": 0.0, "text": "", "ready": false,
		"version": "", "error": nil,
	}
}

// ── 更新检查（check_updates / get_update / check_updates_async / start_update_watch）──

// CheckUpdates 检查「启动器本体」和「游戏文件」两侧是否有更新。
// 绝不抛异常、绝不阻塞启动：拉不到元数据就是「这次没查到」，界面照常能进游戏。
// refresh=true 会带条件头重拉一次清单（运行中定时轮询走这条路）。
func (a *App) CheckUpdates(force, refresh bool) map[string]any {
	a.mu.RLock()
	cached := a.updRes
	a.mu.RUnlock()
	if cached != nil && !force && !refresh {
		return cached
	}

	a.mu.Lock()
	a.updChecking = true
	a.mu.Unlock()
	defer func() {
		if rec := recover(); rec != nil {
			logging.Errorf("update", "检查更新 panic: %v", rec)
			a.mu.Lock()
			a.updChecking = false
			a.mu.Unlock()
		}
	}()

	res := map[string]any{"launcher": nil, "files": nil, "checked_at": time.Now().Unix()}

	if refresh {
		ctx, cancel := context.WithTimeout(context.Background(), manifestFetchTimeout)
		fresh, err := manifest.Fetch(ctx, ManifestURL, manifestFetchTimeout, a.dataDir, true)
		cancel()
		switch {
		case err != nil:
			res["manifest_changed"] = false
			logging.Warnf("update", "刷新清单失败（沿用旧清单）: %v", err)
		case fresh.NotModified:
			res["manifest_changed"] = false
		default:
			if verr := manifest.Validate(fresh); verr != nil {
				res["manifest_changed"] = false
				logging.Warnf("update", "刷新清单校验失败: %v", verr)
			} else {
				a.mu.Lock()
				a.manifest = fresh
				a.manifestErr = ""
				a.mu.Unlock()
				res["manifest_changed"] = true
				logging.Infof("update", "清单已更新：%s", fresh.Updated)
			}
		}
	}

	// 启动器本体
	a.mu.RLock()
	mfNow := a.manifest
	a.mu.RUnlock()
	channel := "stable"
	if mfNow != nil && strings.TrimSpace(mfNow.Channel) != "" {
		channel = mfNow.Channel
	}
	ctx, cancel := context.WithTimeout(context.Background(), 12*time.Second)
	meta, err := update.FetchMeta(ctx, LauncherMetaURL, 8*time.Second)
	cancel()
	if err != nil {
		res["launcher"] = map[string]any{
			"available": false, "current": Version,
			"error": fmt.Sprintf("暂时查不到更新（%v）", err),
		}
		a.mu.Lock()
		a.updLa = nil
		a.mu.Unlock()
		logging.Warnf("update", "检查启动器更新失败: %v", err)
	} else {
		la := update.Check(meta, Version, "", channel)
		res["launcher"] = la
		a.mu.Lock()
		a.updLa = la
		a.mu.Unlock()
	}

	// 游戏文件（和真正安装时同一套口径：目录、清单、变体都按当前模式取）
	if mf := a.EffectiveManifest(); mf != nil {
		if v := manifest.PickVariant(mf, a.ResolveVariantID(a.VariantFamily(), mf), a.Tier()); v != nil {
			a.mu.RLock()
			cache := copyCache(a.fileCache)
			a.mu.RUnlock()
			plan := manifest.PlanSync(v, a.GameDir(), false, cache)
			if plan.Hashed > 0 {
				a.mu.Lock()
				a.fileCache = cache
				a.saveCacheLocked()
				a.mu.Unlock()
			}
			res["files"] = map[string]any{
				"changed":          len(plan.Download),
				"removed":          len(plan.Delete),
				"bytes":            plan.BytesNeeded,
				"ready":            len(plan.Ready),
				"manifest_updated": mf.Updated,
			}
		}
	}

	a.mu.Lock()
	a.updChecking = false
	a.updRes = res
	a.mu.Unlock()
	a.Emit("update", res)
	return res
}

// GetUpdate 纯读上一次的检查结果，不发起任何网络请求。
func (a *App) GetUpdate() map[string]any {
	a.mu.RLock()
	defer a.mu.RUnlock()
	return map[string]any{"checking": a.updChecking, "update": a.updRes}
}

// CheckUpdatesAsync 真检查丢后台，立刻返回。
func (a *App) CheckUpdatesAsync(force bool) map[string]any {
	a.mu.Lock()
	if a.updRes != nil && !force {
		a.mu.Unlock()
		return map[string]any{"ok": true, "cached": true}
	}
	if a.updChecking {
		a.mu.Unlock()
		return map[string]any{"ok": true, "pending": true}
	}
	a.updChecking = true
	a.mu.Unlock()
	go func() {
		defer func() {
			if rec := recover(); rec != nil {
				logging.Errorf("update", "后台检查更新 panic: %v", rec)
				a.mu.Lock()
				a.updChecking = false
				a.mu.Unlock()
			}
		}()
		a.CheckUpdates(force, false)
	}()
	return map[string]any{"ok": true, "pending": true}
}

// StartUpdateWatch 起常驻后台循环：每隔 COGCRAFT_UPDATE_INTERVAL（默认 300s）带条件头重查一次。
func (a *App) StartUpdateWatch() map[string]any {
	iv := watchInterval()
	a.mu.Lock()
	if a.watchOn {
		a.mu.Unlock()
		return map[string]any{"ok": true, "already": true, "interval": int(iv.Seconds())}
	}
	ctx, cancel := context.WithCancel(context.Background())
	a.watchOn = true
	a.watchCancel = cancel
	a.mu.Unlock()

	go func() {
		defer func() {
			a.mu.Lock()
			a.watchOn = false
			a.watchCancel = nil
			a.mu.Unlock()
			cancel()
		}()
		logging.Infof("update", "定时检查已启动，间隔 %d 秒", int(iv.Seconds()))
		for {
			if err := timex.Sleep(ctx, iv); err != nil {
				return
			}
			func() {
				defer func() {
					if rec := recover(); rec != nil {
						logging.Errorf("update", "定时检查 panic: %v", rec)
					}
				}()
				a.CheckUpdates(true, true)
			}()
		}
	}()
	return map[string]any{"ok": true, "interval": int(iv.Seconds())}
}

// ── 自更新（update_capability / prepare_update / get_update_progress / apply_update）──

// UpdateCapability 这台机器能不能自动更新；不能时把原因原样告诉玩家。
func (a *App) UpdateCapability() map[string]any {
	pf := update.Preflight()
	out := map[string]any{"ok": pf.OK, "reason": pf.Reason}
	if !pf.OK {
		out["fallback_url"] = FallbackDownloadURL
	}
	return out
}

// PrepareUpdate 点「更新」：后台下载 + 解压，立刻返回，进度靠 get_update_progress 轮询。
func (a *App) PrepareUpdate() map[string]any {
	a.mu.RLock()
	la := a.updLa
	a.mu.RUnlock()
	if la == nil || la.Pkg == nil {
		return map[string]any{"ok": false, "error": "没有可用的更新包"}
	}
	pf := update.Preflight()
	if !pf.OK {
		reason := pf.Reason
		if reason == "" {
			reason = "当前环境不支持自动更新"
		}
		return map[string]any{"ok": false, "error": reason,
			"fallback": true, "fallback_url": FallbackDownloadURL}
	}
	a.mu.Lock()
	if a.suRunning {
		a.mu.Unlock()
		return map[string]any{"ok": true, "already": true}
	}
	a.suRunning = true
	a.suState = map[string]any{
		"phase": "downloading", "pct": 0.0, "text": "准备下载…",
		"ready": false, "version": la.Latest, "error": nil,
	}
	st := copyMap(a.suState)
	a.mu.Unlock()
	a.Emit("selfupdate", st)
	go a.prepareUpdateWorker(*la.Pkg, la.Latest)
	return map[string]any{"ok": true}
}

func (a *App) prepareUpdateWorker(pkg update.Pkg, version string) {
	defer func() {
		a.mu.Lock()
		a.suRunning = false
		a.mu.Unlock()
		if rec := recover(); rec != nil {
			logging.Errorf("selfupdate", "准备更新 panic: %v", rec)
			a.suFail(fmt.Errorf("内部错误: %v", rec))
		}
	}()
	setp := func(phase string, pct float64, text string) {
		a.mu.Lock()
		if a.suState == nil {
			a.suState = defaultSUState()
		}
		a.suState["phase"] = phase
		a.suState["pct"] = math.Round(pct*1000) / 1000
		a.suState["text"] = text
		st := copyMap(a.suState)
		a.mu.Unlock()
		a.Emit("selfupdate", st)
	}

	root := update.InstallRoot()
	if root == "" {
		a.suFail(fmt.Errorf("找不到启动器所在的安装目录"))
		return
	}
	dl := update.DownloadDir(root)
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Minute)
	defer cancel()

	zipPath, err := update.DownloadPkg(ctx, pkg, dl, func(pct float64, text string) {
		setp("downloading", pct*0.88, text) // 下载占前 88%
	})
	if err != nil {
		a.suFail(err)
		return
	}
	setp("unpacking", 0.92, "解开更新包…")
	if _, err := update.Unpack(zipPath, root); err != nil {
		_ = os.Remove(zipPath)
		a.suFail(err)
		return
	}
	_ = os.Remove(zipPath) // 60MB 的包别留在玩家盘上

	a.mu.Lock()
	if a.suState == nil {
		a.suState = defaultSUState()
	}
	a.suState["phase"] = "ready"
	a.suState["pct"] = 1.0
	a.suState["ready"] = true
	a.suState["version"] = version
	a.suState["text"] = fmt.Sprintf("新版本 %s 已就绪", version)
	a.suState["error"] = nil
	st := copyMap(a.suState)
	a.mu.Unlock()
	logging.Infof("selfupdate", "更新包已就绪: %s", version)
	a.Emit("selfupdate", st)
}

func (a *App) suFail(err error) {
	a.mu.Lock()
	if a.suState == nil {
		a.suState = defaultSUState()
	}
	a.suState["phase"] = "failed"
	a.suState["ready"] = false
	a.suState["error"] = err.Error()
	a.suState["text"] = fmt.Sprintf("准备更新失败：%v", err)
	st := copyMap(a.suState)
	a.mu.Unlock()
	logging.Warnf("selfupdate", "准备失败: %v", err)
	a.Emit("selfupdate", st)
}

// GetUpdateProgress 纯读自更新进度，不联网。
func (a *App) GetUpdateProgress() map[string]any {
	a.mu.RLock()
	defer a.mu.RUnlock()
	if a.suState == nil {
		return defaultSUState()
	}
	return copyMap(a.suState)
}

// ApplyUpdate 点「更新并退出」：写接手脚本 → 拉起来 → 本进程退出。
// 绝不自己做替换：进程没法安全地替换自己，交给外部脚本等我们退出后再动手。
func (a *App) ApplyUpdate() map[string]any {
	a.mu.RLock()
	st := copyMap(a.suState)
	a.mu.RUnlock()
	ready, _ := st["ready"].(bool)
	if !ready {
		return map[string]any{"ok": false, "error": "更新包还没准备好"}
	}
	pf := update.Preflight()
	if !pf.OK {
		reason := pf.Reason
		if reason == "" {
			reason = "当前环境不支持自动更新"
		}
		return map[string]any{"ok": false, "error": reason}
	}
	version, _ := st["version"].(string)
	var keep []string
	if platform.IsMac() {
		keep = update.KeepDirsFor(pf.Root, a.dataDir)
	}
	// 状态目录必须用「app 外面」的那个：macOS 数据在 app 内部，换包时会被搬走/覆盖。
	script, argv, err := update.BuildScript(pf.Root, store.UserDataDir(), version, os.Getpid(), keep)
	if err != nil {
		logging.Warnf("selfupdate", "生成更新脚本失败: %v", err)
		return map[string]any{"ok": false, "error": err.Error()}
	}
	if err := update.SpawnScript(script, argv); err != nil {
		logging.Warnf("selfupdate", "拉起更新脚本失败: %v", err)
		return map[string]any{"ok": false, "error": err.Error()}
	}
	a.mu.Lock()
	if a.suState == nil {
		a.suState = defaultSUState()
	}
	a.suState["phase"] = "applying"
	a.suState["text"] = "正在退出并更新，完成后请重新打开启动器…"
	outState := copyMap(a.suState)
	a.mu.Unlock()
	a.Emit("selfupdate", outState)
	logging.Infof("selfupdate", "已交给接手脚本 %s，本进程退出", script)
	// 给界面 1 秒把提示画出来，然后硬退出（不跑清理逻辑，别让脚本等不到退出）
	go func() {
		_ = timex.Sleep(context.Background(), time.Second)
		os.Exit(0)
	}()
	return map[string]any{"ok": true, "restarting": true}
}

// OpenDownloadPage 打开手动下载页（自动更新跑不了时的兜底入口）。
func (a *App) OpenDownloadPage() map[string]any {
	url := ""
	a.mu.RLock()
	if a.manifest != nil {
		if s, ok := a.manifest.Links["download"].(string); ok {
			url = strings.TrimSpace(s)
		}
	}
	a.mu.RUnlock()
	if url == "" {
		url = FallbackDownloadURL
	}
	low := strings.ToLower(url)
	if !strings.HasPrefix(low, "https://") && !strings.HasPrefix(low, "http://") {
		return map[string]any{"ok": false, "error": "只支持 http/https 链接"}
	}
	if err := platform.OpenTarget(url, ""); err != nil {
		return map[string]any{"ok": false, "error": err.Error()}
	}
	return map[string]any{"ok": true, "url": url}
}

// cleanupUpdateLeftovers 清理上次更新留下的临时/备份目录（丢后台，不挡启动）。
func (a *App) cleanupUpdateLeftovers() {
	gone := update.CleanupLeftovers("")
	if len(gone) > 0 {
		logging.Infof("selfupdate", "清理上次更新的残留: %s", strings.Join(gone, "; "))
	}
}
