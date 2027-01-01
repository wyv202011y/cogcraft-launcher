// Package crash 是崩溃日志的识别、脱敏、签名与导出（对应 1.x engine/crash.py）。
package crash

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/hardware"
	"cogcraft.top/launcher/internal/redact"
)

const (
	SignPrefix = "COGCRAFT-CRASH-V1"
	// PrivacyNotice 外发提示：必须写在报告开头。
	PrivacyNotice = "⚠️ 本文件含账号/系统信息，凭据已自动隐藏；请只发给 CogCraft 管理人员，" +
		"或通过官网工单 https://www.cogcraft.top 提交，不要发到群聊/论坛。"
)

var signKey = []byte("cogcraft-crash-v1:8f3c1a7e5b2d49f0a6c8e1d3b5f7a9c2")

// SignPayload HMAC-SHA256(payload) 取前 32 位 hex。
func SignPayload(text string) string {
	m := hmac.New(sha256.New, signKey)
	_, _ = m.Write([]byte(text))
	return hex.EncodeToString(m.Sum(nil))[:32]
}

// SignHeader 导出文件首行：COGCRAFT-CRASH-V1 <hmac>。
func SignHeader(text string) string { return SignPrefix + " " + SignPayload(text) }

// ── 崩溃类型判定（顺序有意义，先判最具体的）──

type kindRule struct {
	kind string
	pats []*regexp.Regexp
}

func mustRe(p string) *regexp.Regexp { return regexp.MustCompile("(?i)" + p) }

var kindRules = []kindRule{
	{"oom_heap", []*regexp.Regexp{mustRe(`java\.lang\.OutOfMemoryError:\s*Java heap space`)}},
	{"oom_meta", []*regexp.Regexp{
		mustRe(`java\.lang\.OutOfMemoryError:\s*Metaspace`),
		mustRe(`java\.lang\.OutOfMemoryError:\s*Compressed class space`),
	}},
	{"oom_native", []*regexp.Regexp{
		mustRe(`java\.lang\.OutOfMemoryError:\s*Unable to create new native thread`),
		mustRe(`Could not reserve enough space`),
		mustRe(`Native memory allocation.*failed`),
	}},
	{"graphics", []*regexp.Regexp{
		mustRe(`OpenGL`), mustRe(`GLFW`), mustRe(`Pixel format not accelerated`),
		mustRe(`No more available texture units`), mustRe(`Iris.*shader`), mustRe(`org\.lwjgl`),
	}},
	{"mixin", []*regexp.Regexp{
		mustRe(`MixinApplyError`), mustRe(`MixinTransformerError`),
		mustRe(`org\.spongepowered\.asm\.mixin`),
	}},
	{"modconflict", []*regexp.Regexp{
		mustRe(`Missing or unsupported mandatory dependencies`),
		mustRe(`ModResolutionException`), mustRe(`Duplicate mods`),
		mustRe(`Incompatible mod set`),
	}},
	{"modload", []*regexp.Regexp{
		mustRe(`ModLoadingException`), mustRe(`LoadingFailedException`),
		mustRe(`Failed to create mod instance`), mustRe(`Error during mod loading`),
		mustRe(`Mod loading failed`), mustRe(`Not a valid mod file`),
		mustRe(`Invalid mod file`), mustRe(`Mod file .* is corrupt`),
		mustRe(`Failed to load mod`),
	}},
	{"mem", []*regexp.Regexp{
		mustRe(`Failed to allocate memory`), mustRe(`Out of native memory`),
		mustRe(`OS::commit_memory`), mustRe(`Insufficient system resources`),
		mustRe(`paging file is too small`), mustRe(`Not enough memory`),
	}},
	{"worldcorrupt", []*regexp.Regexp{
		mustRe(`Chunk file at .* is in the wrong location`),
		mustRe(`Region file.*corrupt`), mustRe(`java\.util\.zip\.ZipException`),
	}},
	{"jvm", []*regexp.Regexp{
		mustRe(`UnsupportedClassVersionError`), mustRe(`Error: Could not find or load main class`),
		mustRe(`unrecognized VM option`), mustRe(`EXCEPTION_ACCESS_VIOLATION`),
	}},
}

var (
	genericErrRe = regexp.MustCompile(`(?m)^(\w[\w.]*(?:Exception|Error))`)
	stackAtRe    = regexp.MustCompile(`(?m)^\s+at\s+([a-z][\w$]*\.[\w.$]+)\(`)
)

var skipPkg = []string{
	"java.", "jdk.", "sun.", "javax.", "net.minecraft.", "com.mojang.",
	"org.lwjgl.", "it.unimi.", "com.google.", "org.slf4j.", "io.netty.",
	"net.neoforged.", "net.minecraftforge.", "cpw.mods.", "org.spongepowered.",
	"dev.architectury.", "org.objectweb.",
}

// Classify 返回 (类型, 人话原因)。
func Classify(text string) (string, string) {
	for _, r := range kindRules {
		for _, p := range r.pats {
			if m := p.FindString(text); m != "" {
				return r.kind, clip(m, 120)
			}
		}
	}
	if m := genericErrRe.FindStringSubmatch(text); len(m) >= 2 {
		return "other", clip(m[1], 120)
	}
	return "unknown", "未能归类（可能是硬崩溃或直接被系统杀掉）"
}

// SuspectMods 从堆栈里提取非原版的包前缀，作为疑似冲突模组。
func SuspectMods(text string, limit int) []string {
	if limit <= 0 {
		limit = 6
	}
	seen := map[string]bool{}
	var out []string
	for _, m := range stackAtRe.FindAllStringSubmatch(text, -1) {
		fq := m[1]
		skip := false
		for _, sp := range skipPkg {
			if strings.HasPrefix(fq, sp) {
				skip = true
				break
			}
		}
		if skip {
			continue
		}
		parts := strings.Split(fq, ".")
		if len(parts) < 2 {
			continue
		}
		pkg := parts[0] + "." + parts[1]
		if !seen[pkg] {
			seen[pkg] = true
			out = append(out, pkg)
			if len(out) >= limit {
				break
			}
		}
	}
	return out
}

// ExportOptions 是 CollectExport 的输入。
type ExportOptions struct {
	GameDir     string
	Hardware    hardware.Report
	Variant     string
	ModsCount   int
	XmxMB       int
	GC          string
	LauncherVer string
	Code        *int
	StderrPath  string
	LauncherLog string
	// Since 本次启动的时间戳（Unix 秒）。>0 时只认这之后写出的崩溃报告 / latest.log；
	// 0（例如重启启动器后在设置里点导出）只认 crash-reports 里现成的报告。
	Since int64
}

// Export 是组装好的「一键另存」日志。
type Export struct {
	Name   string `json:"name"`
	Text   string `json:"text"`
	Sig    string `json:"sig"`
	Kind   string `json:"kind"`
	Reason string `json:"reason"`
	Path   string `json:"path"`
	At     string `json:"at"`
}

// CollectExport 组装完整崩溃日志（头部摘要 + 崩溃报告 + 进程输出 + 启动器日志）。
// 没有任何证据时返回 nil。
func CollectExport(o ExportOptions) *Export {
	gd := o.GameDir
	var crashPath, crashText string

	if cr, err := os.ReadDir(filepath.Join(gd, "crash-reports")); err == nil {
		type cand struct {
			mt int64
			p  string
		}
		var cands []cand
		for _, ent := range cr {
			if ent.IsDir() || !strings.HasSuffix(ent.Name(), ".txt") {
				continue
			}
			p := filepath.Join(gd, "crash-reports", ent.Name())
			info, ierr := ent.Info()
			if ierr != nil {
				continue
			}
			mt := info.ModTime().Unix()
			if o.Since > 0 && mt < o.Since-5 {
				continue
			}
			cands = append(cands, cand{mt: mt, p: p})
		}
		sort.Slice(cands, func(i, j int) bool { return cands[i].mt > cands[j].mt })
		if len(cands) > 0 {
			crashPath = cands[0].p
			crashText = readHeadTail(crashPath, 400_000)
		}
	}

	if crashText == "" && o.Since > 0 {
		lg := filepath.Join(gd, "logs", "latest.log")
		if info, err := os.Stat(lg); err == nil {
			if info.ModTime().Unix() >= o.Since-5 {
				crashPath = lg
				crashText = readHeadTail(lg, 400_000)
			}
		}
	}

	stderrText := ""
	if o.StderrPath != "" {
		if info, err := os.Stat(o.StderrPath); err == nil && !info.IsDir() {
			stderrText = tailBytes(o.StderrPath, 20_000)
		}
	}

	if crashText == "" && (o.Since == 0 || strings.TrimSpace(stderrText) == "") {
		return nil
	}

	mainText := crashText
	if mainText == "" {
		mainText = stderrText
	}
	kind, reason := Classify(mainText)
	sus := SuspectMods(mainText, 6)

	hw := o.Hardware
	javaVer := pstr(hw.Java.Version)
	javaBits := pstrInt(hw.Java.Bits)
	cpuName := hw.CPU.Name
	if cpuName == "" {
		cpuName = "?"
	}
	cpuThreads := hw.CPU.Threads
	ramGB := 0
	if hw.RAM.TotalMB != nil {
		ramGB = *hw.RAM.TotalMB / 1024
	}
	var gpuNames []string
	for i, g := range hw.GPU {
		if i >= 2 {
			break
		}
		n := g.Name
		if n == "" {
			n = "?"
		}
		gpuNames = append(gpuNames, n)
	}
	gpu := strings.Join(gpuNames, ", ")

	variant := o.Variant
	if variant == "" {
		variant = "?"
	}
	xmx := "?"
	if o.XmxMB > 0 {
		xmx = strconv.Itoa(o.XmxMB)
	}
	gc := o.GC
	if gc == "" {
		gc = "?"
	}
	ts := time.Now().Format("2006-01-02 15:04:05")
	osLine := runtime.GOOS + " " + runtime.GOARCH
	if hw.OSRelease != "" {
		osLine = runtime.GOOS + " " + hw.OSRelease + " " + runtime.GOARCH
	}

	lines := []string{
		"════════ CogCraft 崩溃日志 ════════",
		PrivacyNotice,
		fmt.Sprintf("时间：%s", ts),
		fmt.Sprintf("启动器：%s · %s", o.LauncherVer, osLine),
		fmt.Sprintf("客户端：%s（%d 模组）", variant, o.ModsCount),
	}
	if o.Code != nil {
		lines = append(lines, fmt.Sprintf("退出码：%d", *o.Code))
	}
	lines = append(lines,
		fmt.Sprintf("内存：-Xmx%sM · %s", xmx, gc),
		fmt.Sprintf("Java：%s（%s 位）", javaVer, javaBits),
		fmt.Sprintf("CPU：%s（%d 线程）", cpuName, cpuThreads),
		fmt.Sprintf("系统内存：%d GB", ramGB),
		fmt.Sprintf("显卡：%s", gpu),
		fmt.Sprintf("崩溃类型：%s", kind),
		fmt.Sprintf("原因：%s", reason),
	)
	if len(sus) > 0 {
		lines = append(lines, "疑似相关模组："+strings.Join(sus, "、"))
	}
	lines = append(lines, "")
	if crashText != "" {
		lines = append(lines, fmt.Sprintf("──────── 崩溃报告（%s）────────", filepath.Base(crashPath)))
		lines = append(lines, crashText)
	}
	if strings.TrimSpace(stderrText) != "" {
		lines = append(lines, "", "──────── 游戏进程输出（game-stderr.log 末尾）────────", stderrText)
	}
	if o.LauncherLog != "" {
		if info, err := os.Stat(o.LauncherLog); err == nil && !info.IsDir() {
			lt := tailBytes(o.LauncherLog, 12_000)
			if strings.TrimSpace(lt) != "" {
				lines = append(lines, "", "──────── 启动器日志（launcher.log 末尾）────────", lt)
			}
		}
	}

	body := redact.Text(strings.Join(lines, "\n") + "\n")
	text := SignHeader(body) + "\n" + body
	return &Export{
		Name:   "cogcraft-crash-" + time.Now().Format("20060102-150405") + ".txt",
		Text:   text,
		Sig:    SignPayload(body),
		Kind:   kind,
		Reason: reason,
		Path:   crashPath,
		At:     ts,
	}
}

func readHeadTail(path string, capBytes int64) string {
	f, err := os.Open(path)
	if err != nil {
		return ""
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return ""
	}
	size := info.Size()
	if size <= capBytes {
		return readAllLimited(f, capBytes)
	}
	head := make([]byte, 100_000)
	n, _ := io.ReadFull(f, head)
	head = head[:n]
	if _, err := f.Seek(size-(capBytes-100_000), io.SeekStart); err != nil {
		return string(head)
	}
	var tail bytes.Buffer
	_, _ = io.Copy(&tail, io.LimitReader(f, capBytes-100_000))
	return string(head) + "\n\n[... 中间省略 ...]\n\n" + tail.String()
}

func readAllLimited(f *os.File, limit int64) string {
	var buf bytes.Buffer
	_, _ = io.Copy(&buf, io.LimitReader(f, limit))
	return buf.String()
}

func tailBytes(path string, capBytes int64) string {
	f, err := os.Open(path)
	if err != nil {
		return ""
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return ""
	}
	off := info.Size() - capBytes
	if off < 0 {
		off = 0
	}
	if _, err := f.Seek(off, io.SeekStart); err != nil {
		return ""
	}
	var buf bytes.Buffer
	_, _ = io.Copy(&buf, io.LimitReader(f, capBytes))
	return buf.String()
}

func clip(s string, n int) string {
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[:n])
}

func pstr(p *string) string {
	if p == nil || *p == "" {
		return "?"
	}
	return *p
}

func pstrInt(p *int) string {
	if p == nil {
		return "?"
	}
	return strconv.Itoa(*p)
}
