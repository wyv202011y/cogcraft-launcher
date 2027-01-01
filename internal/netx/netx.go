// Package netx 是启动器所有网络访问的入口（Go 重写版 net.py）。
//
// 架构铁律（docs/plans/2027-01-01-go-rewrite-plan.md §九）：
//   - 所有请求都带 context 与「每次读到数据就重置」的空闲超时，任何阻塞都能被打断；
//   - 并发闸门（AdaptiveLimiter，由 internal/dl 实现）+ 按 host 连接上限都在这里的出口统一占坑；
//   - 404/410/401 之类永久错误立刻放弃重试，429/503 退避并通知闸门退让；
//   - 证书校验失败（本机 HTTPS 被拆）永远不当成可重试，只有调用方拿着 sha1 才允许免验证重下。
package netx

import (
	"context"
	"crypto/sha1"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"math/rand/v2"
	"net"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"cogcraft.top/launcher/internal/timex"
)

const (
	UA = "cogcraft-launcher/2.0"

	LANHost       = "192.168.3.40"
	LANSitePort   = 25585 // 家里 nginx 静态站：清单 / 启动器元数据 / 客户端文件
	LANAuthPort   = 8899  // 认证服生产形态：合流在 modadmin 里，挂在 /auth 前缀下
	LANTimeout    = 4 * time.Second
	MirrorTimeout = 6 * time.Second

	maxGetBytes = 32 << 20 // get_bytes 读小文件的上限，防被灌爆
)

// SiteMirrorBases 是自家站的国内直连镜像（吉林 25585），内容由 HK2 每 5 分钟同步。
var SiteMirrorBases = []string{"http://123.172.175.222:25585"}

var siteHosts = map[string]bool{"cogcraft.top": true, "www.cogcraft.top": true}
var loopback = map[string]bool{"127.0.0.1": true, "localhost": true, "::1": true}

// ── 闸门与按站上限 ──

// Gate 就是 dl.Limiter 满足的接口（放在这里是为了 netx 不反向依赖 dl）。
type Gate interface {
	Acquire(ctx context.Context) error
	Release()
}

var (
	gateMu   sync.Mutex
	curGate  Gate
	hostSems map[string]chan struct{}
	hostCool map[string]time.Time
)

// SetGate 装/卸本轮连接闸门（nil = 不限并发）。
func SetGate(g Gate) {
	gateMu.Lock()
	curGate = g
	gateMu.Unlock()
}

// SetHostCaps 按 host 子串给并发连接数封顶。自家站 nginx 有 limit_conn perip 8，
// 一口气 16 条 Range 分片会直接 429 —— 这种按 IP 的硬上限全局闸门管不了，单列一张表。
// 同时清空按站冷却（新一轮下载从干净状态开始）。
func SetHostCaps(caps map[string]int) {
	m := map[string]chan struct{}{}
	for k, v := range caps {
		if v > 0 {
			m[strings.ToLower(k)] = make(chan struct{}, v)
		}
	}
	gateMu.Lock()
	hostSems = m
	hostCool = map[string]time.Time{}
	gateMu.Unlock()
}

func getGate() Gate {
	gateMu.Lock()
	defer gateMu.Unlock()
	return curGate
}

// hostKeyLocked 按「站点上限表的键」归组主机（bmclapi2/bmclapi 共享同一个冷却）。
func hostKeyLocked(host string) string {
	h := strings.ToLower(host)
	for k := range hostSems {
		if strings.Contains(h, k) {
			return k
		}
	}
	return h
}

func hostSem(host string) chan struct{} {
	gateMu.Lock()
	defer gateMu.Unlock()
	if len(hostSems) == 0 || host == "" {
		return nil
	}
	h := strings.ToLower(host)
	for k, s := range hostSems {
		if strings.Contains(h, k) {
			return s
		}
	}
	return nil
}

// RateLimitedError 表示这个源正在冷却（刚吃过 429/503），本次请求根本没发出去。
// 调用方应当换下一个候选源，而不是在原地睡等。
type RateLimitedError struct {
	Host       string
	RetryAfter time.Duration
}

func (e *RateLimitedError) Error() string {
	return fmt.Sprintf("源 %s 被限流，冷却中（%.1fs）", e.Host, e.RetryAfter.Seconds())
}

// IsRateLimited 判断是不是「源被限流」（收到 429/503 或正处在冷却期）。
func IsRateLimited(err error) bool {
	if err == nil {
		return false
	}
	var se *StatusError
	if errors.As(err, &se) && (se.Code == 429 || se.Code == 503) {
		return true
	}
	var rl *RateLimitedError
	return errors.As(err, &rl)
}

// noteHostLimited 记下某个源进入冷却：优先按 Retry-After，否则 0.9~1.8s 随机。
// 只缩这个源，不砍全局并发 —— 全局砍半/慢步回升正是「5MB/s ↔ 几百KB/s」锯齿的来源。
func noteHostLimited(host, retryAfter string) {
	d := 900*time.Millisecond + time.Duration(rand.IntN(900))*time.Millisecond
	if s := strings.TrimSpace(retryAfter); s != "" {
		if f, err := strconv.ParseFloat(s, 64); err == nil && f > 0 {
			d = time.Duration(f * float64(time.Second))
			if d > 30*time.Second {
				d = 30 * time.Second
			}
		}
	}
	gateMu.Lock()
	if hostSems == nil {
		hostCool = map[string]time.Time{}
	}
	key := hostKeyLocked(host)
	until := time.Now().Add(d)
	if cur, ok := hostCool[key]; !ok || until.After(cur) {
		hostCool[key] = until
	}
	gateMu.Unlock()
}

// HostCooldown 这个源还要冷却多久（0 = 可用）。
func HostCooldown(host string) time.Duration {
	gateMu.Lock()
	defer gateMu.Unlock()
	if len(hostCool) == 0 {
		return 0
	}
	key := hostKeyLocked(host)
	until, ok := hostCool[key]
	if !ok {
		return 0
	}
	d := until.Sub(time.Now())
	if d < 0 {
		return 0
	}
	return d
}

// HostBusy 这个候选源此刻接不了新连接：正在限流冷却，或者按站并发已占满。
// 下载引擎用它把「已经堵住的源」排到候选列表末尾，先去用还有余量的镜像。
func HostBusy(raw string) bool {
	host := hostOf(raw)
	if host == "" {
		return false
	}
	if HostCooldown(host) > 0 {
		return true
	}
	sem := hostSem(host)
	if sem == nil {
		return false
	}
	return len(sem) >= cap(sem)
}

// URLCooldown 这个 URL 所属的源还要冷却多久（0 = 可用）。
func URLCooldown(raw string) time.Duration { return HostCooldown(hostOf(raw)) }

// acquire 占一个连接坑：先查该源是否在冷却，再过按站上限，最后过全局闸门。
// 等按站名额时每 150ms 查一次冷却：源中途被限流就立刻放弃，让调用方换下一个源。
func acquire(ctx context.Context, host string) (func(), error) {
	if cd := HostCooldown(host); cd > 0 {
		return nil, &RateLimitedError{Host: host, RetryAfter: cd}
	}
	sem := hostSem(host)
	if sem != nil {
		t := time.NewTicker(150 * time.Millisecond)
		waiting := true
		for waiting {
			select {
			case sem <- struct{}{}:
				waiting = false
			case <-ctx.Done():
				t.Stop()
				return nil, ctx.Err()
			case <-t.C:
				if cd := HostCooldown(host); cd > 0 {
					t.Stop()
					return nil, &RateLimitedError{Host: host, RetryAfter: cd}
				}
			}
		}
		t.Stop()
		if cd := HostCooldown(host); cd > 0 {
			<-sem
			return nil, &RateLimitedError{Host: host, RetryAfter: cd}
		}
	}
	g := getGate()
	if g != nil {
		if err := g.Acquire(ctx); err != nil {
			if sem != nil {
				<-sem
			}
			return nil, err
		}
	}
	return func() {
		if g != nil {
			g.Release()
		}
		if sem != nil {
			<-sem
		}
	}, nil
}

// ── HTTP 客户端 ──

var (
	clientOnce sync.Once
	httpPlain  *http.Client
	httpInsec  *http.Client
)

// dialIPv4First 与 1.x 的 prefer_ipv4() 对齐：先试 IPv4，只有 IPv4 不可用才回落 IPv6。
//
// Go 的 net.Dialer 按 RFC 6724 排地址，双栈主机在 IPv6 能建成连接时会走 IPv6
// （Happy Eyeballs 300ms 内建成就不再试 v4）。国内家宽的 IPv6 到 Fastly / Cloudflare
// 常常只有几 KB/s（日志里 cdn.modrinth.com 5~17KB/s、maven.ftb.dev 4~38KB/s，
// 纯 v4 的 cogcraft.top / forgecdn 快一个量级），1.x 把 getaddrinfo 里的 IPv4 排到
// 前面绕开了它；Go 侧不重排就会退化成走坏掉的 IPv6。
func dialIPv4First() func(ctx context.Context, network, addr string) (net.Conn, error) {
	d := &net.Dialer{Timeout: 10 * time.Second, KeepAlive: 30 * time.Second}
	return func(ctx context.Context, network, addr string) (net.Conn, error) {
		if network == "tcp" || network == "tcp4" {
			if c, err := d.DialContext(ctx, "tcp4", addr); err == nil {
				return c, nil
			} else if ctx.Err() != nil {
				return nil, ctx.Err()
			}
		}
		return d.DialContext(ctx, network, addr)
	}
}

func newTransport(insecure bool) *http.Transport {
	t := &http.Transport{
		Proxy:                 http.ProxyFromEnvironment,
		DialContext:           dialIPv4First(),
		MaxIdleConns:          200,
		MaxIdleConnsPerHost:   64, // 最多 48 条同站并发 + probe/重试，留余量免得反复握手
		IdleConnTimeout:       60 * time.Second,
		TLSHandshakeTimeout:   10 * time.Second,
		ExpectContinueTimeout: time.Second,
		DisableCompression:    true,
		ForceAttemptHTTP2:     false,
	}
	if insecure {
		t.TLSClientConfig = &tls.Config{InsecureSkipVerify: true} //nolint:gosec // 仅在调用方持有 sha1 时用，见包注释
	}
	return t
}

func clientFor(insecure bool) *http.Client {
	clientOnce.Do(func() {
		httpPlain = &http.Client{Transport: newTransport(false), CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		}}
		httpInsec = &http.Client{Transport: newTransport(true), CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		}}
	})
	if insecure {
		return httpInsec
	}
	return httpPlain
}

// ── 错误类型与判断 ──

// StatusError 是对端回了非 2xx。
type StatusError struct {
	URL    string
	Code   int
	Header http.Header
}

func (e *StatusError) Error() string { return fmt.Sprintf("HTTP %d %s", e.Code, e.URL) }

// BadContentError 是「拿到的东西不对」（0 字节 / 大小不符 / sha1 不符）：.part 不可续，必须清掉重下。
type BadContentError struct{ Msg string }

func (e *BadContentError) Error() string { return e.Msg }

// IsBadContent 判断是不是内容错误。
func IsBadContent(err error) bool {
	var b *BadContentError
	return errors.As(err, &b)
}

// IsCertErr 判断是不是证书校验失败（本机 HTTPS 被拆的典型症状）。
func IsCertErr(err error) bool {
	if err == nil {
		return false
	}
	var ce *tls.CertificateVerificationError
	if errors.As(err, &ce) {
		return true
	}
	var ua x509.UnknownAuthorityError
	if errors.As(err, &ua) {
		return true
	}
	var hn x509.HostnameError
	if errors.As(err, &hn) {
		return true
	}
	var ci x509.CertificateInvalidError
	if errors.As(err, &ci) {
		return true
	}
	s := err.Error()
	return strings.Contains(s, "CERTIFICATE_VERIFY_FAILED") ||
		strings.Contains(s, "certificate verify failed") ||
		strings.Contains(s, "x509:")
}

// ConnDown 判断是不是「压根没连上」（拒绝连接 / DNS 失败 / 路由不可达）——
// 只有这种情况值得换内网地址再试一次。
func ConnDown(err error) bool {
	if err == nil {
		return false
	}
	var se *StatusError
	if errors.As(err, &se) {
		return false // 对面回话了，只是状态码不对
	}
	var dns *net.DNSError
	if errors.As(err, &dns) {
		return true
	}
	if errors.Is(err, syscall.ECONNREFUSED) || errors.Is(err, syscall.ENETUNREACH) ||
		errors.Is(err, syscall.EHOSTUNREACH) || errors.Is(err, syscall.ECONNRESET) {
		return true
	}
	return false
}

// Permanent 判断这个错误重试有没有意义（True = 重试也白搭）。
func Permanent(err error) bool {
	if err == nil {
		return false
	}
	var se *StatusError
	if errors.As(err, &se) {
		return se.Code != 408 && se.Code != 429 && se.Code >= 400 && se.Code < 500
	}
	if IsCertErr(err) {
		return true
	}
	if ConnDown(err) {
		return true
	}
	var ae *url.Error
	if errors.As(err, &ae) && ae.Err != nil {
		return Permanent(ae.Err)
	}
	// 其它 TLS 协议错误（非证书、非 EOF/超时）按永久处理，与 1.x 的 ssl.SSLError 语义一致
	var re tls.RecordHeaderError
	if errors.As(err, &re) {
		return true
	}
	return false
}

// RetryAfter 读 429/503 的 Retry-After（秒）。
func RetryAfter(err error) (time.Duration, bool) {
	var se *StatusError
	if !errors.As(err, &se) || se.Header == nil {
		return 0, false
	}
	v := se.Header.Get("Retry-After")
	if v == "" {
		return 0, false
	}
	f, e := strconv.ParseFloat(strings.TrimSpace(v), 64)
	if e != nil || f < 0 {
		return 0, false
	}
	return time.Duration(f * float64(time.Second)), true
}

// SleepBeforeRetry 退避 + 抖动（批量客户端同时被限流时别一起撞；可被 ctx 打断）。
func SleepBeforeRetry(ctx context.Context, i int, err error, base time.Duration) error {
	wait, ok := RetryAfter(err)
	if !ok {
		wait = time.Duration(float64(base) * float64(i+1) * (1 + rand.Float64()*0.6))
	}
	if wait > 30*time.Second {
		wait = 30 * time.Second
	}
	return timex.Sleep(ctx, wait)
}

// ── URL 工具 ──

// NormalizeURL 补 scheme、去空格。
func NormalizeURL(raw string) string {
	s := strings.TrimSpace(raw)
	if s == "" {
		return s
	}
	if strings.HasPrefix(s, "//") {
		return "https:" + s
	}
	if !strings.Contains(s, "://") {
		return "https://" + s
	}
	return s
}

func hostOf(raw string) string {
	u, err := url.Parse(NormalizeURL(raw))
	if err != nil {
		return ""
	}
	return u.Hostname()
}

// ── 流式请求（带空闲超时、手动重定向）──

// Stream 是一条已经拿到响应头的连接；读完必须 Close（会释放闸门坑）。
type Stream struct {
	Resp    *http.Response
	body    io.ReadCloser
	cancel  context.CancelFunc
	timer   *time.Timer
	timeout time.Duration
	release func()
	once    sync.Once
}

func (s *Stream) Read(p []byte) (int, error) {
	n, err := s.body.Read(p)
	if n > 0 && s.timer != nil {
		s.timer.Reset(s.timeout)
	}
	return n, err
}

func (s *Stream) Close() {
	s.once.Do(func() {
		if s.timer != nil {
			s.timer.Stop()
		}
		if s.body != nil {
			_ = s.body.Close()
		}
		if s.cancel != nil {
			s.cancel()
		}
		if s.release != nil {
			s.release()
		}
	})
}

// OpenStream 发 GET（或 method）并返回响应流。3xx 手动跟（最多 5 跳，保留 Range 等头）；
// 4xx/5xx 直接返回 *StatusError（429/503 会顺手通知闸门退让）。
//
// timeout 的语义 = socket 空闲超时：发请求前计时，每读到数据就重置；超时即取消请求。
func OpenStream(ctx context.Context, method, rawurl string, headers map[string]string,
	insecure bool, timeout time.Duration) (*Stream, error) {
	if timeout <= 0 {
		timeout = 60 * time.Second
	}
	cur := NormalizeURL(rawurl)
	cli := clientFor(insecure)
	for hop := 0; hop < 5; hop++ {
		rel, err := acquire(ctx, hostOf(cur))
		if err != nil {
			return nil, err
		}
		reqCtx, cancel := context.WithCancel(ctx)
		timer := time.AfterFunc(timeout, cancel)
		req, err := http.NewRequestWithContext(reqCtx, method, cur, nil)
		if err != nil {
			timer.Stop()
			cancel()
			rel()
			return nil, err
		}
		req.Header.Set("User-Agent", UA)
		req.Header.Set("Accept", "*/*")
		req.Header.Set("Accept-Encoding", "identity")
		for k, v := range headers {
			req.Header.Set(k, v)
		}
		resp, err := cli.Do(req)
		if err != nil {
			timer.Stop()
			cancel()
			rel()
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			return nil, err
		}
		// 重定向：跟下一跳（关卡释放，下一跳重新占）
		if resp.StatusCode >= 300 && resp.StatusCode < 400 && resp.Header.Get("Location") != "" {
			loc := resp.Header.Get("Location")
			_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4096))
			_ = resp.Body.Close()
			timer.Stop()
			cancel()
			rel()
			base, e1 := url.Parse(cur)
			ref, e2 := url.Parse(loc)
			if e1 != nil || e2 != nil {
				return nil, fmt.Errorf("重定向地址解析失败: %s", loc)
			}
			cur = base.ResolveReference(ref).String()
			continue
		}
		if resp.StatusCode >= 400 {
			if resp.StatusCode == 429 || resp.StatusCode == 503 {
				noteHostLimited(hostOf(cur), resp.Header.Get("Retry-After"))
			}
			_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4096))
			hdr := resp.Header.Clone()
			_ = resp.Body.Close()
			timer.Stop()
			cancel()
			rel()
			return nil, &StatusError{URL: cur, Code: resp.StatusCode, Header: hdr}
		}
		return &Stream{Resp: resp, body: resp.Body, cancel: cancel, timer: timer,
			timeout: timeout, release: rel}, nil
	}
	return nil, errors.New("重定向次数过多")
}

// Sha1File 算文件 sha1（清单钉内容用的就是 sha1）。
func Sha1File(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha1.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

// Sha1Bytes 算字节串 sha1。
func Sha1Bytes(b []byte) string {
	h := sha1.Sum(b)
	return hex.EncodeToString(h[:])
}

// minDur 取较小的时长。
func minDur(a, b time.Duration) time.Duration {
	if a < b {
		return a
	}
	return b
}
