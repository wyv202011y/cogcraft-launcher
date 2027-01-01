//go:build linux

package platform

import (
	"context"
	"fmt"
	"os"
	"strings"
	"time"
)

// Theme Linux：先看 color-scheme（能区分深浅），再退回 gtk-theme 名字里有没有 dark。
func Theme() string {
	out := RunCapture(context.Background(), 3*time.Second, "gsettings", "get", "org.gnome.desktop.interface", "color-scheme")
	val := strings.ToLower(strings.TrimSpace(out))
	if strings.Contains(val, "dark") {
		return "dark"
	}
	if strings.Contains(val, "light") || strings.Contains(val, "default") {
		return "light"
	}
	out = RunCapture(context.Background(), 3*time.Second, "gsettings", "get", "org.gnome.desktop.interface", "gtk-theme")
	if strings.Contains(strings.ToLower(out), "dark") {
		return "dark"
	}
	return "light"
}

// OpenTarget Linux：xdg-open。
func OpenTarget(target, cwd string) error {
	return RunHidden(cwd, "xdg-open", target)
}

// CopyText Linux：xclip → xsel → wl-copy 依次试。
func CopyText(text string) bool {
	for _, c := range []struct {
		name string
		args []string
	}{
		{"xclip", []string{"-selection", "clipboard"}},
		{"xsel", []string{"-ib"}},
		{"wl-copy", nil},
	} {
		if feedCommand(c.name, c.args, text) {
			return true
		}
	}
	return false
}

// Alert Linux：打到 stderr。
func Alert(title, text string) {
	fmt.Fprintf(os.Stderr, "%s: %s\n", title, text)
}

// Preflight Linux 无体检项。
func Preflight() error { return nil }
