//go:build !windows

package update

import (
	"os"
	"syscall"
)

// sameVolume 比 st_dev：不在同一设备上就拒绝自动更新（跨卷 mv 不是原子操作）。
func sameVolume(a, b string) bool {
	fa, ea := os.Stat(a)
	fb, eb := os.Stat(b)
	if ea != nil || eb != nil {
		return true
	}
	sa, oka := fa.Sys().(*syscall.Stat_t)
	sb, okb := fb.Sys().(*syscall.Stat_t)
	if !oka || !okb {
		return true
	}
	return sa.Dev == sb.Dev
}
