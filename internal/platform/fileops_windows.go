//go:build windows

package platform

import (
	"context"
	"os"
	"time"

	"cogcraft.top/launcher/internal/timex"
)

func retryLocked(fn func() error, tries int, base time.Duration) error {
	var last error
	for i := 0; i < tries; i++ {
		err := fn()
		if err == nil {
			return nil
		}
		last = err
		if !errnoIsLock(err) || i == tries-1 {
			break
		}
		// 杀软扫描 / 刚退的游戏还拿着句柄：线性退避 ~5s 封顶
		timex.Sleep(context.Background(), base*time.Duration(i+1))
	}
	return last
}

// ReplaceRetry os.Rename（覆盖式），遇到「被占用」等一会儿再试。
func ReplaceRetry(src, dst string) error {
	return retryLocked(func() error { return os.Rename(src, dst) }, 8, 150*time.Millisecond)
}

// RenameRetry 同 ReplaceRetry（目录换名也走它）。
func RenameRetry(src, dst string) error {
	return retryLocked(func() error { return os.Rename(src, dst) }, 8, 150*time.Millisecond)
}

// RmtreeRetry 删目录：Windows 残留句柄（杀软/刚退的进程）会让 RemoveAll 半路报错。
func RmtreeRetry(path string) error {
	if _, err := os.Stat(path); err != nil {
		return nil
	}
	return retryLocked(func() error { return os.RemoveAll(path) }, 5, 200*time.Millisecond)
}
