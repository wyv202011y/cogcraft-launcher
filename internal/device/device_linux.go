//go:build linux

package device

import (
	"context"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/platform"
)

func machineID() string {
	for _, p := range []string{"/etc/machine-id", "/var/lib/dbus/machine-id"} {
		if b, err := os.ReadFile(p); err == nil {
			if v := strings.ToLower(strings.TrimSpace(string(b))); v != "" {
				return v
			}
		}
	}
	return ""
}

func macs() []string {
	// 对齐 Java 的 Linux 实现：来源 getifaddrs（没地址的接口不出现）+ 接口名带 ":" 是虚拟子接口
	names := map[string]bool{}
	out := platform.RunCapture(context.Background(), 5*time.Second, "ip", "-o", "addr", "show")
	for _, line := range strings.Split(out, "\n") {
		f := strings.Fields(line)
		if len(f) < 2 {
			continue
		}
		name := strings.SplitN(f[1], "@", 2)[0]
		names[strings.TrimRight(name, ":")] = true
	}
	ents, err := os.ReadDir("/sys/class/net")
	if err != nil {
		return nil
	}
	var raw []string
	for _, e := range ents {
		name := e.Name()
		if strings.Contains(name, ":") || !names[name] {
			continue
		}
		fb, err := os.ReadFile(filepath.Join("/sys/class/net", name, "flags"))
		if err != nil {
			continue
		}
		flags, err := strconv.ParseInt(strings.TrimSpace(string(fb)), 16, 64)
		if err != nil {
			continue
		}
		if flags&0x8 != 0 || flags&0x10 != 0 { // loopback / point-to-point
			continue
		}
		ab, err := os.ReadFile(filepath.Join("/sys/class/net", name, "address"))
		if err != nil {
			continue
		}
		if v := strings.TrimSpace(string(ab)); macRe.MatchString(v) {
			raw = append(raw, v)
		}
	}
	return normalizeMACs(raw)
}

func osName() string {
	b, err := os.ReadFile("/etc/os-release")
	if err == nil {
		for _, line := range strings.Split(string(b), "\n") {
			if strings.HasPrefix(line, "PRETTY_NAME=") {
				return strings.Trim(strings.TrimPrefix(line, "PRETTY_NAME="), `"`)
			}
		}
	}
	return "Linux"
}
