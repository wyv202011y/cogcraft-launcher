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

// preOf 取版本号里数字段之后的预发布标识（"2.0.0-dev.abc" → "dev.abc"）；没有返回 ""。
// 不认 "+build" 这类构建元数据（按语义不参与比较）。
func preOf(v string) string {
	loc := verRe.FindStringIndex(v)
	if loc == nil {
		return ""
	}
	rest := strings.TrimSpace(v[loc[1]:])
	if !strings.HasPrefix(rest, "-") {
		return ""
	}
	rest = strings.TrimPrefix(rest, "-")
	if i := strings.IndexByte(rest, '+'); i >= 0 {
		rest = rest[:i]
	}
	return rest
}

// comparePre 比较预发布标识：逐段比，数字按数值、其余按字典序。
func comparePre(a, b string) int {
	as, bs := strings.Split(a, "."), strings.Split(b, ".")
	for i := 0; i < len(as) || i < len(bs); i++ {
		if i >= len(as) {
			return -1
		}
		if i >= len(bs) {
			return 1
		}
		x, ex := strconv.Atoi(as[i])
		y, ey := strconv.Atoi(bs[i])
		if ex == nil && ey == nil {
			if x != y {
				if x > y {
					return 1
				}
				return -1
			}
			continue
		}
		if as[i] != bs[i] {
			if as[i] > bs[i] {
				return 1
			}
			return -1
		}
	}
	return 0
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
	// 数字段相同再比预发布标识：2.0.0 > 2.0.0-dev.xxx（正式版高于预发布）。
	pa, pb := preOf(a), preOf(b)
	if pa == pb {
		return 0
	}
	if pa == "" {
		return 1
	}
	if pb == "" {
		return -1
	}
	return comparePre(pa, pb)
}

// IsNewer latest 比 current 新。
func IsNewer(latest, current string) bool { return Compare(latest, current) > 0 }
