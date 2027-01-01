// Package update 是启动器自更新：版本比较、更新元数据、包下载校验、替换脚本与解包。
// 对应 1.x 的 engine/updater.py + engine/selfupdate.py。
package update

import (
	"regexp"
	"strconv"
	"strings"
)

var verRe = regexp.MustCompile(`(\d+(?:\.\d+)*)`)

// ParseVersion 把 `1.0.4` / `v1.0.4-20261103` / `1.0.4+build` 解析成可比较的整数切片。
// 取不到数字返回 [0]：宁可判成「老版本」也不 panic。
func ParseVersion(v string) []int {
	m := verRe.FindStringSubmatch(v)
	if len(m) < 2 {
		return []int{0}
	}
	var parts []int
	for _, x := range strings.Split(m[1], ".") {
		if x == "" {
			continue
		}
		n, err := strconv.Atoi(x)
		if err != nil {
			continue
		}
		parts = append(parts, n)
	}
	for len(parts) > 1 && parts[len(parts)-1] == 0 {
		parts = parts[:len(parts)-1]
	}
	if len(parts) == 0 {
		return []int{0}
	}
	return parts
}

// Compare a>b 返回 1，相等 0，a<b 返回 -1。
func Compare(a, b string) int {
	ta, tb := ParseVersion(a), ParseVersion(b)
	n := len(ta)
	if len(tb) > n {
		n = len(tb)
	}
	for i := 0; i < n; i++ {
		x, y := 0, 0
		if i < len(ta) {
			x = ta[i]
		}
		if i < len(tb) {
			y = tb[i]
		}
		if x > y {
			return 1
		}
		if x < y {
			return -1
		}
	}
	return 0
}

// IsNewer latest 比 current 新。
func IsNewer(latest, current string) bool { return Compare(latest, current) > 0 }
