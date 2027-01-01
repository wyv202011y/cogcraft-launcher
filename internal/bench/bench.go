// Package bench 性能微基准（Go 版 engine/bench.py）：用游戏自己的 JRE 跑固定时长
// 的 Java 微基准，分数 = 各指标相对基准机（i7-12700K）的加权几何平均。
//
// 资源内嵌自 1.x 的 engine/bench/（Bench.class / Bench$Vec3.class / baseline.json），
// 首次运行时释放到 <数据目录>/bench/ 再交给 java -cp 执行。
package bench

import (
	"bytes"
	"context"
	"crypto/sha1"
	"embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/hardware"
	"cogcraft.top/launcher/internal/platform"
	"cogcraft.top/launcher/internal/store"
)

//go:embed assets
var assets embed.FS

// 分档阈值（相对基准机的倍率）。
const ThresholdFull = 0.45

// 1% low 提醒阈值：最慢 1% 批次平均耗时达到基准机 2 倍（ratio ≤ 0.5）。
const Low1LowRatio = 0.5

// DefaultTimeout 一次微基准的墙钟上限。
const DefaultTimeout = 40 * time.Second

var jvmFlags = []string{"-Xms512m", "-Xmx512m", "-XX:+UseG1GC", "-XX:-UsePerfData"}

// 各项权重：MC 主线程单线程 tick，单核权重最高；拷贝带宽权重最低。
var weightList = []struct {
	key string
	w   float64
}{{"int", 0.40}, {"mem", 0.30}, {"gc", 0.20}, {"copy", 0.10}}

// Ratios 各指标相对基准机的倍率（>1 = 比基准机快）。
type Ratios struct {
	Int  float64 `json:"int"`
	Mem  float64 `json:"mem"`
	GC   float64 `json:"gc"`
	Copy float64 `json:"copy"`
}

// Result 一次测量的结果（字段与 1.x score() 的 dict 对齐）。
type Result struct {
	OK            bool           `json:"ok"`
	Error         string         `json:"error,omitempty"`
	Java          string         `json:"java,omitempty"`
	HwFP          string         `json:"hw_fp,omitempty"`
	Ratios        *Ratios        `json:"ratios,omitempty"`
	StallPenalty  float64        `json:"stall_penalty,omitempty"`
	Low1Ratio     *float64       `json:"low1_ratio"`
	Low1Low       bool           `json:"low1_low"`
	Score         float64        `json:"score,omitempty"`
	ThresholdFull float64        `json:"threshold_full,omitempty"`
	Verdict       string         `json:"verdict,omitempty"`
	Raw           map[string]any `json:"raw,omitempty"`
}

type baselineFile struct {
	Machine string             `json:"machine"`
	Metrics map[string]float64 `json:"metrics"`
}

func loadBaseline() baselineFile {
	var b baselineFile
	_ = json.Unmarshal(mustAsset("assets/baseline.json"), &b)
	if b.Metrics == nil {
		b.Metrics = map[string]float64{}
	}
	return b
}

func mustAsset(name string) []byte {
	b, err := fs.ReadFile(assets, name)
	if err != nil {
		return []byte("{}")
	}
	return b
}

// BaselineStallMs 基准机的 GC 停顿参考值（拿不到 0 = 不启用该判据）。
func BaselineStallMs() float64 {
	return loadBaseline().Metrics["stall_ms"]
}

// HwFingerprint 只取会显著影响性能的字段；加内存/换显卡/换机器 → 缓存作废重测。
func HwFingerprint(hw hardware.Report) string {
	gpus := make([]string, 0, len(hw.GPU))
	for _, g := range hw.GPU {
		gpus = append(gpus, g.Name)
	}
	sort.Strings(gpus)
	key := strings.Join([]string{
		hw.CPU.Name,
		intStr(hw.CPU.Cores),
		fmt.Sprint(hw.CPU.Threads),
		intStr(hw.RAM.TotalMB),
		strings.Join(gpus, ","),
		hw.OS,
		hw.Arch,
	}, "|")
	h := sha1.Sum([]byte(key))
	return hex.EncodeToString(h[:])[:16]
}

func intStr(p *int) string {
	if p == nil {
		return ""
	}
	return fmt.Sprint(*p)
}

// prepareClasses 把内嵌的 Bench.class / Bench$Vec3.class 释放到缓存目录（内容没变就不重写）。
func prepareClasses(cacheDir string) (string, error) {
	dir := filepath.Join(cacheDir, "bench")
	for _, name := range []string{"Bench.class", "Bench$Vec3.class"} {
		want, err := fs.ReadFile(assets, "assets/"+name)
		if err != nil {
			return "", errors.New("内嵌基准程序缺失: " + name)
		}
		p := filepath.Join(dir, name)
		if cur, err := os.ReadFile(p); err == nil && bytes.Equal(cur, want) {
			continue
		}
		if err := os.MkdirAll(dir, 0o755); err != nil {
			return "", err
		}
		if err := os.WriteFile(p, want, 0o644); err != nil {
			return "", err
		}
	}
	return dir, nil
}

// Run 跑一次微基准，返回原始指标 map（失败返回 error）。
func Run(ctx context.Context, java, cacheDir string, timeout time.Duration) (map[string]any, error) {
	if timeout <= 0 {
		timeout = DefaultTimeout
	}
	dir, err := prepareClasses(cacheDir)
	if err != nil {
		return nil, err
	}
	args := append(append([]string{}, jvmFlags...), "-cp", dir, "Bench")
	cctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	cmd := exec.CommandContext(cctx, java, args...)
	platform.HideWindow(cmd)
	cmd.Dir = dir
	cmd.WaitDelay = 500 * time.Millisecond
	out, err := cmd.CombinedOutput()
	if cctx.Err() == context.DeadlineExceeded {
		return nil, fmt.Errorf("性能测试超时（%d 秒），这台机器可能负载过高", int(timeout.Seconds()))
	}
	line := ""
	for _, ln := range strings.Split(string(out), "\n") {
		ln = strings.TrimSpace(ln)
		if strings.HasPrefix(ln, "{") && strings.HasSuffix(ln, "}") {
			line = ln
		}
	}
	if line == "" {
		tail := string(out)
		if len(tail) > 300 {
			tail = tail[len(tail)-300:]
		}
		_ = err
		return nil, fmt.Errorf("性能测试没有返回结果：%s", tail)
	}
	raw := map[string]any{}
	if err := json.Unmarshal([]byte(line), &raw); err != nil {
		return nil, err
	}
	return raw, nil
}

func num(raw map[string]any, key string) float64 {
	if f, ok := raw[key].(float64); ok {
		return f
	}
	return 0
}

func round3(v float64) float64 { return math.Round(v*1000) / 1000 }

// Score 把原始指标换成相对基准机的倍率 + 总分（几何加权平均）。
func Score(raw map[string]any) Result {
	b := loadBaseline().Metrics
	ratios := map[string]float64{
		"int":  num(raw, "int_mops") / b["int_mops"],
		"mem":  b["chase_ns"] / num(raw, "chase_ns"),
		"gc":   (b["gc_pct"] + 0.5) / (num(raw, "gc_pct") + 0.5),
		"copy": num(raw, "copy_gbs") / b["copy_gbs"],
	}
	stallPen := math.Min(1.0, b["stall_ms"]/math.Max(num(raw, "stall_ms"), 0.05))
	var low1Ratio *float64
	if b["low1_ms"] > 0 && num(raw, "low1_ms") > 0 {
		r := b["low1_ms"] / num(raw, "low1_ms")
		low1Ratio = &r
	}
	low1Low := low1Ratio != nil && *low1Ratio <= Low1LowRatio

	logsum := 0.0
	for _, w := range weightList {
		logsum += w.w * math.Log(math.Max(ratios[w.key], 1e-6))
	}
	total := math.Exp(logsum) * (0.85 + 0.15*stallPen)

	res := Result{
		OK:            true,
		Ratios:        &Ratios{Int: round3(ratios["int"]), Mem: round3(ratios["mem"]), GC: round3(ratios["gc"]), Copy: round3(ratios["copy"])},
		StallPenalty:  round3(stallPen),
		Low1Low:       low1Low,
		Score:         round3(total),
		ThresholdFull: ThresholdFull,
		Verdict:       "simple",
		Raw:           raw,
	}
	if low1Ratio != nil {
		r := round3(*low1Ratio)
		res.Low1Ratio = &r
	}
	if total >= ThresholdFull {
		res.Verdict = "full"
	}
	return res
}

// Measure 对外入口：找 Java → 跑基准 → 打分。永不 panic。
func Measure(ctx context.Context, javaHint string, hw hardware.Report, cacheDir string) Result {
	java, err := store.FindJava(strings.TrimSpace(javaHint))
	if err != nil {
		return Result{OK: false, Error: "找不到可用的 Java，无法跑性能测试"}
	}
	raw, err := Run(ctx, java, cacheDir, DefaultTimeout)
	if err != nil {
		return Result{OK: false, Error: err.Error(), Java: java}
	}
	res := Score(raw)
	res.Java = java
	res.HwFP = HwFingerprint(hw)
	return res
}

// Summary 给人类看的一句话结论（日志/上报用）。
func Summary(res Result) string {
	if !res.OK {
		return "性能测试未完成：" + res.Error
	}
	if res.Ratios == nil {
		return "性能测试未完成"
	}
	verdict := "流畅版"
	if res.Verdict == "full" {
		verdict = "高配版"
	}
	return fmt.Sprintf("综合性能 %.2f×（单核 %.2f× · 内存延迟 %.2f× · GC %.2f× · 带宽 %.2f×，最长停顿 %.2fms）→ 建议%s",
		res.Score, res.Ratios.Int, res.Ratios.Mem, res.Ratios.GC, res.Ratios.Copy, num(res.Raw, "stall_ms"), verdict)
}
