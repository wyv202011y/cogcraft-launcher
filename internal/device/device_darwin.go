//go:build darwin

package device

import (
	"context"
	"regexp"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/platform"
)

var uuidRe = regexp.MustCompile(`"IOPlatformUUID"\s*=\s*"([^"]+)"`)

func machineID() string {
	out := platform.RunCapture(context.Background(), 6*time.Second, "ioreg", "-rd1", "-c", "IOPlatformExpertDevice")
	if m := uuidRe.FindStringSubmatch(out); len(m) == 2 {
		return strings.ToLower(strings.TrimSpace(m[1]))
	}
	return ""
}

func macs() []string {
	out := platform.RunCapture(context.Background(), 6*time.Second, "ifconfig", "-a")
	type block struct {
		name  string
		lines []string
	}
	var blocks []block
	cur := -1
	for _, line := range strings.Split(out, "\n") {
		if line == "" {
			continue
		}
		if line[0] != ' ' && line[0] != '\t' && strings.HasSuffix(line, ":") {
			blocks = append(blocks, block{name: strings.TrimSuffix(line, ":")})
			cur = len(blocks) - 1
			continue
		}
		if cur >= 0 {
			blocks[cur].lines = append(blocks[cur].lines, line)
		}
	}
	var raw []string
	for _, b := range blocks {
		if strings.HasPrefix(b.name, "lo") { // isLoopback
			continue
		}
		hasAddr := false
		for _, l := range b.lines {
			if strings.Contains(l, " inet ") || strings.Contains(l, " inet6 ") {
				hasAddr = true
				break
			}
		}
		if !hasAddr { // Java 枚举基于 getifaddrs：没地址的接口不出现
			continue
		}
		p2p := false
		for _, l := range b.lines {
			if strings.Contains(l, "-->") {
				p2p = true
				break
			}
		}
		if p2p { // utun/gif/stf 这类点对点接口
			continue
		}
		for _, l := range b.lines {
			if m := macRe.FindString(l); m != "" {
				raw = append(raw, m)
			}
		}
	}
	return normalizeMACs(raw)
}

func osName() string {
	v := strings.TrimSpace(platform.RunCapture(context.Background(), 3*time.Second, "sw_vers", "-productVersion"))
	if v != "" {
		return "macOS " + v
	}
	return "macOS"
}
