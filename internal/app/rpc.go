package app

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"

	"cogcraft.top/launcher/internal/logging"
	"cogcraft.top/launcher/internal/manifest"
)

// handler 是 RPC 方法：参数是 JSON 数组里的元素。
type handler func(a *App, args []json.RawMessage) (any, error)

var methods = map[string]handler{}
var unported = map[string]bool{}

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
		return map[string]any{"theme": osTheme()}, nil
	})
	register("server_choice", func(a *App, _ []json.RawMessage) (any, error) { return a.ServerChoice(), nil })
	register("ban_info", func(a *App, _ []json.RawMessage) (any, error) { return nil, nil })
	register("del_info", func(a *App, _ []json.RawMessage) (any, error) { return nil, nil })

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
		if m == "normal" && (a.settings.Tier == "beta" || a.settings.Tier == "admin") {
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

	register("set_variant", func(a *App, args []json.RawMessage) (any, error) {
		v := strings.TrimSpace(argStr(args, 0))
		a.mu.Lock()
		a.settings.Variant = &v
		a.saveSettingsLocked()
		a.mu.Unlock()
		return a.replanLight(), nil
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
		if err := copyClipboard(argStr(args, 0)); err != nil {
			return map[string]any{"ok": false, "error": err.Error()}, nil
		}
		return map[string]any{"ok": true}, nil
	})

	register("open_url", func(a *App, args []json.RawMessage) (any, error) {
		u := argStr(args, 0)
		if !strings.HasPrefix(strings.ToLower(u), "https://") && !strings.HasPrefix(strings.ToLower(u), "http://") {
			return nil, errors.New("只允许打开 http/https 链接")
		}
		if err := openTarget(u, ""); err != nil {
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
		if err := openTarget(target, gd); err != nil {
			return map[string]any{"ok": false, "error": err.Error()}, nil
		}
		return map[string]any{"ok": true}, nil
	})

	unportedList := []string{
		"choose_game_dir", "set_game_dir", "launch", "start", "cancel",
		"check_updates", "check_updates_async", "get_update", "start_update_watch",
		"open_download_page", "update_capability", "prepare_update",
		"get_update_progress", "apply_update",
		"benchmark", "auth_register", "auth_login", "auth_logout",
		"auth_delete_account", "auth_cancel_delete", "auth_warn_ack",
		"auth_bind_code", "auth_bind_status",
		"list_resources", "import_resource", "delete_resource",
		"export_crash_log", "export_resource_pack", "import_resource_pack",
		"reveal_file", "refresh_tier", "set_tier",
	}
	for _, n := range unportedList {
		unported[n] = true
	}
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
		if unported[method] {
			return "", fmt.Errorf("2.0 尚未实现该方法：%s", method)
		}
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

// ── 平台小工具（打开链接 / 文件夹 / 剪贴板）──

func openTarget(target, cwd string) error {
	var cmd *exec.Cmd
	switch runtime.GOOS {
	case "windows":
		cmd = exec.CommandContext(context.Background(), "rundll32", "url.dll,FileProtocolHandler", target)
	case "darwin":
		cmd = exec.CommandContext(context.Background(), "open", target)
	default:
		cmd = exec.CommandContext(context.Background(), "xdg-open", target)
	}
	if cwd != "" {
		cmd.Dir = cwd
	}
	return cmd.Start()
}

func osTheme() string {
	// 1.x 读注册表/系统外观；2.0 先按默认深色，主题模块移植后替换
	return "dark"
}

func copyClipboard(text string) error {
	// 占位：剪贴板模块（Wails Clipboard API 或平台命令）后续移植
	return errors.New("剪贴板尚未移植")
}
