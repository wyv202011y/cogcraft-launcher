//go:build !windows

package update

import (
	"context"
	"os/exec"
	"syscall"
)

// spawnDetached 用新会话拉起接手脚本，与当前进程彻底脱钩。
func spawnDetached(ctx context.Context, argv []string, dir string) error {
	cmd := exec.CommandContext(ctx, argv[0], argv[1:]...)
	cmd.Dir = dir
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	if err := cmd.Start(); err != nil {
		return err
	}
	_ = cmd.Process.Release()
	return nil
}
