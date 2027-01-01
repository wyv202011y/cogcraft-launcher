// Package banstate 客户端封禁本地标记（Go 版 engine/banstate.py）：<appdata>/ban.json。
package banstate

import (
	"crypto/sha1"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/platform"
)

const marker = "ban.json"

// PollInterval 运行中每分钟检查一次封禁状态。
const PollInterval = 60 * time.Second

func pathOf(appdata string) string { return filepath.Join(appdata, marker) }

// BanIDOf 同一封禁的稳定标识。
func BanIDOf(body map[string]any) string {
	parts := []string{}
	for _, k := range []string{"kind", "operator", "reason", "until"} {
		parts = append(parts, str(body[k]))
	}
	h := sha1.Sum([]byte(strings.Join(parts, "|")))
	return hex.EncodeToString(h[:])[:12]
}

func str(v any) string {
	switch x := v.(type) {
	case string:
		return x
	case float64:
		if x == float64(int64(x)) {
			return strconv.FormatInt(int64(x), 10)
		}
		return strconv.FormatFloat(x, 'f', -1, 64)
	}
	return ""
}

func num(v any) int64 {
	switch x := v.(type) {
	case float64:
		return int64(x)
	case string:
		n, _ := strconv.ParseInt(x, 10, 64)
		return n
	}
	return 0
}

// Normalize 服务端 403 封禁体 → 本地标记。
func Normalize(body map[string]any, player string) map[string]any {
	until := num(body["until"])
	now := time.Now().Unix()
	level, _ := body["level"].(string)
	kind, _ := body["kind"].(string)
	if kind == "" {
		kind = "account"
	}
	reason, _ := body["reason"].(string)
	operator, _ := body["operator"].(string)
	return map[string]any{
		"ban_id":   BanIDOf(body),
		"player":   player,
		"kind":     kind,
		"reason":   reason,
		"level":    level,
		"until":    until,
		"permanent": until == 0,
		"operator": operator,
		"wiped_at": now,
		"saved_at": now,
	}
}

// IsExpired 有到期时间且已到期。
func IsExpired(m map[string]any) bool {
	if m == nil {
		return false
	}
	u := num(m["until"])
	return u != 0 && time.Now().UnixMilli() >= u
}

// LoadRaw 读标记原文（不判断到期）。
func LoadRaw(appdata string) map[string]any {
	b, err := os.ReadFile(pathOf(appdata))
	if err != nil {
		return nil
	}
	var m map[string]any
	if json.Unmarshal(b, &m) != nil {
		return nil
	}
	if s, _ := m["ban_id"].(string); s == "" {
		return nil
	}
	return m
}

// Load 当前生效的封禁标记；无/已到期返回 nil。
func Load(appdata string) map[string]any {
	m := LoadRaw(appdata)
	if m == nil || IsExpired(m) {
		return nil
	}
	return m
}

// Save 写标记（tmp + 重试替换）。
func Save(appdata string, info map[string]any) map[string]any {
	_ = os.MkdirAll(appdata, 0o755)
	p := pathOf(appdata)
	b, _ := json.MarshalIndent(info, "", "  ")
	tmp := p + ".tmp"
	if os.WriteFile(tmp, b, 0o644) == nil {
		_ = platform.ReplaceRetry(tmp, p)
	}
	return info
}

// Clear 删标记。
func Clear(appdata string) {
	_ = os.Remove(pathOf(appdata))
}

// TakeExpired 标记已到期 → 删掉并返回它。
func TakeExpired(appdata string) map[string]any {
	m := LoadRaw(appdata)
	if m != nil && IsExpired(m) {
		Clear(appdata)
		return m
	}
	return nil
}

// UntilText 到期时间戳写成人话。
func UntilText(untilMs int64) string {
	if untilMs == 0 {
		return "永久"
	}
	return time.UnixMilli(untilMs).Format("2006-01-02 15:04")
}
