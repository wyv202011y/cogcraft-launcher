package update

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"runtime"
	"strconv"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/netx"
)

const MetaSchema = 1

// PlatformKey 当前机器在元数据里的平台键，例：`windows-x64`。
func PlatformKey() string {
	m := runtime.GOARCH
	switch runtime.GOOS {
	case "windows":
		if m == "amd64" {
			return "windows-x64"
		}
		return "windows-" + m
	case "darwin":
		if m == "arm64" {
			return "macos-arm64"
		}
		return "macos-" + m
	case "linux":
		if m == "amd64" {
			return "linux-x64"
		}
		return "linux-" + m
	}
	return runtime.GOOS + "-" + m
}

// Pkg 是更新包描述（对应 1.x updater.check 的 pkg 字段）。
type Pkg struct {
	URL    string   `json:"url"`
	URLs   []string `json:"urls"`
	Size   int64    `json:"size"`
	SHA256 string   `json:"sha256"`
}

// LauncherUpdate 是启动器本体一侧的检查结论{
// 字段名与 1.x updater.check 的返回 dict 对齐。
type LauncherUpdate struct {
	Available bool     `json:"available"`
	Current   string   `json:"current"`
	Latest    string   `json:"latest"`
	Mandatory bool     `json:"mandatory"`
	Notes     []string `json:"notes"`
	Released  string   `json:"released"`
	URL       string   `json:"url"`
	Platform  string   `json:"platform"`
	Pkg       *Pkg     `json:"pkg"`
	Error     *string  `json:"error"`
}

// CheckResult 是 check_updates 的结果。
type CheckResult struct {
	Launcher        *LauncherUpdate `json:"launcher"`
	Files           map[string]any  `json:"files"`
	CheckedAt       int64           `json:"checked_at"`
	ManifestChanged *bool           `json:"manifest_changed,omitempty"`
}

// FetchMeta 拉取 latest.json。URL 上带时间戳破缓存：这个文件必须每次拿到最新的。
func FetchMeta(ctx context.Context, rawurl string, timeout time.Duration) (map[string]any, error) {
	if timeout <= 0 {
		timeout = 8 * time.Second
	}
	sep := "?"
	if strings.Contains(rawurl, "?") {
		sep = "&"
	}
	u := rawurl + sep + "t=" + strconv.FormatInt(time.Now().Unix(), 10)
	raw, err := netx.GetBytes(ctx, u, timeout, 1)
	if err != nil {
		return nil, err
	}
	var meta map[string]any
	if err := json.Unmarshal(raw, &meta); err != nil {
		return nil, err
	}
	if s, _ := meta["version"].(string); strings.TrimSpace(s) == "" {
		return nil, errors.New("更新元数据缺少 version 字段")
	}
	return meta, nil
}

// Check 对比元数据与当前版本，返回给界面用的结论（纯函数，不发网络）。
func Check(meta map[string]any, current, key, channel string) *LauncherUpdate {
	if key == "" {
		key = PlatformKey()
	}
	latest := mstr(meta["version"])
	out := &LauncherUpdate{
		Current:  current,
		Latest:   latest,
		Notes:    notesOf(meta["notes"]),
		Released: mstr(meta["released"]),
		Platform: key,
	}
	out.URL = mstr(meta["homepage"])
	if out.URL == "" {
		out.URL = mstr(meta["download_page"])
	}
	if ch := mstr(meta["channel"]); ch != "" && channel != "" && ch != channel {
		msg := fmt.Sprintf("当前通道 %s 与元数据通道 %s 不同", channel, ch)
		out.Error = &msg
		return out
	}
	if !IsNewer(latest, current) {
		return out
	}
	out.Available = true
	if low := mstr(meta["min_supported"]); low != "" && Compare(current, low) < 0 {
		out.Mandatory = true
	}
	plats, _ := meta["platforms"].(map[string]any)
	pkgm, _ := plats[key].(map[string]any)
	u := mstr(pkgm["url"])
	if u == "" {
		msg := fmt.Sprintf("本平台（%s）暂无更新包，请到官网手动下载", key)
		out.Error = &msg
		return out
	}
	urls := []string{u}
	if list, ok := pkgm["urls"].([]any); ok {
		for _, x := range list {
			if s, ok := x.(string); ok && s != "" && s != u {
				urls = append(urls, s)
			}
		}
	}
	out.Pkg = &Pkg{
		URL:    u,
		URLs:   urls,
		Size:   int64(mnum(pkgm["size"])),
		SHA256: strings.ToLower(mstr(pkgm["sha256"])),
	}
	return out
}

func mstr(v any) string {
	s, _ := v.(string)
	return s
}

func mnum(v any) float64 {
	switch n := v.(type) {
	case float64:
		return n
	case int:
		return float64(n)
	case int64:
		return float64(n)
	}
	return 0
}

func notesOf(v any) []string {
	switch n := v.(type) {
	case string:
		if n == "" {
			return []string{}
		}
		return []string{n}
	case []any:
		out := []string{}
		for _, x := range n {
			if s, ok := x.(string); ok {
				out = append(out, s)
			}
		}
		return out
	}
	return []string{}
}
