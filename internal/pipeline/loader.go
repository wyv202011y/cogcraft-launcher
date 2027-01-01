package pipeline

// 模组加载器安装（Go 版 engine/pipeline.py::step_loader + engine/patch_installer.py）。
//
// 流程：下载 NeoForge 安装器（多源 + sha1）→ 预取它要用的运行库（整包优先 + 逐个补）
// → 把安装器里的下载地址改写成国内可达的源 → 静默执行 --installClient（失败重试换源）。

import (
	"archive/zip"
	"bufio"
	"bytes"
	"context"
	"crypto/sha1"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/dl"
	"cogcraft.top/launcher/internal/netx"
	"cogcraft.top/launcher/internal/platform"
	"cogcraft.top/launcher/internal/timex"
)

const (
	installerOldPrefix = "https://maven.neoforged.net/releases/"
	installerMCPrefix  = "https://libraries.minecraft.net/"

	installerAliyun  = "https://maven.aliyun.com/repository/public/"
	installerBMCLAPI = "https://bmclapi2.bangbang93.com/maven/"

	installerMirrorRepo = "wyv202011y/cogcraft-launcher"
	installerMirrorTag  = "nf-deps"
	installerGHProxy    = "https://cdn.gh-proxy.com/"
)

// 阿里云（Maven Central 镜像）没有的构件，bmcl 兜底模式下必须留在 bmclapi。
var installerBMCLAPIOnly = []string{
	"net/neoforged/",
	"cpw/mods/",
	"net/minecraftforge/",
	"com/mojang/logging/",
}

// 代码内置的安装器 sha1（与清单 modloader.installer_sha1 互为备份）。
// 只有知道 sha1 才敢开「跳过证书校验」那一档；换加载器版本时在这里补一行。
var installerKnownSHA1 = map[string]string{
	"21.1.268": "616fbe33217edd12e7a74b0264176efa831a1cdd",
}

func isBMCLAPIOnlyPath(p string) bool {
	for _, pref := range installerBMCLAPIOnly {
		if strings.HasPrefix(p, pref) {
			return true
		}
	}
	return false
}

// installerMirrorURL 构件 → 代理拼接后的 GitHub Release 资产地址（资产名 = <sha1><扩展名>）。
func installerMirrorURL(sha, rel string) string {
	return installerGHProxy + "https://github.com/" + installerMirrorRepo +
		"/releases/download/" + installerMirrorTag + "/" + strings.ToLower(sha) + path.Ext(rel)
}

type installerSource struct {
	url     string
	timeout time.Duration
}

// installerSources 安装器候选源 + 各自超时，按优先级排。自托管（清单 installer_url）排第一。
func (p *Pipeline) installerSources() []installerSource {
	v := strings.TrimSpace(p.Manifest.Modloader.Version)
	mirrorPath := fmt.Sprintf("maven/net/neoforged/neoforge/%s/neoforge-%s-installer.jar", v, v)
	cands := []installerSource{
		{strings.TrimSpace(p.Manifest.Modloader.InstallerURL), 60 * time.Second},
		{"https://bmclapi2.bangbang93.com/" + mirrorPath, 30 * time.Second},
		{"https://mirrors.hit.edu.cn/bmclapi/" + mirrorPath, 30 * time.Second},
		{"https://bmclapi.bangbang93.com/" + mirrorPath, 30 * time.Second},
		{"https://maven.neoforged.net/releases/net/neoforged/neoforge/" + v + "/neoforge-" + v + "-installer.jar", 15 * time.Second},
	}
	seen := map[string]bool{}
	var out []installerSource
	for _, c := range cands {
		if c.url == "" || seen[c.url] {
			continue
		}
		seen[c.url] = true
		out = append(out, c)
	}
	return out
}

// installerSHA1 清单说的安装器 sha1；清单没有（旧缓存/测试服换版本）就用代码内置那份。
func (p *Pipeline) installerSHA1() string {
	if s := strings.ToLower(strings.TrimSpace(p.Manifest.Modloader.InstallerSHA1)); s != "" {
		return s
	}
	return strings.ToLower(installerKnownSHA1[strings.TrimSpace(p.Manifest.Modloader.Version)])
}

func installerHostOf(raw string) string {
	if u, err := url.Parse(raw); err == nil && u.Host != "" {
		return u.Host
	}
	return raw
}

func shortHash(s string, n int) string {
	if len(s) > n {
		return s[:n]
	}
	return s
}

// fetchInstaller 下载 NeoForge 安装器：多源轮换 + 按 sha1 钉死内容。
// TLS 校验失败时允许降级 skip-verify，但前提是知道 installer_sha1。
func (p *Pipeline) fetchInstaller(ctx context.Context, dest string) (string, error) {
	want := p.installerSHA1()
	var errs []string
	certHint := false
	type mode struct {
		insecure bool
		tries    int
	}
	for _, src := range p.installerSources() {
		host := installerHostOf(src.url)
		modes := []mode{{false, 2}}
		if want != "" {
			modes = append(modes, mode{true, 1})
		}
		for _, m := range modes {
			tag := host
			if m.insecure {
				tag += "（跳过证书校验，靠 sha1 兜底）"
			}
			p.emit(StepLoader, 0.02, "获取安装器… "+host)
			_, err := netx.DownloadTo(ctx, src.url, dest, netx.DownloadOpts{
				Timeout: src.timeout, Retries: m.tries, Insecure: m.insecure,
			})
			if err == nil && want != "" {
				got, herr := netx.Sha1File(dest)
				if herr != nil {
					err = herr
				} else if !strings.EqualFold(got, want) {
					_ = os.Remove(dest)
					err = fmt.Errorf("sha1 不匹配（清单 %s… 实得 %s…）", shortHash(want, 12), shortHash(got, 12))
				}
			}
			if err == nil {
				size := int64(0)
				if fi, serr := os.Stat(dest); serr == nil {
					size = fi.Size()
				}
				p.logf("loader", "安装器成功 %s insecure=%v size=%d", src.url, m.insecure, size)
				return src.url, nil
			}
			if ctx.Err() != nil {
				return "", ErrCancelled
			}
			if netx.IsCertErr(err) {
				certHint = true
			}
			errs = append(errs, fmt.Sprintf("%s: %v", tag, err))
			p.logf("loader", "安装器失败 %s: %v", tag, err)
		}
	}
	msg := "拿不到 NeoForge 安装器（所有源都失败）：\n  " + strings.Join(errs, "\n  ")
	if certHint {
		msg += "\n提示：这台机器的 HTTPS 被中间设备拦了（杀毒软件的「HTTPS 扫描」/ 加速器 / 代理 / 校园网网关）。把启动器加进白名单或关掉那类功能，再点「重试」。"
	}
	return "", &Error{msg}
}

// ── 安装器改写（engine/patch_installer.py）──

type patchStats struct {
	filesPatched []string
	mirror       int
	aliyun       int
	bmclapi      int
}

func (s *patchStats) total() int { return s.mirror + s.aliyun + s.bmclapi }

// patchInstaller 生成改写后的安装器：把 install_profile.json / version.json 里的
// 下载地址换成 mirror（我们自己的构件镜像）或 bmcl（阿里云 + bmclapi 分流）。
func patchInstaller(srcJar, dstJar, primary string) (*patchStats, error) {
	zr, err := zip.OpenReader(srcJar)
	if err != nil {
		return nil, err
	}
	defer zr.Close()
	tmp := dstJar + ".tmp"
	zf, err := os.Create(tmp)
	if err != nil {
		return nil, err
	}
	zw := zip.NewWriter(zf)
	stats := &patchStats{}
	done := false
	defer func() {
		if !done {
			_ = zw.Close()
			_ = zf.Close()
			_ = os.Remove(tmp)
		}
	}()
	for _, item := range zr.File {
		rc, oerr := item.Open()
		if oerr != nil {
			return nil, oerr
		}
		var buf bytes.Buffer
		_, cerr := io.Copy(&buf, rc)
		rc.Close()
		if cerr != nil {
			return nil, cerr
		}
		data := buf.Bytes()
		if item.Name == "install_profile.json" || item.Name == "version.json" {
			if newText, st, perr := patchInstallerJSON(string(data), primary); perr == nil {
				if st.total() > 0 {
					data = []byte(newText)
					stats.filesPatched = append(stats.filesPatched, fmt.Sprintf("%s (镜像 %d / 阿里云 %d / bmclapi %d)",
						item.Name, st.mirror, st.aliyun, st.bmclapi))
					stats.mirror += st.mirror
					stats.aliyun += st.aliyun
					stats.bmclapi += st.bmclapi
				}
			} else {
				stats.filesPatched = append(stats.filesPatched, fmt.Sprintf("%s 跳过: %v", item.Name, perr))
			}
		}
		w, werr := zw.Create(item.Name)
		if werr != nil {
			return nil, werr
		}
		if _, werr := w.Write(data); werr != nil {
			return nil, werr
		}
	}
	if err := zw.Close(); err != nil {
		return nil, err
	}
	if err := zf.Close(); err != nil {
		return nil, err
	}
	if err := platform.ReplaceRetry(tmp, dstJar); err != nil {
		return nil, err
	}
	done = true
	return stats, nil
}

// patchInstallerJSON 改写一段 JSON 文本里的下载地址，返回 (新文本, 统计)。
func patchInstallerJSON(text, primary string) (string, *patchStats, error) {
	dec := json.NewDecoder(strings.NewReader(text))
	dec.UseNumber()
	var doc any
	if err := dec.Decode(&doc); err != nil {
		return "", nil, err
	}
	shaMap := map[string]string{}
	collectArtifactSHA1(doc, shaMap)
	stats := &patchStats{}
	rewriteInstallerURLs(doc, shaMap, primary, stats)
	var out bytes.Buffer
	enc := json.NewEncoder(&out)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(doc); err != nil {
		return "", nil, err
	}
	return strings.TrimRight(out.String(), "\r\n"), stats, nil
}

// collectArtifactSHA1 递归收集 path → sha1（构件清单里每个 artifact 都带 path 和 sha1）。
func collectArtifactSHA1(node any, out map[string]string) {
	switch v := node.(type) {
	case map[string]any:
		if art, ok := v["artifact"].(map[string]any); ok {
			p, _ := art["path"].(string)
			s, _ := art["sha1"].(string)
			if p != "" && s != "" {
				out[p] = strings.ToLower(s)
			}
		}
		if d, ok := v["downloads"].(map[string]any); ok {
			collectArtifactSHA1(d, out)
		}
		for _, child := range v {
			switch child.(type) {
			case map[string]any, []any:
				collectArtifactSHA1(child, out)
			}
		}
	case []any:
		for _, child := range v {
			collectArtifactSHA1(child, out)
		}
	}
}

// rewriteInstallerURLs 原地改写所有指向官方 maven 的下载 url。
func rewriteInstallerURLs(node any, shaMap map[string]string, primary string, stats *patchStats) {
	switch v := node.(type) {
	case map[string]any:
		if u, ok := v["url"].(string); ok {
			for _, pref := range []string{installerOldPrefix, installerMCPrefix} {
				if !strings.HasPrefix(u, pref) {
					continue
				}
				rest := u[len(pref):]
				if sha, has := shaMap[rest]; primary == "mirror" && has && sha != "" {
					v["url"] = installerMirrorURL(sha, rest)
					stats.mirror++
				} else if isBMCLAPIOnlyPath(rest) {
					v["url"] = installerBMCLAPI + rest
					stats.bmclapi++
				} else {
					v["url"] = installerAliyun + rest
					stats.aliyun++
				}
				break
			}
		}
		for _, child := range v {
			switch child.(type) {
			case map[string]any, []any:
				rewriteInstallerURLs(child, shaMap, primary, stats)
			}
		}
	case []any:
		for _, child := range v {
			rewriteInstallerURLs(child, shaMap, primary, stats)
		}
	}
}

// ── 安装器要用的运行库预取 ──

type loaderArtifact struct {
	sha  string
	size int64
}

// prefetchLoaderLibs 把安装器要下的构件并行拉进 libraries/，逐个校验 sha1。
// 预取失败不影响正确性（安装器会用改写后的地址自己补），所以内部吞掉错误只记日志。
func (p *Pipeline) prefetchLoaderLibs(ctx context.Context, rawJar string) {
	zr, err := zip.OpenReader(rawJar)
	if err != nil {
		p.logf("loader", "读安装器清单失败，跳过预取: %v", err)
		return
	}
	var profile struct {
		Libraries []struct {
			Downloads struct {
				Artifact struct {
					Path string `json:"path"`
					SHA1 string `json:"sha1"`
					Size int64  `json:"size"`
				} `json:"artifact"`
			} `json:"downloads"`
		} `json:"libraries"`
	}
	found := false
	for _, f := range zr.File {
		if f.Name != "install_profile.json" {
			continue
		}
		rc, oerr := f.Open()
		if oerr != nil {
			zr.Close()
			p.logf("loader", "读安装器清单失败，跳过预取: %v", oerr)
			return
		}
		var buf bytes.Buffer
		_, cerr := io.Copy(&buf, io.LimitReader(rc, 8<<20))
		rc.Close()
		if cerr != nil {
			zr.Close()
			p.logf("loader", "读安装器清单失败，跳过预取: %v", cerr)
			return
		}
		if jerr := json.Unmarshal(buf.Bytes(), &profile); jerr != nil {
			zr.Close()
			p.logf("loader", "读安装器清单失败，跳过预取: %v", jerr)
			return
		}
		found = true
		break
	}
	zr.Close()
	if !found {
		p.logf("loader", "读安装器清单失败，跳过预取: 安装器里没有 install_profile.json")
		return
	}

	want := map[string]loaderArtifact{}
	var paths []string
	for _, lib := range profile.Libraries {
		art := lib.Downloads.Artifact
		if art.Path == "" || art.SHA1 == "" {
			continue
		}
		if _, ok := want[art.Path]; !ok {
			paths = append(paths, art.Path)
		}
		want[art.Path] = loaderArtifact{sha: strings.ToLower(art.SHA1), size: art.Size}
	}
	if len(want) == 0 {
		return
	}
	sort.Strings(paths)
	libRoot := filepath.Join(p.GameDir, "libraries")
	_ = os.MkdirAll(libRoot, 0o755)
	check := func(fp string, a loaderArtifact) bool {
		fi, err := os.Stat(fp)
		if err != nil || fi.Size() != a.size {
			return false
		}
		h, err := netx.Sha1File(fp)
		return err == nil && strings.EqualFold(h, a.sha)
	}
	var todo []string
	for _, rel := range paths {
		fp := filepath.Join(libRoot, filepath.FromSlash(rel))
		if check(fp, want[rel]) {
			continue
		}
		todo = append(todo, rel)
	}
	if len(todo) == 0 {
		return
	}
	total := len(todo)
	p.logf("loader", "预取 %d/%d 个构件", total, len(want))

	// ① 整包优先：70 个小文件逐个请求会被「每请求握手 + 代理转发」的延迟拖死。
	//    整包名按「镜像专属构件的 path+sha1 清单」取哈希：内容变了名字就变。
	var keyParts []string
	for _, rel := range paths {
		if isBMCLAPIOnlyPath(rel) {
			keyParts = append(keyParts, rel+":"+want[rel].sha+"\n")
		}
	}
	sum := sha1.Sum([]byte(strings.Join(keyParts, "")))
	bundleName := "bundle-" + hex.EncodeToString(sum[:]) + ".zip"
	bundleURL := installerGHProxy + "https://github.com/" + installerMirrorRepo +
		"/releases/download/" + installerMirrorTag + "/" + bundleName
	bpath := filepath.Join(libRoot, ".bundle.part")
	p.emit(StepLoader, 0.16, "下载运行库整包…")
	br := dl.RunTasks(ctx, []dl.Task{{
		Key: bundleName, Dest: bpath, URLs: []string{bundleURL},
		Timeout: 180 * time.Second, Retries: 2,
	}}, dl.Options{Workers: 1, Logf: p.logFn})
	if br.ErrorCount > 0 {
		first := "无可用源"
		if len(br.Errors) > 0 {
			first = br.Errors[0]
		}
		p.logf("loader", "整包不可用，退回逐个下载: %s", first)
		_ = os.Remove(bpath)
	} else {
		n, xerr := unzipInto(bpath, libRoot)
		_ = os.Remove(bpath)
		if xerr != nil {
			p.logf("loader", "整包不可用，退回逐个下载: %v", xerr)
		} else {
			p.logf("loader", "整包解出 %d 个文件", n)
		}
	}
	if ctx.Err() != nil {
		return
	}

	// ② 整包没覆盖到 / 校验不过的，再逐个补（兜底：镜像单文件 → 阿里云 → bmclapi）。
	done := 0
	var left []string
	for _, rel := range todo {
		fp := filepath.Join(libRoot, filepath.FromSlash(rel))
		if check(fp, want[rel]) {
			done++
			continue
		}
		left = append(left, rel)
	}
	p.logf("loader", "整包后仍缺 %d 个，逐个补", len(left))
	prog := func(n int) (float64, string) {
		if n > total {
			n = total
		}
		return 0.15 + 0.45*float64(n)/float64(max(1, total)),
			fmt.Sprintf("准备运行库 %d/%d", n, total)
	}
	pct, msg := prog(done)
	p.emit(StepLoader, pct, msg)
	baseDone := done

	if len(left) > 0 {
		tasks := make([]dl.Task, 0, len(left))
		for _, rel := range left {
			a := want[rel]
			fp := filepath.Join(libRoot, filepath.FromSlash(rel))
			cands := []string{installerMirrorURL(a.sha, rel)}
			if !isBMCLAPIOnlyPath(rel) {
				cands = append(cands, installerAliyun+rel)
			}
			cands = append(cands, installerBMCLAPI+rel)
			tasks = append(tasks, dl.Task{
				Key: rel, Dest: fp, Size: a.size, SHA1: a.sha,
				URLs: cands, Timeout: 90 * time.Second,
			})
		}
		res := dl.RunTasks(ctx, tasks, dl.Options{
			Workers: 32, ShouldStop: func() bool { return ctx.Err() != nil },
			OnDone: func(dn, _ int, _ int64, _ int64) {
				pct, msg := prog(baseDone + dn)
				p.emit(StepLoader, pct, msg)
			},
			Logf: p.logFn, ExtraRounds: 1, RoundPause: time.Second,
		})
		if ctx.Err() != nil {
			return
		}
		if res.Rounds > 1 {
			p.logf("loader", "首轮还缺 %d 个，隔 1 秒再补一轮", res.FirstFailed)
		}
		if res.ErrorCount > 0 {
			p.logf("loader", "补轮后仍缺 %d 个（安装器会用改写后的地址自己补）", res.ErrorCount)
		}
	}
	p.emit(StepLoader, 0.6, "运行库准备完毕")
}

// unzipInto 把整包解到 destRoot；跳过绝对路径与带 .. 的条目。
func unzipInto(zipPath, destRoot string) (int, error) {
	zr, err := zip.OpenReader(zipPath)
	if err != nil {
		return 0, err
	}
	defer zr.Close()
	n := 0
	for _, f := range zr.File {
		name := f.Name
		if strings.HasPrefix(name, "/") || strings.HasPrefix(name, "\\") || strings.HasSuffix(name, "/") {
			continue
		}
		if unsafeZipName(name) {
			continue
		}
		dst := filepath.Join(destRoot, filepath.FromSlash(name))
		if err := os.MkdirAll(filepath.Dir(dst), 0o755); err != nil {
			return n, err
		}
		rc, err := f.Open()
		if err != nil {
			return n, err
		}
		out, err := os.Create(dst)
		if err != nil {
			rc.Close()
			return n, err
		}
		_, cerr := io.Copy(out, rc)
		rc.Close()
		out.Close()
		if cerr != nil {
			return n, cerr
		}
		n++
	}
	return n, nil
}

func unsafeZipName(name string) bool {
	for _, seg := range strings.FieldsFunc(name, func(r rune) bool { return r == '/' || r == '\\' }) {
		if seg == ".." {
			return true
		}
	}
	return false
}

// ── 跑安装器 ──

func truncRunes(s string, n int) string {
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[:n])
}

// runInstaller 跑一次安装器，返回 (退出码, 输出行)。输出边读边回进度。
func (p *Pipeline) runInstaller(ctx context.Context, jar string) (int, []string, error) {
	if _, err := os.Stat(p.JavaExe); err != nil {
		return -1, nil, &Error{"找不到 Java：" + p.JavaExe}
	}
	args := []string{"-Xmx2G", "-Djava.net.preferIPv4Stack=true", "-jar", jar, "--installClient", p.GameDir}
	p.logf("loader", "执行 %s %s", p.JavaExe, strings.Join(args, " "))
	cmd := exec.CommandContext(ctx, p.JavaExe, args...)
	platform.HideWindow(cmd)
	pr, pw, err := os.Pipe()
	if err != nil {
		return -1, nil, &Error{"启动安装器失败：" + err.Error()}
	}
	cmd.Stdout = pw
	cmd.Stderr = pw
	if err := cmd.Start(); err != nil {
		pw.Close()
		pr.Close()
		return -1, nil, &Error{"启动安装器失败：" + err.Error()}
	}
	pw.Close()
	lines := make([]string, 0, 256)
	sc := bufio.NewScanner(pr)
	sc.Buffer(make([]byte, 64*1024), 1<<20)
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		lines = append(lines, line)
		msg := line
		if msg == "" {
			msg = "安装中…"
		}
		pct := 0.22 + float64(len(lines))*0.004
		if pct > 0.9 {
			pct = 0.9
		}
		p.emit(StepLoader, pct, truncRunes(msg, 80))
		if ctx.Err() != nil {
			break
		}
	}
	pr.Close()
	werr := cmd.Wait()
	if ctx.Err() != nil {
		return -1, lines, ErrCancelled
	}
	code := 0
	if werr != nil {
		var ee *exec.ExitError
		if errors.As(werr, &ee) {
			code = ee.ExitCode()
		} else {
			return -1, lines, &Error{"安装器运行失败：" + werr.Error()}
		}
	}
	return code, lines, nil
}

func tailSlice(list []string, n int) []string {
	if len(list) <= n {
		return list
	}
	return list[len(list)-n:]
}

// installLoader 是流水线的「安装模组加载器」一步（对应 1.x Pipeline.step_loader）。
func (p *Pipeline) installLoader(ctx context.Context) error {
	if p.LoaderInstalled() {
		p.emit(StepLoader, 1.0, "已安装，跳过")
		return nil
	}
	cache := filepath.Join(p.GameDir, ".cogcraft", "cache")
	if err := os.MkdirAll(cache, 0o755); err != nil {
		return &Error{"无法创建缓存目录：" + err.Error()}
	}
	raw := filepath.Join(cache, p.LoaderID()+"-installer.jar")
	if _, err := os.Stat(raw); err != nil {
		p.emit(StepLoader, 0.02, "获取安装器…")
		if _, ferr := p.fetchInstaller(ctx, raw); ferr != nil {
			return ferr
		}
	}
	if ctx.Err() != nil {
		return ErrCancelled
	}
	p.emit(StepLoader, 0.15, "准备运行库…")
	p.prefetchLoaderLibs(ctx, raw)
	if ctx.Err() != nil {
		return ErrCancelled
	}

	// 两份改写：构件镜像（首选）+ bmclapi/阿里云（兜底）。重试时换一份试。
	type variant struct {
		primary string
		path    string
	}
	var variants []variant
	for _, v := range []struct{ primary, suffix string }{{"mirror", "mirror"}, {"bmcl", "bmcl"}} {
		dst := filepath.Join(cache, p.LoaderID()+"-installer-"+v.suffix+".jar")
		if _, err := os.Stat(dst); err != nil {
			st, perr := patchInstaller(raw, dst, v.primary)
			if perr != nil {
				return &Error{"改写安装器失败：" + perr.Error()}
			}
			p.logf("loader", "改写(%s): %s", v.primary, strings.Join(st.filesPatched, "，"))
		}
		variants = append(variants, variant{v.primary, dst})
	}

	// 安装器要求目标目录里有 launcher_profiles.json。
	lp := filepath.Join(p.GameDir, "launcher_profiles.json")
	if _, err := os.Stat(lp); err != nil {
		_ = os.WriteFile(lp, []byte(`{"profiles": {}, "settings": {}, "version": 3}`), 0o644)
	}

	plan := []variant{variants[0], variants[0], variants[1]}
	lastCode := 0
	var lastLines []string
	for i, v := range plan {
		if i > 0 {
			waitSec := 2 + (i+1)*2
			p.emit(StepLoader, 0.2, fmt.Sprintf("第 %d 次没装完，%d 秒后重试（第 %d 次）…", i, waitSec, i+1))
			p.logf("loader", "第 %d 次尝试，源=%s，等 %ds", i+1, v.primary, waitSec)
			if serr := timex.Sleep(ctx, time.Duration(waitSec)*time.Second); serr != nil {
				return ErrCancelled
			}
		}
		code, lines, ierr := p.runInstaller(ctx, v.path)
		if ierr != nil {
			if errors.Is(ierr, ErrCancelled) || ctx.Err() != nil {
				return ErrCancelled
			}
			return ierr
		}
		if code == 0 && p.LoaderInstalled() {
			p.emit(StepLoader, 1.0, "安装完成")
			return nil
		}
		lastCode, lastLines = code, lines
		p.logf("loader", "第 %d 次失败 code=%d 源=%s", i+1, code, v.primary)
		p.logf("loader", "失败输出尾部:\n%s", strings.Join(tailSlice(lines, 40), "\n"))
	}
	p.logf("loader", "全部尝试失败:\n%s", strings.Join(tailSlice(lastLines, 40), "\n"))
	detail := strings.Join(tailSlice(lastLines, 15), "\n")
	msg := fmt.Sprintf("模组加载器安装失败（退出码 %d）\n%s", lastCode, detail)
	lowerTail := strings.ToLower(strings.Join(tailSlice(lastLines, 40), "\n"))
	if strings.Contains(lowerTail, "failed to download") {
		msg += fmt.Sprintf("\n\n这是安装器下载它自己的运行库时断的，已经自动重试了 %d 次。\n检查一下：本地网络是否稳定（挂加速器/代理的话先关掉再点重试）、安全软件是否在拦下载。再点一次重试通常会接着上次的进度继续。", len(plan))
	} else {
		msg += fmt.Sprintf("\n\n已自动尝试 %d 次。再点一次重试可以只补没下完的部分。", len(plan))
	}
	return &Error{msg}
}
