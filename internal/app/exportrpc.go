package app

import (
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/bundle"
	"cogcraft.top/launcher/internal/crash"
	"cogcraft.top/launcher/internal/jvm"
	"cogcraft.top/launcher/internal/logging"
	"cogcraft.top/launcher/internal/manifest"
	"cogcraft.top/launcher/internal/platform"
)

// ── 崩溃日志 / 资源包 / 文件定位（export_crash_log、export_resource_pack、import_resource_pack、reveal_file）──

func homeDir() string {
	if h, err := os.UserHomeDir(); err == nil && h != "" {
		return h
	}
	return "."
}

func desktopDir() string { return filepath.Join(homeDir(), "Desktop") }

func (a *App) variantModsCount(mf *manifest.Manifest, vid string) int {
	if mf == nil {
		return 0
	}
	v := bundle.FindVariant(mf, vid)
	if v == nil {
		return 0
	}
	if v.ModsCount > 0 {
		return v.ModsCount
	}
	n := 0
	for _, f := range v.Files {
		if strings.HasPrefix(strings.ReplaceAll(f.Path, "\\", "/"), "mods/") {
			n++
		}
	}
	return n
}

// buildCrashExport 组装可另存的完整崩溃日志（失败只记日志、返回 nil —— 导不出日志不能连崩溃提示一起弄丢）。
func (a *App) buildCrashExport(code *int, since int64) *crash.Export {
	defer func() {
		if rec := recover(); rec != nil {
			logging.Errorf("crash", "组装崩溃日志 panic: %v", rec)
		}
	}()
	mf := a.EffectiveManifest()
	family := a.VariantFamily()
	if family == "" {
		family = "full"
	}
	vid := a.ResolveVariantID(family, mf)
	if vid == "" {
		vid = family
	}
	a.mu.RLock()
	hw := a.hw
	benchRes := a.benchRes
	memCfg := a.settings.MemoryMB
	a.mu.RUnlock()
	rec := jvm.Recommend(hw, family, memCfg, benchRes)
	xmx, _ := rec["xmx_mb"].(int)
	gc, _ := rec["gc"].(string)
	return crash.CollectExport(crash.ExportOptions{
		GameDir:     a.GameDir(),
		Hardware:    hw,
		Variant:     vid,
		ModsCount:   a.variantModsCount(mf, vid),
		XmxMB:       xmx,
		GC:          gc,
		LauncherVer: Version,
		Code:        code,
		StderrPath:  filepath.Join(a.dataDir, "game-stderr.log"),
		LauncherLog: logging.Path(),
		Since:       since,
	})
}

// ExportCrashLog 把崩溃日志另存到玩家选的位置（macOS / Windows 都用系统保存对话框）。
// 没有内存里的现场（例如重启启动器后）就去磁盘找 crash-reports 里最新一份。
func (a *App) ExportCrashLog() map[string]any {
	a.mu.RLock()
	rep := a.lastCrash
	a.mu.RUnlock()
	if rep == nil {
		rep = a.buildCrashExport(nil, 0)
		if rep != nil {
			a.mu.Lock()
			a.lastCrash = rep
			a.mu.Unlock()
		}
	}
	if rep == nil {
		return map[string]any{"error": "没有找到崩溃日志（游戏还没崩过，或者日志已经不在了）"}
	}
	d := a.dialog()
	if d == nil {
		return map[string]any{"error": "没有可用的保存对话框：窗口还没准备好，稍后再试"}
	}
	desk := desktopDir()
	start := homeDir()
	if fi, err := os.Stat(desk); err == nil && fi.IsDir() {
		start = desk
	}
	name := rep.Name
	if name == "" {
		name = "cogcraft-crash.txt"
	}
	text := rep.Text
	return a.jobs.Start("crash_export", func() (any, error) {
		picked, canceled, err := d.SaveFile("保存崩溃日志", start, name)
		if err != nil {
			logging.Warnf("crash", "保存对话框打不开: %v", err)
			return map[string]any{"error": "打不开保存对话框：" + err.Error()}, nil
		}
		if canceled || picked == "" {
			return map[string]any{"cancel": true}, nil
		}
		path := picked
		if filepath.Ext(path) == "" {
			path += ".txt"
		}
		if err := os.WriteFile(path, []byte(text), 0o644); err != nil {
			logging.Warnf("crash", "写崩溃日志失败 %s: %v", path, err)
			return map[string]any{"error": "写不进去：" + err.Error()}, nil
		}
		logging.Infof("crash", "崩溃日志已另存：%s", path)
		return map[string]any{"ok": true, "path": path, "name": filepath.Base(path)}, nil
	})
}

// ExportResourcePack 管理端：把已同步好的客户端目录按当前变体打成资源包 zip，存到选的位置（后台任务）。
func (a *App) ExportResourcePack() map[string]any {
	mf := a.EffectiveManifest()
	if mf == nil {
		return map[string]any{"error": "还没拿到清单，稍后再试"}
	}
	family := a.VariantFamily()
	if family == "" {
		family = "full"
	}
	vid := a.ResolveVariantID(family, mf)
	if vid == "" {
		return map[string]any{"error": "还没拿到清单，稍后再试"}
	}
	fname := "cogcraft-资源包-" + vid + "-" + time.Now().Format("20060102") + ".zip"
	desk := desktopDir()
	deskOK := false
	if fi, err := os.Stat(desk); err == nil && fi.IsDir() {
		deskOK = true
	}
	gd := a.GameDir()
	d := a.dialog()
	return a.jobs.Start("bundle_export", func() (any, error) {
		exportTo := func(path string, fallback bool) map[string]any {
			logging.Infof("bundle", "开始打包 → %s", path)
			res := bundle.Export(gd, mf, vid, path, nil)
			if ok, _ := res["ok"].(bool); ok {
				logging.Infof("bundle", "资源包已导出：%s（%v 个文件）", path, res["files"])
			} else {
				logging.Warnf("bundle", "导出失败：%v", res["error"])
			}
			if fallback {
				res["desktop_fallback"] = true
			}
			return res
		}
		if d == nil {
			if deskOK {
				return exportTo(filepath.Join(desk, fname), true), nil
			}
			return map[string]any{"error": "窗口还没准备好，稍后再试"}, nil
		}
		start := homeDir()
		if deskOK {
			start = desk
		}
		logging.Infof("bundle", "导出请求：变体 %s，弹保存框…", vid)
		picked, canceled, err := d.SaveFile("导出资源包", start, fname)
		if err != nil {
			logging.Warnf("bundle", "保存框打不开（%v），改存桌面", err)
			if deskOK {
				return exportTo(filepath.Join(desk, fname), true), nil
			}
			return map[string]any{"error": "打不开保存对话框：" + err.Error()}, nil
		}
		if canceled || picked == "" {
			logging.Infof("bundle", "保存框返回空（玩家点了取消）")
			return map[string]any{"cancel": true}, nil
		}
		path := picked
		if !strings.HasSuffix(strings.ToLower(path), ".zip") {
			path += ".zip"
		}
		return exportTo(path, false), nil
	})
}

// ImportResourcePack 玩家侧：选一个资源包 zip，按 bundle.json 校验后解到客户端目录（后台任务）。
func (a *App) ImportResourcePack() map[string]any {
	d := a.dialog()
	if d == nil {
		return map[string]any{"error": "没有可用的打开对话框：窗口还没准备好，稍后再试"}
	}
	gd := a.GameDir()
	start := homeDir()
	if dl := filepath.Join(homeDir(), "Downloads"); dirExists(dl) {
		start = dl
	}
	return a.jobs.Start("bundle_import", func() (any, error) {
		picked, canceled, err := d.PickFiles("选择资源包", start, []string{"*.zip"}, false)
		if err != nil {
			return map[string]any{"error": "打不开选择对话框：" + err.Error()}, nil
		}
		if canceled || len(picked) == 0 || picked[0] == "" {
			return map[string]any{"cancel": true}, nil
		}
		path := picked[0]
		res := bundle.Import(path, gd, nil)
		if ok, _ := res["ok"].(bool); ok {
			a.clearFilecache()
			logging.Infof("bundle", "资源包已导入 %s：写入 %v 个，已有跳过 %v 个，失败 %v 个",
				path, res["applied"], res["skipped"], res["failed_count"])
		} else {
			logging.Warnf("bundle", "导入失败：%v", res["error"])
		}
		return res, nil
	})
}

// RevealFile 在系统文件管理器里定位文件（macOS open -R / Windows explorer /select / Linux xdg-open 目录）。
func (a *App) RevealFile(path string) map[string]any {
	p := strings.TrimSpace(path)
	if p == "" || len(p) > 1000 {
		return map[string]any{"ok": false, "error": "文件不在了"}
	}
	if _, err := os.Stat(p); err != nil {
		return map[string]any{"ok": false, "error": "文件不在了"}
	}
	var err error
	switch runtime.GOOS {
	case "windows":
		err = platform.RunHidden("", "explorer", "/select,", p)
	case "darwin":
		err = platform.RunHidden("", "open", "-R", p)
	default:
		dir := filepath.Dir(p)
		if dir == "" {
			dir = "."
		}
		err = platform.RunHidden("", "xdg-open", dir)
	}
	if err != nil {
		return map[string]any{"ok": false, "error": err.Error()}
	}
	return map[string]any{"ok": true}
}

func dirExists(p string) bool {
	fi, err := os.Stat(p)
	return err == nil && fi.IsDir()
}
