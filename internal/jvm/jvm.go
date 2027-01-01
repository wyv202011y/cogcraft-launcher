// Package jvm 内存与 JVM 参数策略（Go 版 engine/jvm.py）—— 启动器的「安全阀」。
//
// 核心目标（按优先级）：
//  1. 玩家点「进入游戏」不能因为堆开太大而启动失败
//  2. 不能把系统内存吃光导致整机卡死
//  3. 不能因为堆开太小而在游戏里 OOM 崩溃
//  4. 玩家可以手动调，但调不过硬上限，并且必须看到明确警告
//
// 所有结论都基于 hardware.Report 的真实数据，不猜。
package jvm

import (
	"fmt"
	"io"
	"math"
	"os"
	"regexp"

	"cogcraft.top/launcher/internal/bench"
	"cogcraft.top/launcher/internal/hardware"
)

// ─────────────── 档位定义 ───────────────

type memTier struct {
	ceilingMB int
	simpleMB  int
	fullMB    int
	fullOK    bool
}

var memoryTiers = []memTier{
	{6 * 1024, 2560, 2560, false},       // 6G 以下：只能跑精简
	{8 * 1024, 4096, 4096, false},       // 8G：精简，勉强
	{12 * 1024, 4096, 6144, true},       // 8~12G：高配可行但偏紧
	{16 * 1024, 5120, 8192, true},       // 12~16G：舒服
	{24 * 1024, 6144, 8192, true},       // 16~24G
	{32 * 1024, 8192, 10240, true},      // 24~32G
	{1_000_000_000, 10240, 12288, true}, // 32G+：客户端 12G 足够，再多收益递减
}

const (
	MinXmxMB        = 2048 // 整合包 120+ 模组，低于此基本必 OOM
	SystemReserveMB = 4096 // 给操作系统和浏览器留的量
	HardRatio       = 0.6  // 最多占物理内存 60%
	MaxXmxCap       = 16384
)

func tierFor(totalMB int, variant string) (int, bool) {
	for _, t := range memoryTiers {
		if totalMB <= t.ceilingMB {
			if variant == "simple" {
				return t.simpleMB, t.fullOK
			}
			return t.fullMB, t.fullOK
		}
	}
	if variant == "simple" {
		return 10240, true
	}
	return 12288, true
}

// HardCeiling 绝对不允许超过的堆上限：比例、预留、绝对上限三者取最小。
func HardCeiling(totalMB int) int {
	byRatio := int(float64(totalMB) * HardRatio)
	byReserve := totalMB - SystemReserveMB
	if byReserve < MinXmxMB {
		byReserve = MinXmxMB
	}
	base := byRatio
	if totalMB > SystemReserveMB && byReserve < base {
		base = byReserve
	}
	if base > MaxXmxCap {
		base = MaxXmxCap
	}
	if base < MinXmxMB {
		base = MinXmxMB
	}
	return base
}

// ─────────────── 版本选择 ───────────────

func ramTotal(hw hardware.Report) int {
	if hw.RAM.TotalMB == nil {
		return 0
	}
	return *hw.RAM.TotalMB
}

func ramAvail(hw hardware.Report) int {
	if hw.RAM.AvailMB == nil {
		return 0
	}
	return *hw.RAM.AvailMB
}

func threadCount(hw hardware.Report) int { return hw.CPU.Threads }

func maxVram(hw hardware.Report) int {
	m := 0
	for _, g := range hw.GPU {
		if g.VramMB > m {
			m = g.VramMB
		}
	}
	return m
}

func javaBits(hw hardware.Report) int {
	if hw.Java.Bits == nil {
		return 0
	}
	return *hw.Java.Bits
}

func javaMajor(hw hardware.Report) int {
	if hw.Java.Major == nil {
		return 0
	}
	return *hw.Java.Major
}

// RecommendVariant 根据硬件 + 实测推荐整合包版本，返回 (variant, 理由)。
// 第一层是硬约束（吃穿不了：内存太小必 OOM、32 位 Java 1.5G 上限），第二层信实测，
// 没实测才退回启发式。
func RecommendVariant(hw hardware.Report, benchRes *bench.Result) (string, string) {
	total := ramTotal(hw)
	threads := threadCount(hw)
	vram := maxVram(hw)

	if total > 0 && total < 8*1024 {
		return "simple", fmt.Sprintf("物理内存仅 %d GB，高配版会 OOM", total/1024)
	}
	if javaBits(hw) == 32 {
		return "simple", "检测到 32 位 Java（堆上限 1.5G），只能跑精简版"
	}
	if total > 0 && total < 12*1024 {
		return "simple", fmt.Sprintf("物理内存 %d GB，精简版更稳", total/1024)
	}

	if benchRes != nil && benchRes.OK {
		r := benchRes.Ratios
		detail := fmt.Sprintf("单核 %.2f× · 内存 %.2f× · GC %.2f× · 停顿 %.1fms",
			r.Int, r.Mem, r.GC, benchNum(benchRes.Raw, "stall_ms"))
		if benchRes.Verdict == "simple" {
			return "simple", fmt.Sprintf("性能实测 %.2f× 低于 %.2f 阈值（%s）", benchRes.Score, benchRes.ThresholdFull, detail)
		}
		return "full", fmt.Sprintf("性能实测 %.2f×，通过高配门槛（%s）", benchRes.Score, detail)
	}

	if threads > 0 && threads < 4 {
		return "simple", fmt.Sprintf("CPU 仅 %d 线程，高配版会明显卡顿", threads)
	}
	if vram > 0 && vram < 2048 {
		return "simple", fmt.Sprintf("显存仅 %d MB，高配版的光影/材质负载过重", vram)
	}
	if len(hw.GPU) == 0 {
		return "simple", "未检测到可用显卡，保守选择精简版"
	}
	return "full", "硬件满足高配版要求（未跑性能实测）"
}

func benchNum(raw map[string]any, key string) float64 {
	if raw == nil {
		return 0
	}
	if f, ok := raw[key].(float64); ok {
		return f
	}
	return 0
}

// ─────────────── JVM 参数 ───────────────

// G1Args Aikar 的 G1 参数（去掉 AlwaysPreTouch：客户端会白屏多 10~30 秒）。
var G1Args = []string{
	"-XX:+UseG1GC",
	"-XX:+ParallelRefProcEnabled",
	"-XX:MaxGCPauseMillis=200",
	"-XX:+UnlockExperimentalVMOptions",
	"-XX:+DisableExplicitGC",
	"-XX:G1NewSizePercent=30",
	"-XX:G1MaxNewSizePercent=40",
	"-XX:G1HeapRegionSize=8M",
	"-XX:G1ReservePercent=20",
	"-XX:G1HeapWastePercent=5",
	"-XX:G1MixedGCCountTarget=4",
	"-XX:G1MixedGCLiveThresholdPercent=90",
	"-XX:G1RSetUpdatingPauseTimePercent=5",
	"-XX:SurvivorRatio=32",
	"-XX:MaxTenuringThreshold=1",
	"-XX:+PerfDisableSharedMem",
	"-XX:+UseStringDeduplication",
}

// CommonArgs 与内存无关、每台机器都该带的。
var CommonArgs = []string{
	"-Djava.net.preferIPv4Stack=true", // 只有 IPv6 的域名会让无 IPv6 机器卡 40 秒
	"-Dfile.encoding=UTF-8",
}

// PackLiveMB 整合包跑稳后常驻堆里的对象量估算（不是推荐堆大小）。
var PackLiveMB = map[string]int{"simple": 2560, "full": 4096}

const (
	HeapUtilTarget = 0.60 // 堆 ≈ 驻留集/0.60
	HeapMaxFactor  = 2.0  // 堆最多放到驻留集 2 倍
)

func roundMB(v float64, step int) int {
	return (int(v) + step - 1) / step * step
}

// DetectMode 探测这台电脑适合的 JVM 模式（纯函数）：lite 省内存 / balanced 均衡；GC 一律 G1。
func DetectMode(hw hardware.Report, variant string, benchRes *bench.Result) map[string]any {
	total := ramTotal(hw)
	if total <= 0 {
		total = 8192 // 读不到按 8G 保守算
	}
	threads := threadCount(hw)
	if threads <= 0 {
		threads = 4
	}
	b := javaBits(hw)

	family := "full"
	if variant == "simple" {
		family = "simple"
	}
	live := PackLiveMB[family]
	ceiling := HardCeiling(total)
	if b == 32 {
		if 1536 < ceiling {
			ceiling = 1536
		}
	}

	util := HeapUtilTarget
	if benchRes != nil && benchRes.OK {
		stall := benchNum(benchRes.Raw, "stall_ms")
		ref := bench.BaselineStallMs()
		if ref > 0 && stall > ref*2 {
			util = 0.55
		}
	}

	xmx := roundMB(math.Min(float64(live)/util, float64(live)*HeapMaxFactor), 256)
	if xmx > ceiling {
		xmx = ceiling
	}
	if xmx < MinXmxMB && ceiling >= MinXmxMB {
		xmx = MinXmxMB
	}
	if xmx < 512 {
		xmx = 512
	}

	if total < 12*1024 || threads < 4 || b == 32 {
		return map[string]any{
			"mode": "lite", "label": "省内存模式", "gc": "G1", "heap_mb": xmx, "live_mb": live,
			"reason": fmt.Sprintf("%d GB 内存 / %d 线程，资源紧张 → 堆收在安全上限内（%d MB），G1 精简参数", total/1024, threads, xmx),
		}
	}
	return map[string]any{
		"mode": "balanced", "label": "均衡模式", "gc": "G1", "heap_mb": xmx, "live_mb": live,
		"reason": fmt.Sprintf("%d GB 内存 / %d 线程 → 堆≈驻留集/0.60（%d MB），G1 调优参数", total/1024, threads, xmx),
	}
}

// Warning 给界面展示的警告条。
type Warning struct {
	Level string `json:"level"`
	Text  string `json:"text"`
}

// Recommend 产出最终 JVM 配置（xmx/xms/gc/jvm_args/warnings/ceiling/mode…）。
func Recommend(hw hardware.Report, variant string, userXmx *int, benchRes *bench.Result) map[string]any {
	var warnings []Warning
	total := ramTotal(hw)
	avail := ramAvail(hw)

	if total <= 0 {
		total = 8192
		warnings = append(warnings, Warning{"warn", "无法读取物理内存，已按 8 GB 保守配置"})
	}

	_, fullOK := tierFor(total, variant)
	ceiling := HardCeiling(total)
	mode := DetectMode(hw, variant, benchRes)
	jmajor := javaMajor(hw)

	if javaBits(hw) == 32 {
		if 1536 < ceiling {
			ceiling = 1536
		}
		warnings = append(warnings, Warning{"danger",
			"检测到 32 位 Java，堆内存最大只能用 1.5 GB。请使用启动器自带的 64 位 Java。"})
	}

	if variant == "full" && !fullOK {
		warnings = append(warnings, Warning{"warn",
			fmt.Sprintf("物理内存 %d GB 跑高配版会比较吃力，建议改用精简版", total/1024)})
	}

	var xmx int
	autoClamped := false
	if userXmx == nil {
		xmx = mode["heap_mb"].(int)
	} else {
		xmx = *userXmx
	}
	if xmx > ceiling {
		if userXmx != nil {
			warnings = append(warnings, Warning{"warn",
				fmt.Sprintf("你设置的内存 %d MB 超过本机安全上限 %d MB，已自动下调（否则可能导致游戏启动失败或系统卡死）", xmx, ceiling)})
		} else {
			autoClamped = true
		}
		xmx = ceiling
	}
	if xmx < MinXmxMB && ceiling >= MinXmxMB {
		warnings = append(warnings, Warning{"warn", fmt.Sprintf("内存低于 %d MB 时游戏极可能内存溢出，已上调", MinXmxMB)})
		xmx = MinXmxMB
	}
	if xmx < 512 {
		xmx = 512
	}

	if avail > 0 && xmx+1536 > avail {
		warnings = append(warnings, Warning{"warn",
			fmt.Sprintf("当前可用内存只有 %d MB，建议先关闭浏览器/其他游戏再启动", avail)})
	}

	if pf := hw.PagefileMB; pf != nil && (*pf == 0 || *pf == -1) {
		if float64(xmx) > float64(total)*0.5 {
			warnings = append(warnings, Warning{"warn", "系统页面文件似乎未启用，大内存配置可能启动失败"})
		}
	}

	if fm := hw.Disk.FreeMB; fm != nil && *fm < 6000 {
		warnings = append(warnings, Warning{"warn",
			fmt.Sprintf("安装盘剩余空间仅 %d MB，客户端完整安装约需 3~5 GB", *fm)})
	}

	gcList := append([]string{}, G1Args...)
	if xmx < 4096 {
		filtered := gcList[:0]
		for _, a := range gcList {
			if a != "-XX:+UseStringDeduplication" {
				filtered = append(filtered, a)
			}
		}
		gcList = filtered
	}

	xms := xmx
	if xms > 2048 {
		xms = 2048
	}

	jvmArgs := []string{fmt.Sprintf("-Xms%dM", xms), fmt.Sprintf("-Xmx%dM", xmx)}
	jvmArgs = append(jvmArgs, gcList...)
	jvmArgs = append(jvmArgs, CommonArgs...)
	jvmArgs = append(jvmArgs,
		"-Dfml.ignoreInvalidMinecraftCertificates=true",
		"-Dfml.ignorePatchDiscrepancies=true")
	_ = jmajor

	return map[string]any{
		"variant":       variant,
		"xmx_mb":        xmx,
		"xms_mb":        xms,
		"gc":            "G1",
		"jvm_args":      jvmArgs,
		"warnings":      warnings,
		"ceiling_mb":    ceiling,
		"total_ram_mb":  total,
		"avail_ram_mb":  avail,
		"auto_clamped":  autoClamped,
		"mode":          mode["mode"],
		"mode_label":    mode["label"],
		"mode_reason":   mode["reason"],
	}
}

// Describe 给人看的硬件摘要（启动器首页显示）。
func Describe(hw hardware.Report) string {
	cpuName := hw.CPU.Name
	if cpuName == "" {
		cpuName = "未知"
	}
	threads := hw.CPU.Threads
	gpuS := "未检测到"
	if len(hw.GPU) > 0 {
		gpuS = hw.GPU[0].Name
	}
	if v := maxVram(hw); v > 0 {
		gpuS += fmt.Sprintf(" (%d MB)", v)
	}
	memS := "内存 ? GB"
	if hw.RAM.TotalMB != nil {
		memS = fmt.Sprintf("内存 %d GB", *hw.RAM.TotalMB/1024)
	}
	if a := ramAvail(hw); a > 0 {
		memS += fmt.Sprintf("（可用 %d GB）", a/1024)
	}
	diskType := hw.Disk.Type
	if diskType == "" {
		diskType = "未知"
	}
	return fmt.Sprintf("CPU  %s（%d 线程）\n%s\n显卡 %s\n磁盘 %s", cpuName, threads, memS, gpuS, diskType)
}

// ─────────────── 崩溃后处理：OOM 识别 ───────────────

type oomPattern struct {
	re   *regexp.Regexp
	kind string
}

var oomPatterns = []oomPattern{
	{regexp.MustCompile(`java\.lang\.OutOfMemoryError`), "heap"},
	{regexp.MustCompile(`Java heap space`), "heap"},
	{regexp.MustCompile(`GC overhead limit exceeded`), "heap"},
	{regexp.MustCompile(`Unable to allocate`), "heap"},
	{regexp.MustCompile(`Could not reserve enough space`), "system"},
	{regexp.MustCompile(`insufficient memory for the Java Runtime`), "system"},
	{regexp.MustCompile(`Error occurred during initialization of VM`), "system"},
	{regexp.MustCompile(`CompressedOops`), "system"},
}

// ScanLogForOOM 检查日志尾部（默认 2MB）有没有 OOM；命中返回 {kind, patterns, log}，否则 nil。
// 只读日志尾部 —— 大日志整读会卡住。
func ScanLogForOOM(logPath string, tailBytes int64) map[string]any {
	if tailBytes <= 0 {
		tailBytes = 2 * 1024 * 1024
	}
	f, err := os.Open(logPath)
	if err != nil {
		return nil
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil {
		return nil
	}
	if st.Size() > tailBytes {
		if _, err := f.Seek(st.Size()-tailBytes, io.SeekStart); err != nil {
			return nil
		}
	}
	n := st.Size()
	if n > tailBytes {
		n = tailBytes
	}
	buf := make([]byte, n)
	got, _ := io.ReadFull(f, buf)
	text := string(buf[:got])

	var hits []string
	kinds := map[string]bool{}
	for _, p := range oomPatterns {
		if m := p.re.FindString(text); m != "" {
			if len(m) > 60 {
				m = m[:60]
			}
			hits = append(hits, m)
			kinds[p.kind] = true
		}
	}
	if len(hits) == 0 {
		return nil
	}
	kind := "heap"
	if kinds["system"] {
		kind = "system"
	}
	return map[string]any{"kind": kind, "patterns": hits, "log": logPath}
}

// NextXmxTry OOM 之后下一次该用多少堆；系统给不出内存时加堆只会更糟。
func NextXmxTry(currentXmx int, hw hardware.Report, stepMB int) (int, string) {
	if stepMB <= 0 {
		stepMB = 2048
	}
	total := ramTotal(hw)
	if total <= 0 {
		total = 8192
	}
	ceiling := HardCeiling(total)
	if currentXmx >= ceiling {
		return currentXmx, "已经是本机安全上限，再调大会导致启动失败，建议改用精简版"
	}
	nxt := currentXmx + stepMB
	if nxt > ceiling {
		nxt = ceiling
	}
	return nxt, fmt.Sprintf("内存已从 %d MB 提升到 %d MB", currentXmx, nxt)
}
