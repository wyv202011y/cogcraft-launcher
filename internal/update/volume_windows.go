//go:build windows

package update

import (
	"path/filepath"
	"strings"
)

// sameVolume 粗略判同盘：比盘符（junction/subst 跨盘的情况 mv 自己会报错，不会静默坏事）。
func sameVolume(a, b string) bool {
	va := filepath.VolumeName(filepath.Clean(a))
	vb := filepath.VolumeName(filepath.Clean(b))
	if va == "" || vb == "" {
		return true
	}
	return strings.EqualFold(va, vb)
}
