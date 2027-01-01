// Package delstate 注销冷静期本地标记（Go 版 engine/delstate.py）：<appdata>/deleting.json。
package delstate

import (
	"encoding/json"
	"os"
	"path/filepath"

	"cogcraft.top/launcher/internal/platform"
)

const marker = "deleting.json"

func pathOf(appdata string) string { return filepath.Join(appdata, marker) }

// Load 当前冷静期标记；无/格式不对返回 nil。
func Load(appdata string) map[string]any {
	b, err := os.ReadFile(pathOf(appdata))
	if err != nil {
		return nil
	}
	var m map[string]any
	if json.Unmarshal(b, &m) != nil {
		return nil
	}
	if f, ok := m["effective_at"].(float64); !ok || f <= 0 {
		return nil
	}
	return m
}

// Save 写冷静期标记。
func Save(appdata string, effectiveAtMs int64, iso string) map[string]any {
	_ = os.MkdirAll(appdata, 0o755)
	info := map[string]any{"effective_at": effectiveAtMs, "effective_at_iso": iso}
	b, _ := json.MarshalIndent(info, "", "  ")
	p := pathOf(appdata)
	tmp := p + ".tmp"
	if os.WriteFile(tmp, b, 0o644) == nil {
		_ = platform.ReplaceRetry(tmp, p)
	}
	return info
}

// Clear 清掉标记。
func Clear(appdata string) {
	_ = os.Remove(pathOf(appdata))
}
