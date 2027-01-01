//go:build windows

package platform

import (
	"os/exec"
	"syscall"
)

// hideWindow 子进程不弹控制台黑框（窗口化进程起控制台子进程的默认行为就是弹一个）。
func hideWindow(cmd *exec.Cmd) {
	if cmd.SysProcAttr == nil {
		cmd.SysProcAttr = &syscall.SysProcAttr{}
	}
	cmd.SysProcAttr.HideWindow = true
	cmd.SysProcAttr.CreationFlags |= 0x08000000 // CREATE_NO_WINDOW
}
