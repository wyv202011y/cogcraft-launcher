//go:build windows

package hardware

import (
	"context"
	"encoding/json"
	"regexp"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unsafe"

	"golang.org/x/sys/windows/registry"

	"cogcraft.top/launcher/internal/platform"
)

var (
	hwKernel32          = syscall.NewLazyDLL("kernel32.dll")
	procGlobalMemorySt  = hwKernel32.NewProc("GlobalMemoryStatusEx")
	procDiskFreeSpaceEx = hwKernel32.NewProc("GetDiskFreeSpaceExW")
)

type memoryStatusEx struct {
	Length               uint32
	MemoryLoad           uint32
	TotalPhys            uint64
	AvailPhys            uint64
	TotalPageFile        uint64
	AvailPageFile        uint64
	TotalVirtual         uint64
	AvailVirtual         uint64
	AvailExtendedVirtual uint64
}

// totalMemoryMB GlobalMemoryStatusEx —— 不依赖 wmic（Win11 已移除）。
func totalMemoryMB() (*int, *int) {
	var st memoryStatusEx
	st.Length = uint32(unsafe.Sizeof(st))
	r, _, _ := procGlobalMemorySt.Call(uintptr(unsafe.Pointer(&st)))
	if r == 0 {
		return nil, nil
	}
	return intp(int(st.TotalPhys >> 20)), intp(int(st.AvailPhys >> 20))
}

func diskFreeBytes(dir string) (int64, error) {
	p, err := syscall.UTF16PtrFromString(dir)
	if err != nil {
		return 0, err
	}
	var avail, total, free uint64
	r, _, e := procDiskFreeSpaceEx.Call(uintptr(unsafe.Pointer(p)),
		uintptr(unsafe.Pointer(&avail)), uintptr(unsafe.Pointer(&total)), uintptr(unsafe.Pointer(&free)))
	if r == 0 {
		return 0, e
	}
	return int64(avail), nil
}

const winSysScript = `
$ErrorActionPreference='SilentlyContinue'
$cpu = Get-CimInstance Win32_Processor | Select-Object -First 1
$gpu = @(Get-CimInstance Win32_VideoController | ForEach-Object {
  [PSCustomObject]@{ name=[string]$_.Name; ram=[int64]$_.AdapterRAM; pnp=[string]$_.PNPDeviceID }
})
$disks = @()
$pd = @(Get-PhysicalDisk)
if ($pd.Count -gt 0) {
  foreach ($d in $pd) {
    $letters = @()
    try {
      $letters = @(Get-Partition -DiskNumber $d.DeviceId | Where-Object { $_.DriveLetter } |
                   ForEach-Object { [string]$_.DriveLetter })
    } catch {}
    $disks += [PSCustomObject]@{
      type=[string]$d.MediaType; bus=[string]$d.BusType; size=[int64]$d.Size;
      model=[string]$d.FriendlyName; letters=$letters
    }
  }
} else {
  foreach ($d in @(Get-CimInstance Win32_DiskDrive)) {
    $disks += [PSCustomObject]@{
      type=''; bus=[string]$d.InterfaceType; size=[int64]$d.Size;
      model=[string]$d.Model; letters=@()
    }
  }
}
$pf = @(Get-CimInstance Win32_PageFileUsage | ForEach-Object { $_.AllocatedBaseSize })
[PSCustomObject]@{
  cpu_name   = $cpu.Name
  cpu_cores  = [int]$cpu.NumberOfCores
  cpu_threads= [int]$cpu.NumberOfLogicalProcessors
  cpu_mhz    = [int]$cpu.MaxClockSpeed
  gpus       = $gpu
  disks      = $disks
  pagefile_mb= $(if($pf.Count -gt 0){[int]($pf | Measure-Object -Sum).Sum}else{-1})
} | ConvertTo-Json -Compress -Depth 5
`

type flexStrings []string

func (f *flexStrings) UnmarshalJSON(b []byte) error {
	b = []byte(strings.TrimSpace(string(b)))
	if len(b) == 0 || string(b) == "null" {
		return nil
	}
	if b[0] == '[' {
		var arr []string
		if err := json.Unmarshal(b, &arr); err != nil {
			return err
		}
		*f = arr
		return nil
	}
	var one string
	if err := json.Unmarshal(b, &one); err != nil {
		return nil // 数字/对象之类直接忽略
	}
	*f = []string{one}
	return nil
}

type winSysPayload struct {
	CPUName    string `json:"cpu_name"`
	CPUCores   int    `json:"cpu_cores"`
	CPUThreads int    `json:"cpu_threads"`
	CPUMhz     int    `json:"cpu_mhz"`
	GPUs       []struct {
		Name string `json:"name"`
		RAM  int64  `json:"ram"`
		PNP  string `json:"pnp"`
	} `json:"gpus"`
	Disks []struct {
		Type    string      `json:"type"`
		Bus     string      `json:"bus"`
		Size    int64       `json:"size"`
		Model   string      `json:"model"`
		Letters flexStrings `json:"letters"`
	} `json:"disks"`
	PagefileMB int `json:"pagefile_mb"`
}

func sysInfoOS(ctx context.Context) sysInfo {
	out := platform.RunCapture(ctx, 25*time.Second, "powershell", "-NoProfile", "-NonInteractive", "-Command", winSysScript)
	if strings.TrimSpace(out) == "" {
		return sysInfo{}
	}
	var p winSysPayload
	// PowerShell 可能把单个对象输出成数组（ConvertTo-Json 行为差异）：找第一个 { 起头试解
	idx := strings.Index(out, "{")
	if idx < 0 {
		return sysInfo{}
	}
	if err := json.Unmarshal([]byte(strings.TrimSpace(out[idx:])), &p); err != nil {
		return sysInfo{}
	}
	si := sysInfo{CPUName: p.CPUName, PagefileMB: intp(p.PagefileMB)}
	if p.CPUCores > 0 {
		si.CPUCores = intp(p.CPUCores)
	}
	if p.CPUMhz > 0 {
		si.CPUMhz = intp(p.CPUMhz)
	}
	for _, g := range p.GPUs {
		si.GPUs = append(si.GPUs, gpuRaw{Name: g.Name, RAM: g.RAM, PNP: g.PNP})
	}
	for _, d := range p.Disks {
		si.Disks = append(si.Disks, diskRaw{Type: d.Type, Bus: d.Bus, Size: d.Size, Model: d.Model, Letters: d.Letters})
	}
	return si
}

// ── 独显/核显判定（WMI 不说哪个是独显；名字是唯一可靠线索）──

var reDiscrete = regexp.MustCompile(`(?i)\b(rtx|gtx|geforce|quadro|tesla|titan|radeon\s+(rx|pro|vii)|firepro|instinct|intel\(r\)\s+arc|arc\(tm\)\s+a\d)`)
var reIntegrated = regexp.MustCompile(`(?i)intel\(r\)?\s*(hd|uhd|iris|graphics)|radeon\(tm\)\s*graphics|amd\s+radeon\s+graphics|radeon\s+vega\s+\d+\s+graphics|microsoft basic|llvmpipe|swiftshader`)

// registryVRAM 注册表真显存（AdapterRAM 32 位字段，>4GB 一律报 4096）。
func registryVRAM() map[string]int {
	out := map[string]int{}
	base := `SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}`
	for i := 0; i < 32; i++ {
		k, err := registry.OpenKey(registry.LOCAL_MACHINE, base+`\`+pad4(i), registry.QUERY_VALUE)
		if err != nil {
			continue
		}
		name, _, e1 := k.GetStringValue("DriverDesc")
		qw, _, e2 := k.GetIntegerValue("HardwareInformation.qwMemorySize")
		_ = k.Close()
		if e1 == nil && name != "" {
			v := 0
			if e2 == nil {
				v = int(qw >> 20)
			}
			out[name] = v
		}
	}
	return out
}

func pad4(i int) string {
	s := strconv.Itoa(i)
	for len(s) < 4 {
		s = "0" + s
	}
	return s
}

func finalizeGPUs(gpus []gpuRaw) []GPU {
	reg := registryVRAM()
	seen := map[string]bool{}
	var out []GPU
	for _, g := range gpus {
		name := strings.TrimSpace(g.Name)
		if name == "" || seen[name] {
			continue
		}
		seen[name] = true
		vram := 0
		if g.RAM > 0 {
			vram = int(g.RAM >> 20)
		}
		real, ok := reg[name]
		if !ok {
			for rn, rv := range reg {
				if rn != "" && (strings.Contains(rn, name) || strings.Contains(name, rn)) {
					real, ok = rv, true
					break
				}
			}
		}
		if ok && (vram == 0 || real > vram) {
			vram = real
		}
		discrete := reDiscrete.MatchString(name)
		if !discrete && reIntegrated.MatchString(name) {
			discrete = false
		} else if !discrete && vram >= 2048 {
			discrete = true
		}
		out = append(out, GPU{Name: name, VramMB: vram, Discrete: boolp(discrete)})
	}
	sort.SliceStable(out, func(i, j int) bool {
		if *out[i].Discrete != *out[j].Discrete {
			return *out[i].Discrete
		}
		return out[i].VramMB > out[j].VramMB
	})
	return out
}

func boolp(b bool) *bool { return &b }

// normDiskType "SSD" / "HDD" / ""（判断不了就说不知道，别瞎猜）。
func normDiskType(d diskRaw) string {
	t := strings.ToLower(d.Type)
	if strings.Contains(t, "ssd") {
		return "SSD"
	}
	if strings.Contains(t, "hdd") {
		return "HDD"
	}
	if strings.Contains(strings.ToLower(d.Bus), "nvme") {
		return "SSD"
	}
	return ""
}

var reDriveLetter = regexp.MustCompile(`^\s*([A-Za-z]):`)

func diskReportOS(si sysInfo, dataDir string) Disk {
	drive := ""
	if m := reDriveLetter.FindStringSubmatch(dataDir); len(m) == 2 {
		drive = strings.ToUpper(m[1])
	}
	var live []diskRaw
	for _, d := range si.Disks {
		if d.Size > 0 {
			live = append(live, d)
		}
	}
	// 按盘符对到数据目录所在那块物理盘
	for _, d := range live {
		for _, l := range d.Letters {
			if drive != "" && strings.ToUpper(strings.TrimRight(l, ":")) == drive {
				t := normDiskType(d)
				if t == "" {
					t = "未知"
				}
				return Disk{Type: t, FreeMB: FreeMB(dataDir), Drive: drive, Model: d.Model, Count: len(live), Multi: len(live) > 1}
			}
		}
	}
	if len(live) == 1 { // 整机只有一块盘：必然是它
		d := live[0]
		t := normDiskType(d)
		if t == "" {
			t = "未知"
		}
		return Disk{Type: t, FreeMB: FreeMB(dataDir), Drive: drive, Model: d.Model, Count: 1, Multi: false}
	}
	return Disk{Type: "未知", FreeMB: FreeMB(dataDir), Drive: drive, Count: len(live), Multi: len(live) > 1}
}

func osTag() string { return "windows" }

func archName() string {
	switch runtime.GOARCH {
	case "amd64":
		return "AMD64"
	case "arm64":
		return "ARM64"
	case "386":
		return "x86"
	}
	return runtime.GOARCH
}

func osRelease() string {
	k, err := registry.OpenKey(registry.LOCAL_MACHINE, `SOFTWARE\Microsoft\Windows NT\CurrentVersion`, registry.QUERY_VALUE)
	if err != nil {
		return ""
	}
	defer k.Close()
	if b, _, err := k.GetStringValue("CurrentBuildNumber"); err == nil && b != "" {
		return "10.0." + b
	}
	return ""
}
