//go:build !windows

package platform

import "os/exec"

// hideWindow 非 Windows 不需要（没有控制台黑框这一说）。
func hideWindow(cmd *exec.Cmd) {}

// BoostPriority 非 Windows 不改进程优先级（系统调度本来就公平）。
func BoostPriority(pid int) bool { return false }
