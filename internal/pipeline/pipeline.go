// Package pipeline 是安装流水线（Go 版 engine/pipeline.py 的大框）：
// 磁盘检查 → 模组加载器 → 运行库 → 资源 → 同步模组与配置。
// 每一步都可中断、可重入，重复执行不会重复下载；进度通过 Emit(step, pct, msg) 上报。
package pipeline

import (
	"context"
	"errors"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/assets"
	"cogcraft.top/launcher/internal/dl"
	"cogcraft.top/launcher/internal/launch"
	"cogcraft.top/launcher/internal/libraries"
	"cogcraft.top/launcher/internal/logging"
	"cogcraft.top/launcher/internal/manifest"
	"cogcraft.top/launcher/internal/netx"
)

// 步骤名（与 1.x Step 常量一致，UI 按这个匹配）。
const (
	StepDisk      = "disk"
	StepLoader    = "loader"
	StepLibraries = "libraries"
	StepAssets    = "assets"
	StepFiles     = "files"
	StepDone      = "done"
)

// StepOrder 是 EnsureAll 的执行顺序。
var StepOrder = []string{StepDisk, StepLoader, StepLibraries, StepAssets, StepFiles}

// StepLabels 每一步在界面上的名字。
var StepLabels = map[string]string{
	StepDisk:      "检查磁盘空间",
	StepLoader:    "安装模组加载器",
	StepLibraries: "补齐运行库",
	StepAssets:    "下载游戏资源",
	StepFiles:     "同步模组与配置",
	StepDone:      "准备完成",
}

// BaseInstallBytes 一次完整安装（不含 mods）大约占这么多。
const BaseInstallBytes = 1200 * 1024 * 1024

// GHMirrors GitHub 直链的加速代理（与 1.x 顺序一致）。
var GHMirrors = []string{"https://hk.gh-proxy.com/", "https://cdn.gh-proxy.com/", "https://ghfast.top/"}

// ErrCancelled 玩家点了取消。
var ErrCancelled = errors.New("已取消")

// Error 是流水线层面的错误（消息直接给玩家看）。
type Error struct{ Msg string }

func (e *Error) Error() string { return e.Msg }

// Options 建 Pipeline 用的参数。
type Options struct {
	GameDir   string
	Manifest  *manifest.Manifest
	VariantID string
	Tier      string
	JavaExe   string
	// Cache 是指纹缓存（nil = 不用缓存，全部真算 sha1）
	Cache map[string]manifest.CacheEntry
	// Emit 进度回调；nil = 不报进度
	Emit func(step string, pct float64, msg string)
	// Logf 日志回调（tag, format, args...）
	Logf func(tag, format string, args ...any)
	// InstallLoader 是「装载/安装 NeoForge」步骤的注入点（jvm/installer 模块移植后接上）。
	// nil 且加载器没装时该步骤报「尚未移植」。
	InstallLoader func(ctx context.Context, p *Pipeline) error
	// Workers 下载工作协程数（0 = 32）
	Workers int
}

// Pipeline 是一次安装任务。
type Pipeline struct {
	GameDir       string
	Manifest      *manifest.Manifest
	Variant       *manifest.Variant
	JavaExe       string
	InstallLoader func(ctx context.Context, p *Pipeline) error
	Cache         map[string]manifest.CacheEntry
	Workers       int
	emitFn        func(string, float64, string)
	logFn         func(string, string, ...any)
}

// New 建流水线；variant 按清单 + 档位解析。
func New(o Options) (*Pipeline, error) {
	if o.Manifest == nil {
		return nil, &Error{"缺少客户端清单"}
	}
	v := manifest.PickVariant(o.Manifest, o.VariantID, o.Tier)
	if v == nil {
		return nil, &Error{"清单里没有可用的客户端版本"}
	}
	p := &Pipeline{
		GameDir:       o.GameDir,
		Manifest:      o.Manifest,
		Variant:       v,
		JavaExe:       o.JavaExe,
		InstallLoader: o.InstallLoader,
		Cache:         o.Cache,
		Workers:       o.Workers,
		emitFn:        o.Emit,
		logFn:         o.Logf,
	}
	if p.Workers <= 0 {
		p.Workers = 32
	}
	if p.InstallLoader == nil {
		// 默认用本包内的 NeoForge 安装器实现（loader.go），调用方不必注入
		p.InstallLoader = func(ctx context.Context, pl *Pipeline) error { return pl.installLoader(ctx) }
	}
	if p.logFn == nil {
		p.logFn = logging.Infof
	}
	return p, nil
}

func (p *Pipeline) emit(step string, pct float64, msg string) {
	if pct < 0 {
		pct = 0
	}
	if pct > 1 {
		pct = 1
	}
	if p.emitFn != nil {
		p.emitFn(step, pct, msg)
	}
}

func (p *Pipeline) logf(tag, format string, args ...any) { p.logFn(tag, format, args...) }

// LoaderID 加载器 id（neoforge-21.1.268）。
func (p *Pipeline) LoaderID() string {
	t := p.Manifest.Modloader.Type
	if t == "" {
		t = "neoforge"
	}
	return t + "-" + p.Manifest.Modloader.Version
}

// EnsureAll 跑完五步，返回每步耗时（秒）。ctx 取消 → ErrCancelled。
func (p *Pipeline) EnsureAll(ctx context.Context) (map[string]float64, error) {
	if err := os.MkdirAll(p.GameDir, 0o755); err != nil {
		return nil, &Error{"无法创建资源目录：" + err.Error()}
	}
	t0 := time.Now()
	report := map[string]float64{}
	steps := map[string]func(context.Context) error{
		StepDisk:      p.stepDisk,
		StepLoader:    p.stepLoader,
		StepLibraries: p.stepLibraries,
		StepAssets:    p.stepAssets,
		StepFiles:     p.stepFiles,
	}
	for _, name := range StepOrder {
		if ctx.Err() != nil {
			return report, ErrCancelled
		}
		t := time.Now()
		if err := steps[name](ctx); err != nil {
			if ctx.Err() != nil {
				return report, ErrCancelled
			}
			return report, err
		}
		report[name] = round1(time.Since(t).Seconds())
	}
	report["total"] = round1(time.Since(t0).Seconds())
	p.emit(StepDone, 1.0, "可以进入游戏了")
	return report, nil
}

// ── 1. 磁盘 ──

func (p *Pipeline) stepDisk(ctx context.Context) error {
	p.emit(StepDisk, 0.0, "检查磁盘空间…")
	need := int64(BaseInstallBytes)
	for _, f := range p.Variant.Files {
		need += f.Size
	}
	free, err := diskFreeBytes(p.GameDir)
	if err != nil {
		return nil // 拿不到就跳过，交给后面的步骤暴露真正的问题
	}
	if free < need {
		return &Error{fmt.Sprintf("磁盘空间不足：需要约 %d MB，当前只剩 %d MB", need>>20, free>>20)}
	}
	p.emit(StepDisk, 1.0, fmt.Sprintf("空间充足（剩 %.1f GB）", float64(free)/(1<<30)))
	return nil
}

// ── 2. 模组加载器 ──

// LoaderInstalled 加载器版本 json 在不在。
func (p *Pipeline) LoaderInstalled() bool {
	vid := p.LoaderID()
	_, err := os.Stat(filepath.Join(p.GameDir, "versions", vid, vid+".json"))
	return err == nil
}

func (p *Pipeline) stepLoader(ctx context.Context) error {
	if p.LoaderInstalled() {
		p.emit(StepLoader, 1.0, "已安装，跳过")
		return nil
	}
	if p.InstallLoader == nil {
		return &Error{"加载器安装步骤尚未移植（安装器/jvm 模块接入后启用）"}
	}
	return p.InstallLoader(ctx, p)
}

// ── 3. 运行库 ──

func (p *Pipeline) stepLibraries(ctx context.Context) error {
	p.emit(StepLibraries, 0.05, "核对运行库…")
	merged, err := launch.MergeVersions(p.GameDir, p.LoaderID())
	if err != nil {
		return &Error{err.Error()}
	}
	p.emit(StepLibraries, 0.3, "下载缺失的运行库…")
	stats := &dl.Stats{}
	stop := make(chan struct{})
	go func() {
		meter := dl.NewRateWindow(3 * time.Second)
		t := time.NewTicker(time.Second)
		defer t.Stop()
		for {
			select {
			case <-stop:
				return
			case <-t.C:
				s := stats.Snapshot()
				pct := 0.0
				if s.Total > 0 {
					pct = float64(s.Done) / float64(s.Total)
				}
				// 用实测收到的字节（Rx）算速度：Bytes 只在文件完成时才跳，大文件期间会显示成 0 / 忽高忽低
				seen := s.Bytes
				if s.Rx > seen {
					seen = s.Rx
				}
				spd := meter.Rate(float64(seen))
				p.emit(StepLibraries, 0.3+pct*0.55,
					fmt.Sprintf("%d/%d 个运行库 · %.0f MB · %s", s.Done, s.Total, float64(seen)/1048576.0, fmtRate(spd)))
			}
		}
	}()
	res := libraries.EnsureLibraries(ctx, merged, p.GameDir, launch.OSName(), p.Workers, stats, p.logFn)
	close(stop)
	if ctx.Err() != nil {
		return ErrCancelled
	}
	if res.Insecure > 0 || res.TLSIntercepted {
		p.logf("libs", "本机 HTTPS 被拦截（%d 个库按 sha1 校验下载）", res.Insecure)
	}
	if res.Errors > 0 {
		var lines []string
		for _, f := range res.ErrorSamples {
			line := f.Path
			if len(f.Tried) > 0 {
				line += "（" + f.Tried[len(f.Tried)-1] + "）"
			}
			lines = append(lines, line)
		}
		msg := fmt.Sprintf("%d 个运行库下载失败，点重试可续传（已下载的会跳过）\n%s", res.Errors, strings.Join(lines, "\n"))
		if res.FailedFile != "" {
			msg += "\n排障文件：" + res.FailedFile
		}
		return &Error{msg}
	}
	p.emit(StepLibraries, 1.0, "运行库就绪")
	return nil
}

// ── 4. 资源 ──

func (p *Pipeline) stepAssets(ctx context.Context) error {
	p.emit(StepAssets, 0.02, "获取资源索引…")
	stat := &dl.Stats{}
	_, idx, err := assets.EnsureAssetIndex(ctx, p.Manifest.Minecraft.Version, p.GameDir, stat)
	if err != nil {
		return &Error{"获取资源索引失败：" + err.Error()}
	}
	if len(idx.Objects) == 0 {
		return &Error{"资源索引为空，服务器可能返回了错误内容"}
	}
	p.emit(StepAssets, 0.05, fmt.Sprintf("共 %d 个资源文件", len(idx.Objects)))
	stats := &dl.Stats{}
	stop := make(chan struct{})
	go func() {
		meter := dl.NewRateWindow(3 * time.Second)
		t := time.NewTicker(time.Second)
		defer t.Stop()
		for {
			select {
			case <-stop:
				return
			case <-t.C:
				s := stats.Snapshot()
				pct := 0.0
				if s.Total > 0 {
					pct = float64(s.Done) / float64(s.Total)
				}
				// 速度按实际收到的字节算（Bytes 是完成数，大对象没下完前一直是 0，速度会假性跳水）
				seen := s.Bytes
				if s.Rx > seen {
					seen = s.Rx
				}
				spd := meter.Rate(float64(seen))
				p.emit(StepAssets, 0.05+pct*0.95,
					fmt.Sprintf("%d/%d 个 · %.0f MB · %s", s.Done, s.Total, float64(seen)/1048576.0, fmtRate(spd)))
			}
		}
	}()
	r := assets.DownloadObjects(ctx, idx.Objects, p.GameDir, 64, stats, func() bool { return ctx.Err() != nil }, p.logFn)
	close(stop)
	if ctx.Err() != nil {
		return ErrCancelled
	}
	if r.Rounds > 1 {
		p.logf("assets", "第一轮后有失败，自动重试共 %d 轮，最后还差 %d 个", r.Rounds, r.ErrorCount)
	}
	if r.Insecure+stat.Snapshot().Insecure > 0 {
		p.logf("assets", "有 %d 个资源因本机 HTTPS 被拦截，按 sha1 校验下载", r.Insecure+stat.Snapshot().Insecure)
	}
	if r.ErrorCount > 0 {
		return &Error{fmt.Sprintf("%d 个资源下载失败，点重试可续传（已下载的会跳过）\n%s",
			r.ErrorCount, strings.Join(r.Errors, "\n"))}
	}
	p.emit(StepAssets, 1.0, "资源就绪")
	return nil
}

// ── 5. mods / config ──

func (p *Pipeline) stepFiles(ctx context.Context) error {
	p.emit(StepFiles, 0.01, "核对客户端文件…")

	trashRoot := filepath.Join(p.GameDir, ".cogcraft", "removed")
	pruneTrash(trashRoot, 5)
	trash := filepath.Join(trashRoot, time.Now().Format("20060102_150405"))
	_ = os.MkdirAll(trash, 0o755)

	plan := manifest.PlanSync(p.Variant, p.GameDir, true, p.Cache)
	total := len(plan.Download)
	nbytes := plan.BytesNeeded

	for _, rel := range plan.Delete {
		src := filepath.Join(p.GameDir, filepath.FromSlash(rel))
		dst := filepath.Join(trash, filepath.FromSlash(rel))
		_ = os.MkdirAll(filepath.Dir(dst), 0o755)
		_ = os.Rename(src, dst)
	}
	if len(plan.Stale) > 0 {
		p.logf("files", "清理同族旧版本 %d 个：%s", len(plan.Stale), joinBase(plan.Stale, 6))
	}
	if len(plan.Extra) > 0 {
		p.logf("files", "移出清单外模组 %d 个：%s", len(plan.Extra), joinBase(plan.Extra, 6))
	}
	if total == 0 {
		p.emit(StepFiles, 1.0, fmt.Sprintf("全部就绪（%d 个文件已校验）", len(plan.Ready)))
		return nil
	}

	// 取样测速（按 host），只测 >1 个源的情况
	speeds := map[string]float64{}
	type sample struct {
		size int64
		url  string
	}
	samples := map[string]sample{}
	addSample := func(u string, size int64, onlyIfNew bool) {
		h := hostOf(u)
		if h == "" {
			return
		}
		if cur, ok := samples[h]; !ok || (!onlyIfNew && size > cur.size) {
			samples[h] = sample{size, u}
		}
	}
	for _, f := range plan.Download {
		addSample(f.URL, f.Size, false)
	}
	for _, f := range plan.Download {
		if mi := usableMirror(f); mi != "" {
			addSample(mi, f.Size, true)
		}
		for _, gu := range ghMirrors(f.URL) {
			addSample(gu, f.Size, true)
		}
		for _, mu := range netx.SiteMirrors(f.URL) {
			addSample(mu, f.Size, true)
		}
	}
	headMsg := fmt.Sprintf("需下载 %d 个文件 · %.0f MB", total, float64(nbytes)/1048576.0)
	if len(samples) > 1 {
		p.emit(StepFiles, 0.02, "正在测速，挑最快的源…")
		type kv struct {
			h  string
			sp float64
		}
		// 各 host 并发测（1.x 也是线程池并发）：6 个源串行 × 5s 会白等 21 秒。
		type pres struct {
			h  string
			sp float64
		}
		ch := make(chan pres, len(samples))
		for h, s := range samples {
			go func(h string, s sample) {
				ch <- pres{h: h, sp: probeHost(ctx, s.url, 256<<10, 5*time.Second)}
			}(h, s)
		}
		var list []kv
		for range samples {
			r := <-ch
			speeds[r.h] = r.sp
			list = append(list, kv{r.h, r.sp})
		}
		sort.Slice(list, func(i, j int) bool { return list[i].sp > list[j].sp })
		var parts []string
		for _, e := range list {
			if e.sp >= 1024 {
				parts = append(parts, fmt.Sprintf("%s %.0fKB/s", e.h, e.sp/1024))
			} else if e.sp > 0 {
				parts = append(parts, fmt.Sprintf("%s %.0fB/s", e.h, e.sp))
			} else {
				parts = append(parts, e.h+" 连不上")
			}
		}
		p.logf("speed", "%s", strings.Join(parts, " · "))
		if list[0].sp > 0 {
			headMsg += fmt.Sprintf(" · 最快源 %s %.0fKB/s", list[0].h, list[0].sp/1024)
		} else {
			headMsg += " · 所有源都连不上"
		}
	}
	p.emit(StepFiles, 0.03, headMsg)

	type item struct {
		own  bool
		task dl.Task
	}
	var items []item
	for _, f := range plan.Download {
		urls := []string{f.URL}
		if mi := usableMirror(f); mi != "" {
			urls = append(urls, mi)
		}
		urls = append(urls, ghMirrors(f.URL)...)
		urls = append(urls, netx.SiteMirrors(f.URL)...)
		if len(speeds) > 0 {
			sort.SliceStable(urls, func(i, j int) bool {
				si, oki := speeds[hostOf(urls[i])]
				sj, okj := speeds[hostOf(urls[j])]
				if !oki {
					si = -1
				}
				if !okj {
					sj = -1
				}
				return si > sj
			})
		}
		sha := strings.ToLower(f.SHA1)
		t := dl.Task{
			Key: f.Path, URL: f.URL, Dest: filepath.Join(p.GameDir, filepath.FromSlash(strings.TrimLeft(f.Path, "/"))),
			Size: f.Size, SHA1: sha, URLs: urls, AllowEmpty: f.Size == 0,
		}
		items = append(items, item{own: strings.Contains(f.URL, "cogcraft.top"), task: t})
	}
	// 外部 CDN 的大包先跑、自家站位图小文件收尾
	var tasks []dl.Task
	for _, it := range items {
		if !it.own {
			tasks = append(tasks, it.task)
		}
	}
	for _, it := range items {
		if it.own {
			tasks = append(tasks, it.task)
		}
	}

	tStart := time.Now()
	fst := &dl.Stats{}
	meter := dl.NewRateWindow(3 * time.Second)
	progMsg := func() (float64, string) {
		s := fst.Snapshot()
		seen := s.Bytes
		if s.Rx > seen {
			seen = s.Rx
		}
		el := time.Since(tStart).Seconds()
		if el < 0.5 {
			el = 0.5
		}
		avg := float64(seen) / el
		inst := meter.Rate(float64(seen))
		rate := inst
		if rate <= 0 {
			rate = avg
		}
		left := nbytes - seen
		if left < 0 {
			left = 0
		}
		eta := 0.0
		if rate > 0 {
			eta = float64(left) / rate
		}
		return 0.03 + float64(s.Done)/float64(total)*0.97,
			fmt.Sprintf("%d/%d · %.0f MB · %s · 剩 %s", s.Done, total, float64(seen)/1048576.0, fmtRate(rate), fmtETA(eta))
	}
	stop := make(chan struct{})
	go func() {
		t := time.NewTicker(time.Second)
		defer t.Stop()
		for {
			select {
			case <-stop:
				return
			case <-t.C:
				pct, msg := progMsg()
				p.emit(StepFiles, pct, msg)
			}
		}
	}()
	res := dl.RunTasks(ctx, tasks, dl.Options{
		Workers: 64, Stats: fst, ShouldStop: func() bool { return ctx.Err() != nil },
		Logf: p.logFn, ExtraRounds: 0, RoundPause: 0,
	})
	close(stop)
	if res.Stopped && ctx.Err() != nil {
		return ErrCancelled
	}
	pct, msg := progMsg()
	p.emit(StepFiles, pct, msg)
	if res.Insecure > 0 {
		p.logf("files", "有 %d 个文件因本机 HTTPS 被拦截，按 sha1 校验下载", res.Insecure)
	}
	if len(res.Errors) > 0 {
		errs := res.Errors
		if len(errs) > 6 {
			errs = errs[:6]
		}
		return &Error{fmt.Sprintf("%d 个文件下载失败，可以点重试继续（已下载的不会重下）\n%s",
			len(res.Errors), strings.Join(errs, "\n"))}
	}
	p.emit(StepFiles, 1.0, fmt.Sprintf("同步完成（%d 个文件）", total))
	return nil
}

// ── 工具 ──

func hostOf(u string) string {
	p, err := url.Parse(u)
	if err != nil {
		return ""
	}
	return strings.ToLower(p.Host)
}

func ghMirrors(u string) []string {
	h := hostOf(u)
	if h != "github.com" && !strings.HasSuffix(h, ".githubusercontent.com") {
		return nil
	}
	out := make([]string, 0, len(GHMirrors))
	for _, pre := range GHMirrors {
		out = append(out, pre+u)
	}
	return out
}

// usableMirror 自家站不给外站模组当备份源（带宽是给玩家开站的，不是替上游扛流量的）。
func usableMirror(f manifest.File) string {
	mi := strings.TrimSpace(f.Mirror)
	if mi == "" {
		return ""
	}
	if strings.Contains(hostOf(mi), "cogcraft.top") && !strings.Contains(hostOf(f.URL), "cogcraft.top") {
		return ""
	}
	return mi
}

func probeHost(ctx context.Context, u string, budget int, maxDur time.Duration) float64 {
	if budget <= 0 {
		budget = 256 << 10
	}
	if maxDur <= 0 {
		maxDur = 5 * time.Second
	}
	t0 := time.Now()
	st, err := netx.OpenStream(ctx, "GET", u, nil, false, maxDur)
	if err != nil {
		return 0
	}
	defer st.Close()
	buf := make([]byte, 32<<10)
	got := 0
	for got < budget && time.Since(t0) < maxDur {
		n, rerr := st.Read(buf)
		got += n
		if rerr != nil {
			break
		}
	}
	dt := time.Since(t0).Seconds()
	if got <= 0 || dt <= 0 {
		return 0
	}
	return float64(got) / dt
}

func fmtRate(bps float64) string {
	if bps <= 0 {
		return "0 KB/s"
	}
	if bps >= 1048576 {
		return fmt.Sprintf("%.1f MB/s", bps/1048576.0)
	}
	v := int(bps / 1024)
	if v < 1 {
		v = 1
	}
	return fmt.Sprintf("%d KB/s", v)
}

func fmtETA(sec float64) string {
	if sec <= 0 || sec != sec || sec > 86400 {
		return "—"
	}
	if sec < 60 {
		return fmt.Sprintf("%d 秒", int(sec))
	}
	if sec < 3600 {
		return fmt.Sprintf("%d 分", int(sec/60))
	}
	return fmt.Sprintf("%.1f 小时", sec/3600)
}

func round1(f float64) float64 {
	return float64(int(f*10+0.5)) / 10
}

func joinBase(list []string, n int) string {
	if len(list) > n {
		list = list[:n]
	}
	out := make([]string, 0, len(list))
	for _, x := range list {
		out = append(out, filepath.Base(x))
	}
	return strings.Join(out, "、")
}

func pruneTrash(root string, keep int) {
	ents, err := os.ReadDir(root)
	if err != nil {
		return
	}
	var dirs []string
	for _, e := range ents {
		if e.IsDir() {
			dirs = append(dirs, e.Name())
		}
	}
	sort.Strings(dirs)
	if len(dirs) <= keep {
		return
	}
	for _, n := range dirs[:len(dirs)-keep] {
		_ = os.RemoveAll(filepath.Join(root, n))
	}
}

// RuntimeInfo 给日志用（哪平台跑的准备）。
func RuntimeInfo() string { return runtime.GOOS + "/" + runtime.GOARCH }
