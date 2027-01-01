//go:build windows

package update

import (
	"context"
	"os/exec"
	"syscall"
)

const (
	createNoWindow        = 0x08000000
	createNewProcessGroup = 0x00000200
)

// spawnDetached 用 CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP 拉起接手脚本。
//
// 不能用 DETACHED_PROCESS：那条路让 cmd 没有控制台，脚本里跑 console 程序
// （tasklist | find、ping）会各自新开黑窗口挂在屏幕上。CREATE_NO_WINDOW 给 cmd
// 一个隐藏控制台，子命令全继承它，不弹窗。
func spawnDetached(ctx context.Context, argv []string, dir string) error {
	cmd := exec.CommandContext(ctx, argv[0], argv[1:]...)
	cmd.Dir = dir
	cmd.SysProcAttr = &syscall.SysProcAttr{
		HideWindow:    true,
		CreationFlags: createNoWindow | createNewProcessGroup,
	}
	if err := cmd.Start(); err != nil {
		return err
	}
	_ = cmd.Process.Release()
	return nil
}
