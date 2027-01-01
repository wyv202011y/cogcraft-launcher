//go:build windows

package device

import (
	"context"
	"strings"
	"time"

	"golang.org/x/sys/windows/registry"

	"cogcraft.top/launcher/internal/platform"
)

func machineID() string {
	if k, err := registry.OpenKey(registry.LOCAL_MACHINE, `SOFTWARE\Microsoft\Cryptography`, registry.QUERY_VALUE); err == nil {
		v, _, e := k.GetStringValue("MachineGuid")
		_ = k.Close()
		if e == nil {
			if m := guidRe.FindString(v); m != "" {
				return strings.ToLower(m)
			}
		}
	}
	// 极老系统/精简镜像：退一步问 CSProduct UUID
	out := platform.RunCapture(context.Background(), 6*time.Second, "wmic", "csproduct", "get", "uuid")
	if m := guidRe.FindString(out); m != "" {
		return strings.ToLower(m)
	}
	return ""
}

func macs() []string {
	// 逐条对齐 Java NetworkInterface：排除 loopback(24)/ppp(23)/tunnel(131)；
	// Windows 上 isVirtual() 恒 false，不等同于排除 vEthernet —— 也不能加 IP 过滤。
	ps := "Get-NetAdapter -IncludeHidden -ErrorAction SilentlyContinue | " +
		"Where-Object { $_.InterfaceType -notin 24,23,131 -and $_.MacAddress } | " +
		"Select-Object -ExpandProperty MacAddress | Out-String"
	out := platform.RunCapture(context.Background(), 8*time.Second,
		"powershell", "-NoProfile", "-NonInteractive", "-Command", ps)
	raw := macRe.FindAllString(out, -1)
	if len(raw) == 0 {
		// PowerShell 被策略禁掉：退回 getmac（只能按名字过滤虚拟网卡）
		out = platform.RunCapture(context.Background(), 6*time.Second, "getmac", "/fo", "csv", "/nh")
		for _, line := range strings.Split(out, "\n") {
			low := strings.ToLower(line)
			if containsAny(low, virtualHints) {
				continue
			}
			raw = append(raw, macRe.FindAllString(line, -1)...)
		}
	}
	return normalizeMACs(raw)
}

var virtualHints = []string{"virtual", "vmware", "virtualbox", "hyper-v", "vethernet",
	"tap-", "tun", "loopback", "docker", "br-", "veth"}

func containsAny(s string, list []string) bool {
	for _, h := range list {
		if strings.Contains(s, h) {
			return true
		}
	}
	return false
}

func osName() string {
	out := strings.TrimSpace(platform.RunCapture(context.Background(), 5*time.Second, "cmd", "/c", "ver"))
	for _, line := range strings.Split(out, "\n") {
		line = strings.TrimSpace(line)
		if line != "" && strings.Contains(line, "Windows") {
			return line
		}
	}
	return "Windows"
}
