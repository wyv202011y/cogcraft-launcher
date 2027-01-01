package app

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"

	"cogcraft.top/launcher/internal/banstate"
	"cogcraft.top/launcher/internal/delstate"
	"cogcraft.top/launcher/internal/logging"
	"cogcraft.top/launcher/internal/manifest"
	"cogcraft.top/launcher/internal/platform"
)

// handler 是 RPC 方法：参数是 JSON 数组里的元素。
type handler func(a *App, args []json.RawMessage) (any, error)

var methods = map[string]handler{}

func register(name string, fn handler) { methods[name] = fn }

func init() {
	register("bootstrap", func(a *App, _ []json.RawMessage) (any, error) { return a.Bootstrap(), nil })
	register("boot_status", func(a *App, _ []json.RawMessage) (any, error) {
		return map[string]any{"booted": a.Booted()}, nil
	})
	register("state", func(a *App, _ []json.RawMessage) (any, error) { return a.State(), nil })
	register("poll", func(a *App, _ []json.RawMessage) (any, error) { return a.Poll(), nil })
	register("job_status", func(a *App, args []json.RawMessage) (any, error) {
		return a.jobs.Status(argStr(args, 0)), nil
	})
	register("get_theme", func(a *App, _ []json.RawMessage) (any, error) {
		return map[string]any{"theme": platform.Theme()}, nil
	})
	register("benchmark", func(a *App, args []json.RawMessage) (any, error) {
		return a.Benchmark(argBool(args, 0)), nil
	})
	register("server_choice", func(a *App, _ []json.RawMessage) (any, error) { return a.ServerChoice(), nil })
	register("ban_info", func(a *App, _ []json.RawMessage) (any, error) {
		if m := banstate.Load(a.dataDir); m != nil {
			return m, nil
		}
		return nil, nil
	})
	register("ban_expired", func(a *App, _ []json.RawMessage) (any, error) {
		if m := banstate.TakeExpired(a.dataDir); m != nil {
			return m, nil
		}
		return nil, nil
	})
	register("del_info", func(a *App, _ []json.RawMessage) (any, error) {
		if m := delstate.Load(a.dataDir); m != nil {
			return m, nil
		}
		return nil, nil
	})

	// 登录 / 注册 / 账号面板
	register("auth_register", func(a *App, args []json.RawMessage) (any, error) {
		return a.AuthRegister(argStr(args, 0), argStr(args, 1)), nil
	})
	register("auth_login", func(a *App, args []json.RawMessage) (any, error) {
		return a.AuthLogin(argStr(args, 0), argStr(args, 1)), nil
	})
	register("auth_logout", func(a *App, _ []json.RawMessage) (any, error) { return a.AuthLogout(), nil })
	register("auth_delete_account", func(a *App, _ []json.RawMessage) (any, error) {
		return a.AuthDeleteAccount(), nil
	})
	register("auth_cancel_delete", func(a *App, _ []json.RawMessage) (any, error) {
		return a.AuthCancelDelete(), nil
	})
	register("auth_warn_ack", func(a *App, args []json.RawMessage) (any, error) {
		return a.AuthWarnAck(argInt(args, 0)), nil
	})
	register("auth_bind_code", func(a *App, _ []json.RawMessage) (any, error) { return a.AuthBindCode(), nil })
	register("auth_bind_status", func(a *App, _ []json.RawMessage) (any, error) {
		return a.AuthBindStatus(), nil
	})
	register("refresh_tier", func(a *App, args []json.RawMessage) (any, error) {
		return map[string]any{"tier": a.RefreshTier(argBool(args, 0))}, nil
	})

	// 启动 / 准备 / 取消
	register("launch", func(a *App, _ []json.RawMessage) (any, error) { return a.Launch(), nil })
	register("start", func(a *App, _ []json.RawMessage) (any, error) { return a.Start(), nil })
	register("cancel", func(a *App, _ []json.RawMessage) (any, error) { return a.Cancel(), nil })

	register("set_mode", func(a *App, args []json.RawMessage) (any, error) {
		m := strings.ToLower(strings.TrimSpace(argStr(args, 0)))
		if m != "normal" && m != "test" {
			return nil, errors.New("mode 只能是 normal / test")
		}
		if m == "test" && a.Tier() != "beta" && a.Tier() != "admin" {
			return nil, errors.New("这个账号没有测试模式权限")
		}
		a.mu.Lock()
		a.settings.Mode = m
		if m == "normal" && (normTier(a.settings.Tier) == "beta" || normTier(a.settings.Tier) == "admin") {
			a.settings.AutoTestOptOut = true
		} else if m == "test" {
			a.settings.AutoTestOptOut = false
		}
		a.fileCache = map[string]manifest.CacheEntry{}
		a.saveCacheLocked()
		a.saveSettingsLocked()
		a.mu.Unlock()
		logging.Infof("mode", "切到 %s 模式，资源目录 %s", m, a.GameDir())
		return a.replanLight(), nil
	})

	// set_variant 选版本。test-* 顺带把模式切成 test（要档位），full/simple 顺带切回 normal ——
	// 界面上「4 个版本」就是一个控件，不该要求玩家先去顶栏切模式再回来选版本。
	register("set_variant", func(a *App, args []json.RawMessage) (any, error) {
		vid := strings.TrimSpace(argStr(args, 0))
		if vid == "" {
			return nil, errors.New("缺 variant")
		}
		fam := strings.TrimPrefix(vid, "test-")
		wantTest := strings.HasPrefix(vid, "test-")
		if wantTest && a.Tier() != "beta" && a.Tier() != "admin" {
			return nil, errors.New("这个账号没有测试版本权限")
		}
		// 注意：Mode() 内部会取 RLock，必须在 a.mu.Lock() 之前算好，否则同 goroutine 死锁
		wasTest := a.Mode() == "test"
		switched := false
		a.mu.Lock()
		a.settings.Variant = &fam
		if wantTest != wasTest {
			if wantTest {
				a.settings.Mode = "test"
			} else {
				a.settings.Mode = "normal"
			}
			// 玩家显式选了常规版本 = 明确表示不要测试服，别让档位刷新又把他切回去
			a.settings.AutoTestOptOut = !wantTest
			switched = true
		}
		a.saveSettingsLocked()
		a.mu.Unlock()
		if switched {
			a.clearFilecache()
			logging.Infof("variant", "选 %s → 模式 %s，资源目录 %s", vid, a.Mode(), a.GameDir())
			return a.replanLight(), nil
		}
		return a.State(), nil
	})

	register("set_memory", func(a *App, args []json.RawMessage) (any, error) {
		mb := argInt(args, 0)
		a.mu.Lock()
		a.settings.MemoryMB = &mb
		a.saveSettingsLocked()
		a.mu.Unlock()
		return a.State(), nil
	})

	register("set_player", func(a *App, args []json.RawMessage) (any, error) {
		name := strings.TrimSpace(argStr(args, 0))
		a.mu.Lock()
		a.settings.PlayerName = name
		a.settings.PlayerNameSet = true
		a.saveSettingsLocked()
		a.mu.Unlock()
		return a.State(), nil
	})

	register("set_auto_join", func(a *App, args []json.RawMessage) (any, error) {
		a.mu.Lock()
		a.settings.AutoJoin = argBool(args, 0)
		a.saveSettingsLocked()
		a.mu.Unlock()
		return a.State(), nil
	})

	register("set_windowed", func(a *App, args []json.RawMessage) (any, error) {
		a.mu.Lock()
		a.settings.Windowed = argBool(args, 0)
		a.saveSettingsLocked()
		a.mu.Unlock()
		return a.State(), nil
	})

	register("set_server_address", func(a *App, args []json.RawMessage) (any, error) {
		addr := strings.TrimSpace(argStr(args, 0))
		a.mu.Lock()
		a.settings.ServerAddress = addr
		a.saveSettingsLocked()
		a.mu.Unlock()
		clearProbe(addr)
		return a.State(), nil
	})

	register("reset_settings", func(a *App, _ []json.RawMessage) (any, error) {
		a.mu.Lock()
		a.settings.Variant = nil
		a.settings.MemoryMB = nil
		a.saveSettingsLocked()
		a.mu.Unlock()
		return a.State(), nil
	})

	register("finish_onboard", func(a *App, _ []json.RawMessage) (any, error) {
		a.mu.Lock()
		a.settings.Onboarded = true
		a.saveSettingsLocked()
		a.mu.Unlock()
		return a.State(), nil
	})

	register("dismiss_donate", func(a *App, _ []json.RawMessage) (any, error) {
		a.mu.Lock()
		a.settings.DonatePrompted = true
		a.saveSettingsLocked()
		a.mu.Unlock()
		return a.State(), nil
	})

	register("client_error", func(a *App, args []json.RawMessage) (any, error) {
		msg := argStr(args, 0)
		logging.Errorf("js", "%s", msg)
		return map[string]any{"ok": true}, nil
	})

	register("copy_text", func(a *App, args []json.RawMessage) (any, error) {
		t := strings.TrimSpace(argStr(args, 0))
		if t == "" || len(t) > 200 {
			return map[string]any{"ok": false, "error": "没有可复制的内容"}, nil
		}
		if !platform.CopyText(t) {
			return map[string]any{"ok": false, "error": "复制失败"}, nil
		}
		return map[string]any{"ok": true}, nil
	})

	register("open_url", func(a *App, args []json.RawMessage) (any, error) {
		u := argStr(args, 0)
		if !strings.HasPrefix(strings.ToLower(u), "https://") && !strings.HasPrefix(strings.ToLower(u), "http://") {
			return nil, errors.New("只允许打开 http/https 链接")
		}
		if err := platform.OpenTarget(u, ""); err != nil {
			return map[string]any{"ok": false, "error": err.Error()}, nil
		}
		return map[string]any{"ok": true}, nil
	})

	register("open_game_folder", func(a *App, args []json.RawMessage) (any, error) {
		name := strings.TrimSpace(argStr(args, 0))
		gd := a.GameDir()
		target := gd
		switch name {
		case "mods", "config", "logs", "screenshots", "resourcepacks", "shaderpacks":
			target = filepath.Join(gd, name)
		}
		_ = os.MkdirAll(target, 0o755)
		if err := platform.OpenTarget(target, gd); err != nil {
			return map[string]any{"ok": false, "error": err.Error()}, nil
		}
		return map[string]any{"ok": true}, nil
	})

	// 资源目录 / 资源管理
	register("choose_game_dir", func(a *App, _ []json.RawMessage) (any, error) { return a.ChooseGameDir(), nil })
	register("set_game_dir", func(a *App, args []json.RawMessage) (any, error) {
		return a.SetGameDir(argStr(args, 0)), nil
	})
	register("list_resources", func(a *App, _ []json.RawMessage) (any, error) { return a.ListResources(), nil })
	register("import_resource", func(a *App, args []json.RawMessage) (any, error) {
		return a.ImportResource(argStr(args, 0)), nil
	})
	register("delete_resource", func(a *App, args []json.RawMessage) (any, error) {
		return a.DeleteResource(argStr(args, 0), argStr(args, 1)), nil
	})

	// 启动器更新检查 / 自更新
	register("check_updates", func(a *App, args []json.RawMessage) (any, error) {
		return a.CheckUpdates(argBool(args, 0), argBool(args, 1)), nil
	})
	register("check_updates_async", func(a *App, args []json.RawMessage) (any, error) {
		return a.CheckUpdatesAsync(argBool(args, 0)), nil
	})
	register("get_update", func(a *App, _ []json.RawMessage) (any, error) { return a.GetUpdate(), nil })
	register("start_update_watch", func(a *App, _ []json.RawMessage) (any, error) { return a.StartUpdateWatch(), nil })
	register("open_download_page", func(a *App, _ []json.RawMessage) (any, error) { return a.OpenDownloadPage(), nil })
	register("update_capability", func(a *App, _ []json.RawMessage) (any, error) { return a.UpdateCapability(), nil })
	register("prepare_update", func(a *App, _ []json.RawMessage) (any, error) { return a.PrepareUpdate(), nil })
	register("get_update_progress", func(a *App, _ []json.RawMessage) (any, error) { return a.GetUpdateProgress(), nil })
	register("apply_update", func(a *App, _ []json.RawMessage) (any, error) { return a.ApplyUpdate(), nil })

	// 崩溃导出 / 资源包 / 文件定位
	register("export_crash_log", func(a *App, _ []json.RawMessage) (any, error) { return a.ExportCrashLog(), nil })
	register("export_resource_pack", func(a *App, _ []json.RawMessage) (any, error) { return a.ExportResourcePack(), nil })
	register("import_resource_pack", func(a *App, _ []json.RawMessage) (any, error) { return a.ImportResourcePack(), nil })
	register("reveal_file", func(a *App, args []json.RawMessage) (any, error) {
		return a.RevealFile(argStr(args, 0)), nil
	})

	// 档位由认证服下发，客户端不能自行设置（旧 1.x 也没有这个方法）。
	// 留一个明确回应，免得界面拿到「未知方法」后不知所措。
	register("set_tier", func(a *App, _ []json.RawMessage) (any, error) {
		return map[string]any{"ok": false, "error": "档位由认证服下发，客户端不能自行设置；请用 refresh_tier 刷新"}, nil
	})
}

// RPC 是前端唯一入口（Wails 绑定方法）：
// UI shim 把 api.<method>(a, b) 变成 RPC("<method>", "[a,b]")，返回值是 JSON 字符串。
func (a *App) RPC(method string, argsJSON string) (string, error) {
	var args []json.RawMessage
	if s := strings.TrimSpace(argsJSON); s != "" {
		if err := json.Unmarshal([]byte(s), &args); err != nil {
			return "", fmt.Errorf("参数不是 JSON 数组: %w", err)
		}
	}
	fn, ok := methods[method]
	if !ok {
		return "", fmt.Errorf("未知方法：%s", method)
	}
	res, err := fn(a, args)
	if err != nil {
		return "", err
	}
	b, err := json.Marshal(res)
	if err != nil {
		return "", fmt.Errorf("返回值序列化失败: %w", err)
	}
	return string(b), nil
}

// ── 参数解析 ──

func argStr(args []json.RawMessage, i int) string {
	if i >= len(args) {
		return ""
	}
	var s string
	if json.Unmarshal(args[i], &s) != nil {
		return ""
	}
	return s
}

func argInt(args []json.RawMessage, i int) int {
	if i >= len(args) {
		return 0
	}
	var n int
	if json.Unmarshal(args[i], &n) != nil {
		return 0
	}
	return n
}

func argBool(args []json.RawMessage, i int) bool {
	if i >= len(args) {
		return false
	}
	var b bool
	if json.Unmarshal(args[i], &b) != nil {
		return false
	}
	return b
}
