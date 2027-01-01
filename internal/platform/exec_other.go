//go:build !windows

package platform

import "os/exec"

// hideWindow 非 Windows 不需要（没有控制台黑框这一说）。
func hideWindow(cmd *exec.Cmd) {}
