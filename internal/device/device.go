// Package device 是设备指纹 EID —— 必须和模组 `HwidClient`（Java）算出同一个值。
//
//	 eid = sha256("cogcraft-hwid-v1|" + machineId + "|" + ",".join(sorted(macs)))
//
// 算不出来（返回空 eid）比算错强：设备封只落一行 cogcraft_device，两端算的不一样
// 封禁就落不到同一行。宁可少一份台账也不猜。只上传 eid + 主机名 + 系统。
package device

import (
	"crypto/sha256"
	"encoding/hex"
	"os"
	"regexp"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"sync"
)

// SALT 指纹盐（模组侧同名常量）。
const SALT = "cogcraft-hwid-v1"

var (
	guidRe = regexp.MustCompile(`[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}`)
	macRe  = regexp.MustCompile(`\b(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}\b`)
)

// normalizeMACs 小写、去分隔符、去重（去掉全 0）、排序。
func normalizeMACs(raw []string) []string {
	seen := map[string]bool{}
	var out []string
	for _, m := range raw {
		var b strings.Builder
		for _, r := range strings.ToLower(m) {
			if (r >= '0' && r <= '9') || (r >= 'a' && r <= 'f') {
				b.WriteRune(r)
			}
		}
		v := b.String()
		if len(v) == 12 && !seen[v] && v != "000000000000" {
			seen[v] = true
			out = append(out, v)
		}
	}
	sort.Strings(out)
	return out
}

func sha256Hex(s string) string {
	h := sha256.Sum256([]byte(s))
	return hex.EncodeToString(h[:])
}

// EID 64 位设备码；machineId 和 MAC 都拿不到时空串。
func EID() string {
	mid := machineID()
	macs := macs()
	if mid == "" && len(macs) == 0 {
		return ""
	}
	return sha256Hex(SALT + "|" + mid + "|" + strings.Join(macs, ","))
}

// FullEID 完整指纹（含主机名/系统/架构/核数，仅留档不用于封禁）。
func FullEID() string {
	mid, mac := machineID(), macs()
	host, _ := os.Hostname()
	return sha256Hex(strings.Join([]string{
		SALT, mid, strings.Join(mac, ","), host,
		strings.ToLower(runtime.GOOS), runtime.GOARCH,
	}, "|") + "|" + strconv.Itoa(runtime.NumCPU()))
}

var (
	infoOnce sync.Once
	infoVal  map[string]string
)

// Info 登录时上报的设备信息 {eid, host, os}（缓存；不含原始 machineId / MAC）。
func Info() map[string]string {
	infoOnce.Do(func() {
		host, _ := os.Hostname()
		if len(host) > 64 {
			host = host[:64]
		}
		osLabel := osName()
		if len(osLabel) > 64 {
			osLabel = osLabel[:64]
		}
		infoVal = map[string]string{"eid": EID(), "host": host, "os": osLabel}
	})
	out := make(map[string]string, len(infoVal))
	for k, v := range infoVal {
		out[k] = v
	}
	return out
}


