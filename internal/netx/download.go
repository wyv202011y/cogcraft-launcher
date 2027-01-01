package netx

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

// ── 自家站候选（内网 / 吉林镜像 / 香港主站）──

// LanSiteURL 公网站点地址 → 内网直连地址（不是我们的域名返回 false）。
func LanSiteURL(raw string) (string, bool) {
	u, err := url.Parse(raw)
	if err != nil || u.Hostname() == "" {
		return "", false
	}
	if !siteHosts[strings.ToLower(u.Hostname())] {
		return "", false
	}
	path := u.Path
	if path == "" {
		path = "/"
	}
	q := ""
	if u.RawQuery != "" {
		q = "?" + u.RawQuery
	}
	return fmt.Sprintf("http://%s:%d%s%s", LANHost, LANSitePort, path, q), true
}

// SiteMirrors 自家站地址 → 国内直连候选（不是我们的域名返回 nil）。
func SiteMirrors(raw string) []string {
	u, err := url.Parse(raw)
	if err != nil || !siteHosts[strings.ToLower(u.Hostname())] {
		return nil
	}
	path := u.Path
	if path == "" {
		path = "/"
	}
	q := ""
	if u.RawQuery != "" {
		q = "?" + u.RawQuery
	}
	var out []string
	for _, b := range SiteMirrorBases {
		b = strings.TrimRight(b, "/")
		if b == "" {
			continue
		}
		cand := b + path + q
		dup := false
		for _, x := range out {
			if x == cand {
				dup = true
				break
			}
		}
		if !dup {
			out = append(out, cand)
		}
	}
	return out
}

// SiteTryOrder 自家站的尝试顺序：国内镜像（吉林）→ 主站（香港）；外站原样 [url]。
func SiteTryOrder(raw string) []string {
	cands := SiteMirrors(raw)
	for _, c := range cands {
		if c == raw {
			return cands
		}
	}
	return append(cands, raw)
}

func hasAuthPrefix(path string) bool {
	return path == "/auth" || strings.HasPrefix(path, "/auth/")
}

// LanAuthURL 认证服地址 → 内网直连（保留 /auth 前缀；loopback 兜底地址要补前缀）。
func LanAuthURL(raw string) (string, bool) {
	u, err := url.Parse(raw)
	if err != nil || u.Hostname() == "" {
		return "", false
	}
	host := strings.ToLower(u.Hostname())
	path := u.Path
	if path == "" {
		path = "/"
	}
	if siteHosts[host] {
		if !hasAuthPrefix(path) {
			return "", false
		}
	} else if loopback[host] {
		if !hasAuthPrefix(path) {
			path = "/auth" + path
		}
	} else {
		return "", false
	}
	q := ""
	if u.RawQuery != "" {
		q = "?" + u.RawQuery
	}
	return fmt.Sprintf("http://%s:%d%s%s", LANHost, LANAuthPort, path, q), true
}

// ── 小文件（JSON / 清单）──

func readSmall(s *Stream, limit int64) ([]byte, error) {
	b, err := io.ReadAll(io.LimitReader(s, limit))
	if err != nil {
		return nil, err
	}
	return b, nil
}

func getBytesOnce(ctx context.Context, raw string, timeout time.Duration, retries int, insecure bool) ([]byte, error) {
	if retries < 1 {
		retries = 1
	}
	var last error
	for i := 0; i < retries; i++ {
		st, err := OpenStream(ctx, "GET", raw, nil, insecure, timeout)
		if err == nil {
			switch st.Resp.StatusCode {
			case http.StatusOK, http.StatusPartialContent:
				b, rerr := readSmall(st, maxGetBytes)
				st.Close()
				if rerr == nil {
					return b, nil
				}
				err = rerr
			default:
				code := st.Resp.StatusCode
				st.Close()
				err = fmt.Errorf("HTTP %d", code)
			}
		}
		last = err
		if Permanent(err) || IsRateLimited(err) {
			break
		}
		if i < retries-1 {
			if serr := SleepBeforeRetry(ctx, i, err, time.Second); serr != nil {
				break
			}
		}
	}
	if last == nil {
		last = errors.New("未知错误")
	}
	return nil, fmt.Errorf("请求失败 %s: %w", raw, last)
}

// GetBytesInsecure 免证书校验取（只在调用方手上握着 sha1/size 能核对内容时才用）。
func GetBytesInsecure(ctx context.Context, raw string, timeout time.Duration, retries int) ([]byte, error) {
	if timeout <= 0 {
		timeout = 30 * time.Second
	}
	return getBytesOnce(ctx, raw, timeout, retries, true)
}

// GetBytes 取一个 URL 的内容。自家域名按 SiteTryOrder 走，全挂且是「没连上」时试内网。
func GetBytes(ctx context.Context, raw string, timeout time.Duration, retries int) ([]byte, error) {
	if timeout <= 0 {
		timeout = 30 * time.Second
	}
	var last error
	for _, u := range SiteTryOrder(raw) {
		primary := u == raw
		to, r := timeout, retries
		if !primary {
			to = minDur(timeout, MirrorTimeout)
			r = 1
		}
		b, err := getBytesOnce(ctx, u, to, r, false)
		if err == nil {
			return b, nil
		}
		last = err
	}
	if alt, ok := LanSiteURL(raw); ok && last != nil && ConnDown(last) {
		return getBytesOnce(ctx, alt, minDur(timeout, LANTimeout), 1, false)
	}
	if last == nil {
		last = errors.New("未知错误")
	}
	return nil, last
}

// Conditional 是带条件请求的结果。
type Conditional struct {
	Status       int
	Body         []byte
	ETag         string
	LastModified string
}

func getConditionalOnce(ctx context.Context, raw string, timeout time.Duration, etag, lastMod string, retries int) (Conditional, error) {
	if retries < 1 {
		retries = 1
	}
	var last error
	for i := 0; i < retries; i++ {
		hdr := map[string]string{}
		if etag != "" {
			hdr["If-None-Match"] = etag
		}
		if lastMod != "" {
			hdr["If-Modified-Since"] = lastMod
		}
		st, err := OpenStream(ctx, "GET", raw, hdr, false, timeout)
		if err == nil {
			body, rerr := readSmall(st, maxGetBytes)
			out := Conditional{
				Status:       st.Resp.StatusCode,
				Body:         body,
				ETag:         strings.TrimSpace(st.Resp.Header.Get("ETag")),
				LastModified: strings.TrimSpace(st.Resp.Header.Get("Last-Modified")),
			}
			st.Close()
			if rerr == nil {
				return out, nil
			}
			err = rerr
		}
		var se *StatusError
		if errors.As(err, &se) && se.Code == http.StatusNotModified {
			return Conditional{Status: http.StatusNotModified}, nil
		}
		last = err
		if Permanent(err) || IsRateLimited(err) {
			break
		}
		if i < retries-1 {
			if serr := SleepBeforeRetry(ctx, i, err, time.Second); serr != nil {
				break
			}
		}
	}
	if last == nil {
		last = errors.New("未知错误")
	}
	return Conditional{}, fmt.Errorf("请求失败 %s: %w", raw, last)
}

// GetConditional 带 If-None-Match / If-Modified-Since 的 GET（镜像跳不带 ETag，只带时间）。
func GetConditional(ctx context.Context, raw string, etag, lastMod string, timeout time.Duration, retries int) (Conditional, error) {
	if timeout <= 0 {
		timeout = 20 * time.Second
	}
	var last error
	for _, u := range SiteTryOrder(raw) {
		primary := u == raw
		to, r, e := timeout, retries, etag
		if !primary {
			to = minDur(timeout, MirrorTimeout)
			r = 1
			e = "" // nginx 和 OLS 的 ETag 算法不同，带过去永远对不上
		}
		res, err := getConditionalOnce(ctx, u, to, e, lastMod, r)
		if err == nil {
			return res, nil
		}
		last = err
	}
	if alt, ok := LanSiteURL(raw); ok && last != nil && ConnDown(last) {
		return getConditionalOnce(ctx, alt, minDur(timeout, LANTimeout), "", "", 1)
	}
	if last == nil {
		last = errors.New("未知错误")
	}
	return Conditional{}, last
}

// ── Range 探测 ──

var rangeProbe sync.Map // "scheme://host" → bool

// SupportsRanges 判断源是否支持 Range 分块（带 Range: bytes=0-0 只回 1 字节 = 支持）。
func SupportsRanges(ctx context.Context, raw string) bool {
	u, err := url.Parse(NormalizeURL(raw))
	if err != nil {
		return false
	}
	key := u.Scheme + "://" + u.Host
	if v, ok := rangeProbe.Load(key); ok {
		return v.(bool)
	}
	ok := false
	st, err := OpenStream(ctx, "GET", raw, map[string]string{"Range": "bytes=0-0"}, false, 20*time.Second)
	if err == nil {
		if st.Resp.StatusCode == http.StatusPartialContent {
			buf := make([]byte, 4)
			n, _ := io.ReadFull(st, buf)
			ok = n == 1
		}
		st.Close()
	} else if IsRateLimited(err) || ctx.Err() != nil {
		// 源正在冷却 / 被取消：这次结论不可信，别写进缓存
		return false
	}
	rangeProbe.Store(key, ok)
	return ok
}

// ── 单文件 Range 分块并发下载 ──

// RangeOpts 是 DownloadRanges 的可选项。
type RangeOpts struct {
	Timeout  time.Duration
	Chunk    int
	Insecure bool
	OnChunk  func(int)
}

// DownloadRanges 单文件按 Range 切块并发下，写进同一临时文件后原子替换。
// 任何一块失败就整体报错并清掉分片，由调用方回退单线程（绝不拼出 sha1 不过的文件）。
func DownloadRanges(ctx context.Context, raw, dest string, total int64, parts int, o RangeOpts) (int64, error) {
	if o.Timeout <= 0 {
		o.Timeout = 120 * time.Second
	}
	if o.Chunk <= 0 {
		o.Chunk = 1 << 18
	}
	if total <= 0 {
		return 0, errors.New("DownloadRanges: total <= 0")
	}
	// 每块至少 256KB（以前是 1MB → 2MB 的包只能拆 2 片，尾巴上根本拉不起并发）
	if maxParts := int(total / (256 << 10)); maxParts < parts {
		parts = maxParts
	}
	if parts < 1 {
		parts = 1
	}
	if parts == 1 {
		return DownloadTo(ctx, raw, dest, DownloadOpts{Timeout: o.Timeout, Retries: 3,
			ChunkSize: o.Chunk, OnChunk: o.OnChunk, Insecure: o.Insecure, ExpectSize: total})
	}
	if err := os.MkdirAll(filepath.Dir(dest), 0o755); err != nil {
		return 0, err
	}
	tmp := dest + ".part"
	f, err := os.OpenFile(tmp, os.O_CREATE|os.O_RDWR|os.O_TRUNC, 0o644)
	if err != nil {
		return 0, err
	}
	if err := f.Truncate(total); err != nil {
		f.Close()
		os.Remove(tmp)
		return 0, err
	}
	seg := total / int64(parts)
	rctx, cancel := context.WithCancel(ctx)
	defer cancel()
	var wg sync.WaitGroup
	errCh := make(chan error, parts)
	for i := 0; i < parts; i++ {
		s := int64(i) * seg
		e := s + seg - 1
		if i == parts-1 {
			e = total - 1
		}
		wg.Add(1)
		go func(s, e int64) {
			defer wg.Done()
			if err := fetchRangePart(rctx, raw, f, s, e, o); err != nil {
				select {
				case errCh <- err:
				default:
				}
				cancel()
			}
		}(s, e)
	}
	wg.Wait()
	close(errCh)
	if err := <-errCh; err != nil {
		f.Close()
		os.Remove(tmp)
		return 0, err
	}
	if err := f.Sync(); err != nil {
		f.Close()
		os.Remove(tmp)
		return 0, err
	}
	f.Close()
	if err := os.Rename(tmp, dest); err != nil {
		os.Remove(tmp)
		return 0, err
	}
	return total, nil
}

// fetchRangePart 下这一段 [s,e]：单段传输中断（对端断流、读超时）就从已写到的偏移续传，
// 不把整文件的分片全部作废回退单线程（以前任一片抖一下，8 路并发白费、整包重来）。
// 限流（429/503）/永久错误 / ctx 取消立刻上交，由上层换下一个候选源。
func fetchRangePart(ctx context.Context, raw string, f *os.File, s, e int64, o RangeOpts) error {
	pos := s
	var last error
	for attempt := 0; attempt < 3; attempt++ {
		n, err := fetchRangeOnce(ctx, raw, f, pos, e, o)
		pos += n
		if err == nil {
			if pos > e {
				return nil
			}
			err = fmt.Errorf("分片未传完：%d/%d 字节", pos-s, e-s+1)
		}
		last = err
		if IsRateLimited(err) || Permanent(err) || ctx.Err() != nil {
			return err
		}
		if attempt < 2 {
			if serr := SleepBeforeRetry(ctx, attempt, err, 400*time.Millisecond); serr != nil {
				return serr
			}
		}
	}
	return last
}

// fetchRangeOnce 发一次 Range 请求，从 pos 写到 e（写进分片共享文件 f 的对应偏移）。
func fetchRangeOnce(ctx context.Context, raw string, f *os.File, pos, e int64, o RangeOpts) (int64, error) {
	hdr := map[string]string{"Range": fmt.Sprintf("bytes=%d-%d", pos, e)}
	st, err := OpenStream(ctx, "GET", raw, hdr, o.Insecure, o.Timeout)
	if err != nil {
		return 0, err
	}
	defer st.Close()
	if st.Resp.StatusCode != http.StatusPartialContent {
		return 0, fmt.Errorf("源不支持 Range（HTTP %d）", st.Resp.StatusCode)
	}
	want := e - pos + 1
	buf := make([]byte, o.Chunk)
	var got int64
	for got < want {
		n, rerr := st.Read(buf)
		if n > 0 {
			if _, werr := f.WriteAt(buf[:n], pos+got); werr != nil {
				return got, werr
			}
			got += int64(n)
			if o.OnChunk != nil {
				o.OnChunk(n)
			}
		}
		if rerr == io.EOF {
			break
		}
		if rerr != nil {
			return got, rerr
		}
	}
	if got != want {
		return got, fmt.Errorf("分片长度不符：拿到 %d，应为 %d", got, want)
	}
	return got, nil
}

// ── 整文件下载（带断点续传）──

// DownloadOpts 是 DownloadTo 的可选项。
type DownloadOpts struct {
	Timeout    time.Duration
	Retries    int
	ChunkSize  int
	OnChunk    func(int)
	AllowEmpty bool
	Insecure   bool
	ExpectSize int64
}

// DownloadTo 下载到 dest（原子替换）。ExpectSize > 0 且源支持 Range 时支持断点续传。
func DownloadTo(ctx context.Context, raw, dest string, o DownloadOpts) (int64, error) {
	if o.Timeout <= 0 {
		o.Timeout = 120 * time.Second
	}
	if o.Retries <= 0 {
		o.Retries = 3
	}
	if o.ChunkSize <= 0 {
		o.ChunkSize = 1 << 18
	}
	if err := os.MkdirAll(filepath.Dir(dest), 0o755); err != nil {
		return 0, err
	}
	tmp := dest + ".part"
	var have int64
	if o.ExpectSize > 0 {
		if fi, err := os.Stat(tmp); err == nil {
			have = fi.Size()
			if have <= 0 || have >= o.ExpectSize || !SupportsRanges(ctx, raw) {
				have = 0
				_ = os.Remove(tmp)
			}
		}
	}
	var last error
	retries := o.Retries
	for i := 0; i < retries; i++ {
		n, err := downloadOnce(ctx, raw, tmp, &have, o)
		if err == nil {
			got := have + n
			switch {
			case n == 0 && have == 0 && !o.AllowEmpty:
				err = &BadContentError{"收到 0 字节"}
			case o.ExpectSize > 0 && got != o.ExpectSize:
				err = &BadContentError{fmt.Sprintf("大小不符：拿到 %d，清单写 %d", got, o.ExpectSize)}
			default:
				if rerr := os.Rename(tmp, dest); rerr != nil {
					err = rerr
				} else {
					return got, nil
				}
			}
		}
		last = err
		// 断点续传：内容错误/永久错误 → .part 不可信；传输层错误 → 保留已下部分接着要
		resumable := !IsBadContent(err) && !Permanent(err)
		have = 0
		if resumable {
			if fi, e := os.Stat(tmp); e == nil {
				have = fi.Size()
			}
			if have > 0 && !SupportsRanges(ctx, raw) {
				have = 0
			}
		}
		if have == 0 {
			_ = os.Remove(tmp)
		}
		if Permanent(err) || IsRateLimited(err) {
			// 429/503 不在同一源上死等：该源已进冷却，交回上层换下一个候选源
			break
		}
		if i < retries-1 {
			if serr := SleepBeforeRetry(ctx, i, err, 1200*time.Millisecond); serr != nil {
				break
			}
		}
	}
	if last == nil {
		last = errors.New("未知错误")
	}
	return 0, fmt.Errorf("下载失败 %s: %w", raw, last)
}

// downloadOnce 试着下一次；have 是续传起点（若服务端忽略 Range 回 200 会自动归零重写）。
func downloadOnce(ctx context.Context, raw, tmp string, have *int64, o DownloadOpts) (int64, error) {
	hdr := map[string]string{}
	if *have > 0 {
		hdr["Range"] = fmt.Sprintf("bytes=%d-", *have)
	}
	st, err := OpenStream(ctx, "GET", raw, hdr, o.Insecure, o.Timeout)
	if err != nil {
		return 0, err
	}
	defer st.Close()
	flags := os.O_CREATE | os.O_WRONLY
	if *have > 0 && st.Resp.StatusCode == http.StatusPartialContent {
		flags |= os.O_APPEND
	} else {
		flags |= os.O_TRUNC
		*have = 0
	}
	f, err := os.OpenFile(tmp, flags, 0o644)
	if err != nil {
		return 0, err
	}
	defer f.Close()
	buf := make([]byte, o.ChunkSize)
	var n int64
	for {
		r, rerr := st.Read(buf)
		if r > 0 {
			if _, werr := f.Write(buf[:r]); werr != nil {
				return n, werr
			}
			n += int64(r)
			if o.OnChunk != nil {
				o.OnChunk(r)
			}
		}
		if rerr == io.EOF {
			break
		}
		if rerr != nil {
			return n, rerr
		}
	}
	return n, nil
}

// ── 探活 / 测速 ──

// HeadOK 检查 URL 是否可下载（先 HEAD，不行退 GET 首字节）；失败会试内网地址。
func HeadOK(ctx context.Context, raw string, timeout time.Duration) (bool, string) {
	if timeout <= 0 {
		timeout = 20 * time.Second
	}
	ok, note := headOKOnce(ctx, raw, timeout)
	if ok {
		return ok, note
	}
	if alt, has := LanSiteURL(raw); has {
		ok2, note2 := headOKOnce(ctx, alt, minDur(timeout, LANTimeout))
		if ok2 {
			return true, note2 + "（内网）"
		}
	}
	return ok, note
}

func headOKOnce(ctx context.Context, raw string, timeout time.Duration) (bool, string) {
	st, err := OpenStream(ctx, "HEAD", raw, nil, false, timeout)
	if err == nil {
		cl := st.Resp.Header.Get("Content-Length")
		if cl == "" {
			cl = "?"
		}
		code := st.Resp.StatusCode
		st.Close()
		return true, fmt.Sprintf("HTTP %d · %s 字节", code, cl)
	}
	st, err = OpenStream(ctx, "GET", raw, map[string]string{"Range": "bytes=0-0"}, false, timeout)
	if err == nil {
		code := st.Resp.StatusCode
		st.Close()
		return true, fmt.Sprintf("HTTP %d · 支持 Range", code)
	}
	return false, shortErr(err)
}

// ProbeFirstByte 量「首个数据块到手」要多久（自更新选源排序用）；拿不到返回 ok=false。
func ProbeFirstByte(ctx context.Context, raw string, timeout time.Duration, sample int) (time.Duration, bool) {
	if timeout <= 0 {
		timeout = 6 * time.Second
	}
	if sample <= 0 {
		sample = 1 << 16
	}
	t0 := time.Now()
	st, err := OpenStream(ctx, "GET", raw, map[string]string{
		"Range": fmt.Sprintf("bytes=0-%d", sample-1)}, false, timeout)
	if err != nil {
		return 0, false
	}
	defer st.Close()
	buf := make([]byte, sample)
	n, _ := io.ReadFull(st, buf)
	if n == 0 {
		return 0, false
	}
	d := time.Since(t0)
	if d < 0 {
		d = 0
	}
	return d, true
}

func shortErr(err error) string {
	if err == nil {
		return ""
	}
	var se *StatusError
	if errors.As(err, &se) {
		return fmt.Sprintf("HTTP %d", se.Code)
	}
	s := strings.ReplaceAll(err.Error(), "\n", " ")
	if len(s) > 160 {
		s = s[:160]
	}
	return s
}
