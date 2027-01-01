// Package hardware 跨平台硬件探测（Go 版 engine/hardware.py）—— 决定内存上限、JVM 档位、画质档位。
//
// 设计原则（沿用 1.x）：
//  1. 绝不 panic：任何一项探测失败降级成 nil，启动器不能因为读不到显卡就起不来；
//  2. 只读，不改任何系统设置；
//  3. 平台差异全在各 OS 文件里（build tag），这里只有共享的拼装/过滤逻辑。
package hardware

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/platform"
)

// CPU 处理器信息（cores/mhz 拿不到是 nil）。
type CPU struct {
	Name    string `json:"name"`
	Cores   *int   `json:"cores"`
	Threads int    `json:"threads"`
	Mhz     *int   `json:"mhz"`
}

// RAM 物理内存（MB）。
type RAM struct {
	TotalMB *int `json:"total_mb"`
	AvailMB *int `json:"avail_mb"`
}

// GPU 显卡；Discrete 只有 Windows 能判定（其余平台 nil）。
type GPU struct {
	Name     string `json:"name"`
	VramMB   int    `json:"vram_mb"`
	Discrete *bool  `json:"discrete"`
}

// Disk 磁盘报告：类型看数据目录所在那块物理盘，剩余空间看数据目录本身。
type Disk struct {
	Type   string `json:"type"`
	FreeMB *int   `json:"free_mb"`
	Drive  string `json:"drive"`
	Model  string `json:"model"`
	Count  int    `json:"count"`
	Multi  bool   `json:"multi"`
}

// Java 探测结果（Bits 极重要：32 位最大 1.5G 堆）。
type Java struct {
	Path    string  `json:"path"`
	Version *string `json:"version"`
	Major   *int    `json:"major"`
	Bits    *int    `json:"bits"`
	Vendor  *string `json:"vendor"`
}

// Report 完整硬件报告（字段与 1.x detect() 返回的 dict 对齐）。
type Report struct {
	OS         string `json:"os"` // windows / macos / linux
	OSRelease  string `json:"os_release"`
	Arch       string `json:"arch"`
	CPU        CPU    `json:"cpu"`
	RAM        RAM    `json:"ram"`
	GPU        []GPU  `json:"gpu"`
	Disk       Disk   `json:"disk"`
	PagefileMB *int   `json:"pagefile_mb"`
	Java       Java   `json:"java"`
}

// 各平台 sysInfo 的中间产物
type gpuRaw struct {
	Name   string
	RAM    int64 // 字节（Windows AdapterRAM）
	PNP    string
	VramMB int
}

type diskRaw struct {
	Type    string // MediaType / BusType 原文
	Bus     string
	Size    int64
	Model   string
	Letters []string
}

type sysInfo struct {
	CPUName    string
	CPUCores   *int
	CPUMhz     *int
	GPUs       []gpuRaw
	Disks      []diskRaw
	PagefileMB *int
	DiskType   string // linux: 根分区 SSD/HDD
}

// Detect 返回完整硬件报告；dataDir 是游戏资源实际所在目录（磁盘类型/剩余空间按它算）。
func Detect(ctx context.Context, javaExe, dataDir string) Report {
	total, avail := totalMemoryMB()
	si := sysInfoOS(ctx)

	gpus := filterJunk(si.GPUs)
	gpuOut := finalizeGPUs(gpus)

	if dataDir == "" {
		dataDir = os.Getenv("COGCRAFT_DATA_DIR")
	}
	if dataDir == "" {
		dataDir, _ = os.UserHomeDir()
	}
	disk := diskReportOS(si, dataDir)

	cpuName := strings.TrimSpace(si.CPUName)
	if cpuName == "" {
		cpuName = "未知"
	}

	return Report{
		OS:         osTag(),
		OSRelease:  osRelease(),
		Arch:       archName(),
		CPU:        CPU{Name: cpuName, Cores: si.CPUCores, Threads: runtime.NumCPU(), Mhz: si.CPUMhz},
		RAM:        RAM{TotalMB: total, AvailMB: avail},
		GPU:        gpuOut,
		Disk:       disk,
		PagefileMB: si.PagefileMB,
		Java:       DetectJava(ctx, javaExe),
	}
}

// filterJunk 过滤虚拟显卡（向日葵/Todesk/VMware/Parsec 会报一堆假显卡）；全被滤光时保留原表。
func filterJunk(gpus []gpuRaw) []gpuRaw {
	junk := []string{"virtual", "vmware", "parsec", "sunlogin", "todesk", "meta display",
		"basic display", "basic render", "remote", "oray", "hyper-v", "virtualbox"}
	var real []gpuRaw
	for _, g := range gpus {
		if strings.TrimSpace(g.Name) == "" {
			continue
		}
		low := strings.ToLower(g.Name)
		bad := false
		for _, j := range junk {
			if strings.Contains(low, j) {
				bad = true
				break
			}
		}
		if !bad {
			real = append(real, g)
		}
	}
	if len(real) == 0 {
		return gpus
	}
	return real
}

// DetectJava 探测 Java：版本、位数、厂商（-XshowSettings 输出在 stderr，必须合并读）。
func DetectJava(ctx context.Context, exe string) Java {
	if exe == "" {
		exe = "java"
	}
	j := Java{Path: exe}
	if !javaExists(exe) {
		return j
	}
	out := platform.RunCapture(ctx, 15*time.Second, exe, "-XshowSettings:properties", "-version")
	if out == "" {
		out = platform.RunCapture(ctx, 15*time.Second, exe, "-version")
	}
	for _, line := range strings.Split(out, "\n") {
		s := strings.TrimSpace(line)
		if strings.HasPrefix(s, "java.version =") {
			v := strings.TrimSpace(strings.TrimPrefix(s, "java.version ="))
			j.Version = &v
		} else if strings.HasPrefix(s, "java.vendor =") {
			v := strings.TrimSpace(strings.TrimPrefix(s, "java.vendor ="))
			j.Vendor = &v
		} else if strings.HasPrefix(s, "sun.arch.data.model =") {
			v := strings.TrimSpace(strings.TrimPrefix(s, "sun.arch.data.model ="))
			if n, err := strconv.Atoi(v); err == nil {
				j.Bits = &n
			}
		}
	}
	if j.Version != nil {
		parts := strings.Split(*j.Version, ".")
		idx := 0
		if parts[0] == "1" && len(parts) > 1 {
			idx = 1
		}
		if n, err := strconv.Atoi(parts[idx]); err == nil {
			j.Major = &n
		} else if len(parts) > 0 { // 21-ea 之类
			digits := strings.TrimRightFunc(parts[idx], func(r rune) bool { return r < '0' || r > '9' })
			if n, err := strconv.Atoi(digits); err == nil {
				j.Major = &n
			}
		}
	}
	return j
}

func javaExists(exe string) bool {
	if strings.ContainsAny(exe, `/\`) {
		_, err := os.Stat(exe)
		return err == nil
	}
	_, err := exec.LookPath(exe)
	return err == nil
}

// FreeMB path 所在分区剩余空间（MB）；拿不到 nil。
func FreeMB(path string) *int {
	b, err := diskFreeBytes(path)
	if err != nil {
		return nil
	}
	v := int(b >> 20)
	return &v
}

// JavaDir 随包 JRE 的 bin 目录（bench 需要传绝对路径 java 时用）。
func JavaDir() string { return filepath.Join("runtime", "bin") }

func intp(n int) *int        { return &n }
func strp(s string) *string  { return &s }

// QuickFingerprint 硬件粗指纹（CPU 架构/线程数/物理内存按 256MB 取整）：
// 用来判断硬件探测缓存（12 小时）还能不能用；三项都没变就复用上次结果。
func QuickFingerprint() string {
	total, _ := totalMemoryMB()
	ram := 0
	if total != nil {
		ram = *total
	}
	return runtime.GOARCH + "|" + strconv.Itoa(runtime.NumCPU()) + "|" + strconv.Itoa(ram/256)
}
