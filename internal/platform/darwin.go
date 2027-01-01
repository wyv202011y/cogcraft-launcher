//go:build darwin

package platform

import (
	"context"
	"fmt"
	"os"
	"strings"
	"time"
)

// Theme macOS：读全局外观（该键不存在 = 浅色，defaults 返回非 0）。
func Theme() string {
	out := RunCapture(context.Background(), 3*time.Second, "defaults", "read", "-g", "AppleInterfaceStyle")
	if strings.Contains(out, "Dark") {
		return "dark"
	}
	return "light"
}

// OpenTarget 用系统 open（Finder 打开目录本身、浏览器打开 URL）。
func OpenTarget(target, cwd string) error {
	return RunHidden(cwd, "open", target)
}

// CopyText 用 pbcopy。
func CopyText(text string) bool {
	return feedCommand("pbcopy", nil, text)
}

// Alert 非 Windows 没有原生弹框需求（Wails 自己的错误通道），打到 stderr。
func Alert(title, text string) {
	fmt.Fprintf(os.Stderr, "%s: %s\n", title, text)
}

// Preflight macOS 无体检项（WKWebView 是系统组件）。
func Preflight() error { return nil }
