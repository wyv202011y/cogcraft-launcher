// Package redact 统一做日志/崩溃/上报用的敏感值打码。
//
// 单一口径：日志写盘前、崩溃导出前、上报前都走这里（docs/plans/2027-01-01-go-rewrite-plan.md §七）。
// 与 1.2.43 的 engine/crash.py redact_sensitive 对齐，并多补了 Bearer/query 里的 token。
package redact

import (
	"regexp"
	"strings"
)

// Mask 是打码后的占位符（与 1.2.4x 导出文件一致，玩家/管理都认得）。
const Mask = "[已隐藏]"

// 与 crash.py 一致的名单。
var secretFlags = []string{"--accessToken", "--clientToken", "--session", "--uuid", "--xuid",
	"--clientId", "--password"}

var secretKeys = []string{"accessToken", "clientToken", "session", "refreshToken", "token", "password"}

var flagSpace, flagEq, jsonVal []*regexp.Regexp

var bearerRe = regexp.MustCompile(`(?i)(Bearer\s+)\S+`)

func init() {
	for _, k := range secretFlags {
		flagSpace = append(flagSpace, regexp.MustCompile(`(?i)(`+regexp.QuoteMeta(k)+`)(\s+)(\S+)`))
		flagEq = append(flagEq, regexp.MustCompile(`(?i)(`+regexp.QuoteMeta(k)+`=)(\S+)`))
	}
	for _, k := range secretKeys {
		jsonVal = append(jsonVal, regexp.MustCompile(`(?i)("`+regexp.QuoteMeta(k)+`"\s*:\s*")([^"]*)(")`))
	}
}

// Text 返回打码后的文本。空串原样返回。
func Text(s string) string {
	if s == "" {
		return s
	}
	out := s
	for _, re := range flagSpace {
		out = re.ReplaceAllStringFunc(out, func(m string) string {
			sm := re.FindStringSubmatch(m)
			if len(sm) < 4 {
				return m
			}
			// `--accessToken --username x`：值是下一个旗标，说明本来就没给值，别把它吃了
			if strings.HasPrefix(sm[3], "--") {
				return m
			}
			return sm[1] + sm[2] + Mask
		})
	}
	for _, re := range flagEq {
		out = re.ReplaceAllStringFunc(out, func(m string) string {
			sm := re.FindStringSubmatch(m)
			if len(sm) < 3 {
				return m
			}
			return sm[1] + Mask
		})
	}
	for _, re := range jsonVal {
		out = re.ReplaceAllStringFunc(out, func(m string) string {
			sm := re.FindStringSubmatch(m)
			if len(sm) < 4 {
				return m
			}
			return sm[1] + Mask + sm[3]
		})
	}
	out = bearerRe.ReplaceAllString(out, "${1}"+Mask)
	return out
}

// Bytes 同 Text，方便直接处理日志尾巴/上报体。
func Bytes(b []byte) []byte {
	if len(b) == 0 {
		return b
	}
	return []byte(Text(string(b)))
}
