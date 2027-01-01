package dl

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"cogcraft.top/launcher/internal/netx"
	"cogcraft.top/launcher/internal/timex"
)

// Task 是下载任务表的一项（调用方只需填这些）。
type Task struct {
	Key        string        // 错误/日志里的名字
	Dest       string        // 落盘路径（绝对路径）
	Size       int64         // 期望大小（0 = 未知/空文件）
	SHA1       string        // 期望内容哈希（空 = 不验）
	URLs       []string      // 候选源，按顺序试
	URL        string        // 原始地址（报告用，可空）
	AllowEmpty bool          // 0 字节文件是否合法
	Timeout    time.Duration // 单次 socket 空闲超时，默认 120s
	Retries    int           // 每个源内的总尝试次数，默认 3
}

// Failure 是失败任务的现场（tries 形如 "host: HTTP 404"）。
type Failure struct {
	Key   string
	Dest  string
	URL   string
	Tries []string
}

// Result 是 RunTasks 的汇总。
type Result struct {
	Downloaded  int
	Total       int
	Bytes       int64
	ErrorCount  int
	Errors      []string
	Failures    []Failure
	Stopped     bool
	Insecure    int
	Rounds      int
	FirstFailed int
}

// Stats 是给 1 秒 ticker 读的实时计数（所有方法线程安全）。
type Stats struct {
	mu         sync.Mutex
	done       int
	total      int
	bytes      int64
	totalBytes int64
	rx         int64
	failed     int
	rounds     int
	insecure   int
}

// StatsSnap 是一致性快照。
type StatsSnap struct {
	Done, Total       int
	Bytes, TotalBytes int64
	Rx                int64
	Failed, Rounds    int
	Insecure          int
}

func (s *Stats) Snapshot() StatsSnap {
	s.mu.Lock()
	defer s.mu.Unlock()
	return StatsSnap{Done: s.done, Total: s.total, Bytes: s.bytes, TotalBytes: s.totalBytes,
		Rx: s.rx, Failed: s.failed, Rounds: s.rounds, Insecure: s.insecure}
}

func (s *Stats) AddRx(n int) {
	s.mu.Lock()
	s.rx += int64(n)
	s.mu.Unlock()
}

// AddInsecure 记为「免证书校验重下成功过」的对象数。
func (s *Stats) AddInsecure() {
	s.mu.Lock()
	s.insecure++
	s.mu.Unlock()
}

// Reset 把 counters 清零并把 total 设成 n（空批次也要让 ticker 看到数字）。
func (s *Stats) Reset(done, total int) {
	s.mu.Lock()
	s.done, s.total = done, total
	s.bytes, s.totalBytes, s.rx = 0, 0, 0
	s.failed, s.rounds, s.insecure = 0, 0, 0
	s.mu.Unlock()
}

// Options 是 RunTasks 的可选项。
type Options struct {
	Workers     int
	Stats       *Stats // nil = 内部临时建一个
	ShouldStop  func() bool
	OnDone      func(done, total int, bytes, totalBytes int64)
	Logf        func(tag, format string, args ...any)
	ExtraRounds int
	RoundPause  time.Duration
	HostCaps    map[string]int // nil = 默认（cogcraft.top ≤5 / bmclapi ≤16 / mojang ≤24）
	SplitMin    int64          // 0 = 4MB
}

func (o *Options) log(tag, format string, args ...any) {
	if o.Logf != nil {
		o.Logf(tag, format, args...)
	}
}

type taskResult struct {
	status string // "ok" | "fail" | "stop"
	tries  []string
}

// RunTasks 跑一批下载任务（统一下载引擎入口）。
func RunTasks(ctx context.Context, tasks []Task, o Options) Result {
	if o.Workers <= 0 {
		o.Workers = 32
	}
	st := o.Stats
	if st == nil {
		st = &Stats{}
	}
	totalBytes := int64(0)
	for i := range tasks {
		totalBytes += tasks[i].Size
	}
	st.mu.Lock()
	st.done, st.total, st.bytes, st.totalBytes, st.rx = 0, len(tasks), 0, totalBytes, 0
	st.failed, st.rounds, st.insecure = 0, 0, 0
	st.mu.Unlock()
	res := Result{Total: len(tasks)}
	if len(tasks) == 0 {
		return res
	}
	splitMin := o.SplitMin
	if splitMin <= 0 {
		splitMin = SplitMin
	}
	stopRequested := func() bool {
		if ctx.Err() != nil {
			return true
		}
		if o.ShouldStop != nil && o.ShouldStop() {
			return true
		}
		return false
	}

	// 全局并发固定 ConnCap，不再自适应砍半（一个源的 429 会把所有源一起拖慢，
	// 真机日志里就是 5MB/s ↔ 几百 KB/s 反复锯齿）。限流由 netx 按站冷却 + 换源处理。
	lim := NewLimiter(ConnCap)
	netx.SetGate(lim)
	if o.HostCaps != nil {
		netx.SetHostCaps(o.HostCaps)
	} else {
		netx.SetHostCaps(DefaultHostCaps())
	}
	defer func() {
		netx.SetGate(nil)
		netx.SetHostCaps(nil)
		s := lim.Stats()
		o.log("speed", "下载结束：并发峰值 %d，上限 %d，共 %d 字节", s.Peak, s.Limit, s.Total)
	}()

	fetch := func(u string, t *Task, parts int, insecure bool) error {
		size := t.Size
		to := t.Timeout
		if to <= 0 {
			to = 120 * time.Second
		}
		r := t.Retries
		if r <= 0 {
			r = 3
		}
		onChunk := func(n int) {
			lim.Add(n)
			st.AddRx(n)
		}
		if parts > 1 && size > 0 && netx.SupportsRanges(ctx, u) {
			_, err := netx.DownloadRanges(ctx, u, t.Dest, size, parts, netx.RangeOpts{
				Timeout: to, Insecure: insecure, OnChunk: onChunk})
			if err == nil {
				return nil
			}
			if netx.IsRateLimited(err) || netx.Permanent(err) {
				// 这个源被限流/内容永久不可用：直接交给上层换下一个候选源，
				// 别在同一个源上再试一遍单线程。
				return err
			}
			o.log("split", "%s 分块失败回退单线程：%v", t.Key, err)
		}
		_, err := netx.DownloadTo(ctx, u, t.Dest, netx.DownloadOpts{
			Timeout: to, Retries: r, OnChunk: onChunk,
			AllowEmpty: t.AllowEmpty || size == 0, Insecure: insecure,
			ExpectSize: size})
		return err
	}

	work := func(t *Task) taskResult {
		if stopRequested() {
			return taskResult{status: "stop"}
		}
		if err := os.MkdirAll(filepath.Dir(t.Dest), 0o755); err != nil {
			return taskResult{status: "fail", tries: []string{"建目录失败: " + err.Error()}}
		}
		sha := t.SHA1
		allowEmpty := t.AllowEmpty || t.Size == 0
		parts := PartsForFile(t.Size, splitMin)
		var tries []string
		certBlocked := false
		for attempt := 0; ; attempt++ {
			for _, u := range pickCandidates(t.URLs) {
				if stopRequested() {
					return taskResult{status: "stop"}
				}
				err := fetch(u, t, parts, false)
				if err == nil {
					err = verifyFile(t.Dest, t.Size, sha, allowEmpty)
				}
				if err == nil {
					markDone(st, o, t, false, lim)
					return taskResult{status: "ok"}
				}
				if netx.IsCertErr(err) {
					certBlocked = true
				}
				tries = append(tries, shortTry(u, err))
			}
			// 候选源全挂了，但至少一个只是「限流冷却中」：等最短的那个冷却完再试一轮，
			// 别因为一秒钟的冷却把整批任务判失败（资源步 3900 个对象全是同一批源）。
			if attempt >= 2 {
				break
			}
			wait := rateLimitWait(t.URLs)
			if wait <= 0 || wait > 5*time.Second {
				break
			}
			if err := timex.Sleep(ctx, wait); err != nil {
				return taskResult{status: "stop"}
			}
		}
		if certBlocked && sha != "" {
			for _, u := range t.URLs {
				err := fetch(u, t, 1, true)
				if err == nil {
					err = verifyFile(t.Dest, t.Size, sha, allowEmpty)
				}
				if err == nil {
					markDone(st, o, t, true, lim)
					return taskResult{status: "ok"}
				}
				tries = append(tries, fmt.Sprintf("%s(免验证): %s", hostOfURL(u), shortErrText(err)))
			}
		}
		return taskResult{status: "fail", tries: tries}
	}

	runRound := func(idxs []int) []taskResult {
		st.mu.Lock()
		st.rounds++
		st.mu.Unlock()
		outs := make([]taskResult, len(idxs))
		sem := make(chan struct{}, o.Workers)
		var wg sync.WaitGroup
		for i, idx := range idxs {
			wg.Add(1)
			go func(i, idx int) {
				defer wg.Done()
				sem <- struct{}{}
				defer func() { <-sem }()
				defer func() { // panic 不能带走整个进程
					if rec := recover(); rec != nil {
						outs[i] = taskResult{status: "fail", tries: []string{fmt.Sprintf("内部错误: %v", rec)}}
					}
				}()
				outs[i] = work(&tasks[idx])
			}(i, idx)
		}
		wg.Wait()
		return outs
	}

	// 第一轮
	idxs := make([]int, len(tasks))
	for i := range idxs {
		idxs[i] = i
	}
	outs := runRound(idxs)
	var failedIdx []int
	var failedRes []taskResult
	stopped := false
	for i, r := range outs {
		switch r.status {
		case "fail":
			failedIdx = append(failedIdx, i)
			failedRes = append(failedRes, r)
		case "stop":
			stopped = true
		}
	}
	firstFailed := len(failedIdx)
	// 补轮
	for round := 0; round < o.ExtraRounds; round++ {
		if stopped || len(failedIdx) == 0 {
			break
		}
		st.mu.Lock()
		st.failed = len(failedIdx)
		st.mu.Unlock()
		if o.RoundPause > 0 {
			if err := timex.Sleep(ctx, o.RoundPause); err != nil {
				stopped = true
				break
			}
		}
		outs = runRound(failedIdx)
		var nfIdx []int
		var nfRes []taskResult
		for i, r := range outs {
			switch r.status {
			case "fail":
				nfIdx = append(nfIdx, failedIdx[i])
				nfRes = append(nfRes, r)
			case "stop":
				stopped = true
			}
		}
		failedIdx, failedRes = nfIdx, nfRes
	}

	st.mu.Lock()
	st.failed = len(failedIdx)
	snap := StatsSnap{Done: st.done, Total: st.total, Bytes: st.bytes, TotalBytes: st.totalBytes,
		Rx: st.rx, Failed: st.failed, Rounds: st.rounds, Insecure: st.insecure}
	st.mu.Unlock()
	fails := make([]Failure, 0, len(failedIdx))
	errs := make([]string, 0, len(failedIdx))
	for i, idx := range failedIdx {
		t := &tasks[idx]
		url := t.URL
		if url == "" && len(t.URLs) > 0 {
			url = t.URLs[0]
		}
		f := Failure{Key: t.Key, Dest: t.Dest, URL: url, Tries: failedRes[i].tries}
		fails = append(fails, f)
		last := "下载失败"
		if n := len(f.Tries); n > 0 {
			last = f.Tries[n-1]
		}
		errs = append(errs, fmt.Sprintf("%s: %s", f.Key, last))
	}
	res.Downloaded = snap.Done
	res.Bytes = snap.Bytes
	res.ErrorCount = len(fails)
	res.Errors = errs
	res.Failures = fails
	res.Stopped = stopped || ctx.Err() != nil
	res.Insecure = snap.Insecure
	res.Rounds = snap.Rounds
	res.FirstFailed = firstFailed
	return res
}

func markDone(st *Stats, o Options, t *Task, insecure bool, lim *Limiter) {
	size := t.Size
	if size == 0 {
		if fi, err := os.Stat(t.Dest); err == nil {
			size = fi.Size()
		}
	}
	st.mu.Lock()
	st.done++
	st.bytes += size
	if insecure {
		st.insecure++
	}
	cb := o.OnDone
	done, total, bytes, tb := st.done, st.total, st.bytes, st.totalBytes
	st.mu.Unlock()
	if cb != nil {
		cb(done, total, bytes, tb)
	}
}

func verifyFile(dest string, size int64, sha1 string, allowEmpty bool) error {
	fi, err := os.Stat(dest)
	if err != nil {
		return &netx.BadContentError{Msg: "下载后文件不存在"}
	}
	got := fi.Size()
	if size > 0 && got != size {
		return &netx.BadContentError{Msg: fmt.Sprintf("大小不符：期望 %d 实得 %d", size, got)}
	}
	if got == 0 && !allowEmpty {
		return &netx.BadContentError{Msg: "收到 0 字节"}
	}
	if sha1 != "" {
		h, err := netx.Sha1File(dest)
		if err != nil {
			return err
		}
		if !strings.EqualFold(h, sha1) {
			_ = os.Remove(dest)
			return &netx.BadContentError{Msg: fmt.Sprintf("sha1 不符：期望 %s… 实得 %s…", prefix(sha1, 12), prefix(h, 12))}
		}
	}
	return nil
}

func prefix(s string, n int) string {
	if len(s) > n {
		return s[:n]
	}
	return s
}

func hostOfURL(u string) string {
	s := u
	if i := strings.Index(s, "://"); i >= 0 {
		s = s[i+3:]
	}
	if i := strings.Index(s, "/"); i >= 0 {
		s = s[:i]
	}
	return s
}

func shortErrText(err error) string {
	if err == nil {
		return ""
	}
	var se *netx.StatusError
	if errors.As(err, &se) {
		return fmt.Sprintf("HTTP %d", se.Code)
	}
	if netx.IsCertErr(err) {
		return "证书校验失败（本机有软件在解密 HTTPS）"
	}
	s := err.Error()
	if len(s) > 120 {
		s = s[:120]
	}
	return s
}

func shortTry(u string, err error) string {
	return hostOfURL(u) + ": " + shortErrText(err)
}

// pickCandidates 把此刻已经堵住的源（限流冷却中 / 按站并发已满）挪到候选列表末尾，
// 让新任务先去还有余量的镜像 —— 否则 48 个 worker 全排在 bmclapi 的 sem 上干等，
// official 那边空着也不去。
func pickCandidates(list []string) []string {
	if len(list) <= 1 {
		return list
	}
	free := make([]string, 0, len(list))
	busy := make([]string, 0, len(list))
	for _, u := range list {
		if netx.HostBusy(u) {
			busy = append(busy, u)
		} else {
			free = append(free, u)
		}
	}
	if len(free) == 0 {
		return list
	}
	return append(free, busy...)
}

// rateLimitWait 候选源里仍在限流冷却的最短剩余时间；没有任何源在冷却返回 0。
func rateLimitWait(urls []string) time.Duration {
	var min time.Duration
	for _, u := range urls {
		d := netx.URLCooldown(u)
		if d > 0 && (min == 0 || d < min) {
			min = d
		}
	}
	return min
}
