//go:build !windows

package platform

import (
	"os"
	"path/filepath"
	"syscall"
)

// singleInstanceFile 持有到进程退出（进程退出自动释放 flock）。
var singleInstanceFile *os.File

func acquireOSLock(name string) bool {
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return true
	}
	f, err := os.OpenFile(filepath.Join(home, "."+name+".lock"), os.O_CREATE|os.O_RDWR|os.O_APPEND, 0o600)
	if err != nil {
		return true
	}
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		_ = f.Close()
		return false
	}
	singleInstanceFile = f
	return true
}

// FocusExisting 类 Unix 不提供「把已有窗口拉到前台」（macOS 的双开由系统合并）。
func FocusExisting(titles ...string) bool { return false }
