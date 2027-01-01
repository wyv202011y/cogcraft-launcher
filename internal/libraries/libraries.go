// Package libraries 是依赖库下载器（Go 版 engine/libraries.py）。
//
// NeoForge 安装器只管自己的库，vanilla 的 97 个库要启动器补。
// 候选源顺序：BMCLAPI2 → BMCLAPI → 原始地址（libraries.minecraft.net 再加阿里云兜底）。
package libraries

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/dl"
	"cogcraft.top/launcher/internal/launch"
	"cogcraft.top/launcher/internal/netx"
)

const (
	BMCLAPI2 = "https://bmclapi2.bangbang93.com"
	BMCLAPI  = "https://bmclapi.bangbang93.com"
	ALIYUN   = "https://maven.aliyun.com/repository/public"

	DefaultTimeout = 60 * time.Second
)

// RewriteURL 候选 URL 列表：镜像 → 另一镜像 → 原始地址（→ 阿里云）。去重保序。
func RewriteURL(u string) []string {
	var out []string
	switch {
	case strings.Contains(u, "libraries.minecraft.net/"):
		path := u[strings.Index(u, "libraries.minecraft.net/")+len("libraries.minecraft.net/"):]
		out = append(out, BMCLAPI2+"/libraries/"+path, BMCLAPI+"/libraries/"+path, u, ALIYUN+"/"+path)
	case strings.Contains(u, "maven.neoforged.net/releases/"):
		path := u[strings.Index(u, "maven.neoforged.net/releases/")+len("maven.neoforged.net/releases/"):]
		out = append(out, BMCLAPI2+"/maven/"+path, BMCLAPI+"/maven/"+path, u)
	default:
		out = append(out, u)
	}
	dedup := make([]string, 0, len(out))
	seen := map[string]bool{}
	for _, x := range out {
		if !seen[x] {
			seen[x] = true
			dedup = append(dedup, x)
		}
	}
	return dedup
}

// Probe 是一个源的试探结果。
type Probe struct {
	Host string `json:"host"`
	OK   bool   `json:"ok"`
	MS   int64  `json:"ms"`
	Err  string `json:"err,omitempty"`
}

func hostOf(u string) string {
	if i := strings.Index(u, "//"); i >= 0 {
		rest := u[i+2:]
		if j := strings.Index(rest, "/"); j >= 0 {
			return rest[:j]
		}
		return rest
	}
	if len(u) > 40 {
		return u[:40]
	}
	return u
}

// ProbeSources 逐个源试探通不通（只取一点数据就断）。排障用：分清镜像挂了/网络出不去/文件不存在。
func ProbeSources(ctx context.Context, sampleURL string, timeout time.Duration) []Probe {
	if timeout <= 0 {
		timeout = 8 * time.Second
	}
	var out []Probe
	for _, u := range RewriteURL(sampleURL) {
		t0 := time.Now()
		st, err := netx.OpenStream(ctx, "GET", u, nil, false, timeout)
		ms := time.Since(t0).Milliseconds()
		if err == nil {
			buf := make([]byte, 1)
			n, rerr := st.Read(buf)
			st.Close()
			if n > 0 || rerr == nil {
				out = append(out, Probe{Host: hostOf(u), OK: true, MS: ms})
				continue
			}
			err = rerr
		}
		msg := shortErr(err)
		out = append(out, Probe{Host: hostOf(u), OK: false, MS: ms, Err: msg})
	}
	return out
}

func shortErr(err error) string {
	if err == nil {
		return ""
	}
	if netx.IsCertErr(err) {
		return "证书校验失败（本机有软件在解密 HTTPS）"
	}
	var se *netx.StatusError
	if e, ok := err.(*netx.StatusError); ok {
		se = e
	}
	if se != nil {
		return fmt.Sprintf("HTTP %d", se.Code)
	}
	s := err.Error()
	if len(s) > 90 {
		s = s[:90]
	}
	return s
}

// FailInfo 是失败项现场。
type FailInfo struct {
	Path  string   `json:"path"`
	Tried []string `json:"tried"`
}

// Result 是 EnsureLibraries 的汇总（对应 1.x 返回的 dict）。
type Result struct {
	Needed         int        `json:"needed"`
	Downloaded     int        `json:"downloaded"`
	Bytes          int64      `json:"bytes"`
	Errors         int        `json:"errors"`
	Insecure       int        `json:"insecure"`
	Sources        []Probe    `json:"sources"`
	TLSIntercepted bool       `json:"tls_intercepted"`
	ErrorSamples   []FailInfo `json:"error_samples"`
	Failed         []FailInfo `json:"failed"`
	FailedFile     string     `json:"failed_file,omitempty"`
	MissingAfter   int        `json:"missing_after"`
}

// EnsureLibraries 把 merged.Libraries 里缺失的构件下载到 game_dir/libraries/。
func EnsureLibraries(ctx context.Context, merged *launch.Merged, gameDir, osName string, workers int,
	stats *dl.Stats, logf func(tag, format string, args ...any)) Result {
	if osName == "" {
		osName = launch.OSName()
	}
	if stats == nil {
		stats = &dl.Stats{}
	}
	libRoot := filepath.Join(gameDir, "libraries")
	libRootSlash := filepath.ToSlash(libRoot)
	var tasks []dl.Task
	probeSample := ""
	for i := range merged.Libraries {
		lib := &merged.Libraries[i]
		if !launch.RuleAllows(lib.Rules, osName, nil) {
			continue
		}
		rel := launch.LibraryPath(lib)
		// 用 ToSlash 拼相对路径再转，确保与 1.x 落盘位置一致（rel 永远是正斜杠 maven 路径）
		dst := filepath.Join(filepath.FromSlash(libRootSlash), filepath.FromSlash(rel))
		if fi, err := os.Stat(dst); err == nil && fi.Size() > 0 {
			continue
		}
		var art *launch.Artifact
		if lib.Downloads.Artifact != nil {
			art = lib.Downloads.Artifact
		}
		if art == nil || art.URL == "" {
			continue
		}
		if probeSample == "" {
			probeSample = art.URL
		}
		sha := strings.ToLower(art.SHA1)
		tasks = append(tasks, dl.Task{
			Key: rel, URL: art.URL, Dest: dst,
			Size: art.Size, SHA1: sha,
			URLs:    RewriteURL(art.URL),
			Timeout: DefaultTimeout,
		})
	}
	if len(tasks) == 0 {
		stats.Reset(0, 0)
		return Result{}
	}
	var sources []Probe
	if probeSample != "" {
		sources = ProbeSources(ctx, probeSample, 8*time.Second)
	}
	res := dl.RunTasks(ctx, tasks, dl.Options{
		Workers: workers, Stats: stats, ExtraRounds: 1, RoundPause: 800 * time.Millisecond, Logf: logf,
	})
	tlsIntercepted := res.Insecure > 0
	var fails []FailInfo
	if len(res.Failures) > 0 {
		listPath := filepath.Join(libRoot, "libraries_failed.txt")
		var sb strings.Builder
		sb.WriteString("生成时间 " + time.Now().Format("2006-01-02 15:04:05") + "\n")
		for _, f := range res.Failures {
			sb.WriteString(f.Key + "\n    原始地址 " + f.URL + "\n")
			for _, line := range f.Tries {
				sb.WriteString("    试过 " + line + "\n")
				if strings.Contains(line, "证书") {
					tlsIntercepted = true
				}
			}
			fails = append(fails, FailInfo{Path: f.Key, Tried: f.Tries})
		}
		_ = os.MkdirAll(libRoot, 0o755)
		_ = os.WriteFile(listPath, []byte(sb.String()), 0o644)
	}
	missing := 0
	for i := range merged.Libraries {
		lib := &merged.Libraries[i]
		if !launch.RuleAllows(lib.Rules, osName, nil) {
			continue
		}
		dst := filepath.Join(filepath.FromSlash(libRootSlash), filepath.FromSlash(launch.LibraryPath(lib)))
		if _, err := os.Stat(dst); err != nil {
			missing++
		}
	}
	out := Result{
		Needed: len(tasks), Downloaded: res.Downloaded, Bytes: res.Bytes,
		Errors: res.ErrorCount, Insecure: res.Insecure, Sources: sources,
		TLSIntercepted: tlsIntercepted, MissingAfter: missing,
	}
	if len(fails) > 0 {
		out.FailedFile = filepath.Join(libRoot, "libraries_failed.txt")
	}
	samples := fails
	if len(samples) > 5 {
		samples = samples[:5]
	}
	out.ErrorSamples = samples
	if len(fails) > 20 {
		fails = fails[:20]
	}
	out.Failed = fails
	return out
}
