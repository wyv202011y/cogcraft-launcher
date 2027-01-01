//go:build darwin

package hardware

import (
	"context"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/platform"
)

// totalMemoryMB macOS：sysctl hw.memsize + vm_stat（free+inactive+speculative）。
func totalMemoryMB() (*int, *int) {
	var total, avail *int
	out := strings.TrimSpace(platform.RunCapture(context.Background(), 5*time.Second, "sysctl", "-n", "hw.memsize"))
	if n, err := strconv.ParseInt(out, 10, 64); err == nil && n > 0 {
		total = intp(int(n >> 20))
	}
	vs := platform.RunCapture(context.Background(), 5*time.Second, "vm_stat")
	if a := parseVMStat(vs); a != nil {
		avail = a
	}
	return total, avail
}

var (
	rePageSize = regexp.MustCompile(`page size of (\d+) bytes`)
	reVMStat   = regexp.MustCompile(`^\s*([A-Za-z][A-Za-z \-]+):\s+(\d+)`)
)

// parseVMStat 页大小从表头读（Apple Silicon 16384 / Intel 4096，不能写死）。
func parseVMStat(text string) *int {
	if text == "" {
		return nil
	}
	page := int64(4096)
	if m := rePageSize.FindStringSubmatch(text); len(m) == 2 {
		if n, err := strconv.ParseInt(m[1], 10, 64); err == nil {
			page = n
		}
	}
	kv := map[string]int64{}
	for _, line := range strings.Split(text, "\n") {
		if m := reVMStat.FindStringSubmatch(line); len(m) == 3 {
			if n, err := strconv.ParseInt(m[2], 10, 64); err == nil {
				kv[strings.ToLower(strings.TrimSpace(m[1]))] = n
			}
		}
	}
	pages := kv["pages free"] + kv["pages inactive"] + kv["pages speculative"]
	if pages <= 0 {
		return nil
	}
	mb := int(pages * page >> 20)
	if mb <= 0 {
		return nil
	}
	return &mb
}

func sysInfoOS(ctx context.Context) sysInfo {
	si := sysInfo{}
	if name := strings.TrimSpace(platform.RunCapture(ctx, 5*time.Second, "sysctl", "-n", "machdep.cpu.brand_string")); name != "" {
		si.CPUName = name
	}
	if nc := strings.TrimSpace(platform.RunCapture(ctx, 5*time.Second, "sysctl", "-n", "hw.physicalcpu")); nc != "" {
		if n, err := strconv.Atoi(nc); err == nil && n > 0 {
			si.CPUCores = intp(n)
		}
	}
	out := platform.RunCapture(ctx, 15*time.Second, "system_profiler", "SPDisplaysDataType")
	for _, line := range strings.Split(out, "\n") {
		s := strings.TrimSpace(line)
		if strings.HasPrefix(s, "Chipset Model:") {
			si.GPUs = append(si.GPUs, gpuRaw{Name: strings.TrimSpace(strings.TrimPrefix(s, "Chipset Model:"))})
		}
	}
	return si
}

func finalizeGPUs(gpus []gpuRaw) []GPU {
	var out []GPU
	for _, g := range gpus {
		out = append(out, GPU{Name: g.Name, VramMB: g.VramMB, Discrete: nil})
	}
	return out
}

func diskReportOS(si sysInfo, dataDir string) Disk {
	return Disk{Type: "未知", FreeMB: FreeMB(dataDir), Count: 1, Multi: false}
}

func osTag() string { return "macos" }

func archName() string {
	if runtime.GOARCH == "amd64" {
		return "x86_64"
	}
	return runtime.GOARCH
}

func osRelease() string {
	return strings.TrimSpace(platform.RunCapture(context.Background(), 3*time.Second, "uname", "-r"))
}
