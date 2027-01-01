//go:build linux

package hardware

import (
	"context"
	"os"
	"runtime"
	"strconv"
	"strings"
	"syscall"
	"time"

	"golang.org/x/sys/unix"

	"cogcraft.top/launcher/internal/platform"
)

// totalMemoryMB Linux：/proc/meminfo。
func totalMemoryMB() (*int, *int) {
	b, err := os.ReadFile("/proc/meminfo")
	if err != nil {
		return nil, nil
	}
	kv := map[string]int{}
	for _, line := range strings.Split(string(b), "\n") {
		f := strings.Fields(line)
		if len(f) >= 2 {
			if n, err := strconv.Atoi(f[1]); err == nil {
				kv[strings.TrimRight(f[0], ":")] = n // kB
			}
		}
	}
	var total, avail *int
	if v := kv["MemTotal"] / 1024; v > 0 {
		total = intp(v)
	}
	a := kv["MemAvailable"]
	if a == 0 {
		a = kv["MemFree"]
	}
	if v := a / 1024; v > 0 {
		avail = intp(v)
	}
	return total, avail
}

func sysInfoOS(ctx context.Context) sysInfo {
	si := sysInfo{}
	if b, err := os.ReadFile("/proc/cpuinfo"); err == nil {
		type coreKey struct{ phys, core string }
		cores := map[coreKey]bool{}
		curPhys, curCore := "", ""
		mhz := 0
		for _, line := range strings.Split(string(b), "\n") {
			if strings.HasPrefix(line, "model name") {
				if si.CPUName == "" {
					if i := strings.Index(line, ":"); i >= 0 {
						si.CPUName = strings.TrimSpace(line[i+1:])
					}
				}
			} else if strings.HasPrefix(line, "physical id") {
				curPhys = strings.TrimSpace(line[strings.Index(line, ":")+1:])
			} else if strings.HasPrefix(line, "core id") {
				curCore = strings.TrimSpace(line[strings.Index(line, ":")+1:])
				cores[coreKey{curPhys, curCore}] = true
			} else if strings.HasPrefix(line, "cpu MHz") {
				if i := strings.Index(line, ":"); i >= 0 {
					if v, err := strconv.ParseFloat(strings.TrimSpace(line[i+1:]), 64); err == nil && int(v) > mhz {
						mhz = int(v)
					}
				}
			}
		}
		if len(cores) > 0 {
			si.CPUCores = intp(len(cores))
		}
		if mhz > 0 {
			si.CPUMhz = intp(mhz)
		}
	}

	si.DiskType = rootDiskType()

	// 显卡
	out := platform.RunCapture(ctx, 5*time.Second, "lspci")
	for _, line := range strings.Split(out, "\n") {
		if strings.Contains(line, "VGA compatible") || strings.Contains(line, "3D controller") || strings.Contains(line, "Display controller") {
			name := line
			if i := strings.Index(line, ": "); i >= 0 {
				name = line[i+2:]
			}
			si.GPUs = append(si.GPUs, gpuRaw{Name: strings.TrimSpace(name)})
		}
	}
	return si
}

// rootDiskType 根分区是 SSD 还是 HDD（/proc/partitions → /sys/block/<dev>/queue/rotational）。
func rootDiskType() string {
	fi, err := os.Stat("/")
	if err != nil {
		return ""
	}
	st, ok := fi.Sys().(*syscall.Stat_t)
	if !ok {
		return ""
	}
	rdev := uint64(st.Dev)
	major := unix.Major(rdev)
	minor := unix.Minor(rdev)
	b, err := os.ReadFile("/proc/partitions")
	if err != nil {
		return ""
	}
	name := ""
	for _, line := range strings.Split(string(b), "\n") {
		f := strings.Fields(line)
		if len(f) == 4 {
			maj, e1 := strconv.Atoi(f[0])
			min, e2 := strconv.Atoi(f[1])
			if e1 == nil && e2 == nil && uint32(maj) == major && uint32(min) == minor {
				name = f[3]
				break
			}
		}
	}
	if name == "" {
		return ""
	}
	base := strings.TrimRight(name, "0123456789")
	rot, err := os.ReadFile("/sys/block/" + base + "/queue/rotational")
	if err != nil {
		return ""
	}
	if strings.TrimSpace(string(rot)) == "1" {
		return "HDD"
	}
	return "SSD"
}

func finalizeGPUs(gpus []gpuRaw) []GPU {
	var out []GPU
	for _, g := range gpus {
		out = append(out, GPU{Name: g.Name, VramMB: g.VramMB, Discrete: nil})
	}
	return out
}

func diskReportOS(si sysInfo, dataDir string) Disk {
	t := si.DiskType
	if t == "" {
		t = "未知"
	}
	return Disk{Type: t, FreeMB: FreeMB(dataDir), Count: 1, Multi: false}
}

func osTag() string { return "linux" }

func archName() string {
	switch runtime.GOARCH {
	case "amd64":
		return "x86_64"
	case "arm64":
		return "aarch64"
	case "386":
		return "i386"
	}
	return runtime.GOARCH
}

func osRelease() string {
	if b, err := os.ReadFile("/proc/sys/kernel/osrelease"); err == nil {
		return strings.TrimSpace(string(b))
	}
	return ""
}
