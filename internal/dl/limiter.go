// Package dl 是统一下载引擎（Go 重写版 engine/downloader.py + net.AdaptiveLimiter）。
//
// 三件核心：
//   - Limiter：自适应并发闸门 —— 只认 429/503 才退让，吞吐掉不降档（见 limiter.go）；
//   - PartsForFile：大文件按大小拆 Range 分片（大包从一开始就摊到多条连接）；
//   - RunTasks：任务表 {key,dest,size,sha1,urls} → 候选源逐个试、校验、证书被拆按 sha1 兜底、
//     失败补轮、实时 stats 给 1 秒 ticker 读。
package dl

import (
	"context"
	"sync"
	"time"
)

// 并发 / 分片参数（总并发沿用 1.2.45；分片口径改为按文件大小拆，见 PartsForFile）。
const (
	ConnStart = 16
	ConnCap   = 48
	ConnFloor = 6

	SplitMin      int64 = 1 << 20 // 小于 1MB 不拆片
	SplitTarget   int64 = 1 << 20 // 每个分片的目标大小
	SplitMaxParts       = 16      // 单文件上限（1.x 口径；48 总并发 ≈ 3 个大包各摊满）
	OwnHostCap          = 5       // cogcraft.top：nginx limit_conn perip 8，留余量
)

// DefaultHostCaps 默认的按站连接上限。
func DefaultHostCaps() map[string]int {
	return map[string]int{"cogcraft.top": OwnHostCap}
}

// Limiter 自适应并发闸门。
//
// 行为（1.2.44 起的口径，见 docs/plans §二-3）：
//   - 每 window 看一次实测吞吐：只要没到 cap 且在跑活，就往上加 step 条；
//   - 429/503 才有 Backoff：立刻砍半并进冷却期（max(10s, window*5)），
//     冷却期里每窗只加 max(1, step/4) 小步试探；
//   - 吞吐下降不是退让信号（单连接被限速的 CDN 加连接只会更快）。
type Limiter struct {
	mu       sync.Mutex
	notify   chan struct{}
	limit    int
	cap      int
	floor    int
	step     int
	window   time.Duration
	active   int
	peak     int
	inWin    int64
	total    int64
	tunes    int
	coolTill time.Time
	lastBPS  float64
	onTune   func(limit int, bps float64, why string)
	stop     chan struct{}
	done     chan struct{}
	started  bool
	stopped  bool
}

// LimiterOptions 建 Limiter 用；零值取默认。
type LimiterOptions struct {
	Start  int
	Cap    int
	Floor  int
	Step   int
	Window time.Duration
	OnTune func(limit int, bps float64, why string)
}

func NewLimiter(o LimiterOptions) *Limiter {
	if o.Start <= 0 {
		o.Start = ConnStart
	}
	if o.Cap <= 0 {
		o.Cap = ConnCap
	}
	if o.Floor <= 0 {
		o.Floor = ConnFloor
	}
	if o.Step <= 0 {
		o.Step = 8
	}
	if o.Window <= 0 {
		o.Window = 2 * time.Second
	}
	return &Limiter{
		notify: make(chan struct{}),
		limit:  o.Start,
		cap:    o.Cap,
		floor:  o.Floor,
		step:   o.Step,
		window: o.Window,
		onTune: o.OnTune,
		stop:   make(chan struct{}),
		done:   make(chan struct{}),
	}
}

func (l *Limiter) broadcastLocked() {
	close(l.notify)
	l.notify = make(chan struct{})
}

// Start 开调档循环（幂等）。
func (l *Limiter) Start() {
	l.mu.Lock()
	if l.started {
		l.mu.Unlock()
		return
	}
	l.started = true
	l.mu.Unlock()
	go l.tuneLoop()
}

// Stop 停调档循环并唤醒所有等待者（迭代结束或退出时调）。
func (l *Limiter) Stop() {
	l.mu.Lock()
	if l.stopped {
		l.mu.Unlock()
		return
	}
	l.stopped = true
	close(l.stop)
	l.broadcastLocked()
	l.mu.Unlock()
	if l.started {
		<-l.done
	}
}

func (l *Limiter) tuneLoop() {
	defer close(l.done)
	t := time.NewTicker(l.window)
	defer t.Stop()
	for {
		select {
		case <-l.stop:
			return
		case <-t.C:
			l.mu.Lock()
			bytes := l.inWin
			l.inWin = 0
			active := l.active
			limit := l.limit
			bps := float64(bytes) / l.window.Seconds()
			l.lastBPS = bps
			if limit >= l.cap || (bytes == 0 && active == 0) {
				l.mu.Unlock()
				continue
			}
			inc := l.step
			why := "试探加速"
			if time.Now().Before(l.coolTill) {
				inc = l.step / 4
				if inc < 1 {
					inc = 1
				}
				why = "冷却期小步试探"
			}
			nl := limit + inc
			if nl > l.cap {
				nl = l.cap
			}
			cb := l.applyLocked(nl, bps, why)
			l.mu.Unlock()
			if cb != nil {
				cb(nl, bps, why)
			}
		}
	}
}

// applyLocked 改 limit 并返回「调档回调」（调用方必须**在解锁之后**调用它，别在锁里做回调）。
func (l *Limiter) applyLocked(nl int, bps float64, why string) func(int, float64, string) {
	if nl == l.limit {
		return nil
	}
	l.limit = nl
	l.tunes++
	l.broadcastLocked()
	return l.onTune
}

// Backoff 收到 429/503 时调用：立刻砍半 + 进冷却期。
func (l *Limiter) Backoff(why string) {
	l.mu.Lock()
	cool := l.window * 5
	if cool < 10*time.Second {
		cool = 10 * time.Second
	}
	l.coolTill = time.Now().Add(cool)
	nl := l.limit / 2
	if nl < l.floor {
		nl = l.floor
	}
	cb := l.applyLocked(nl, l.lastBPS, "限流退让："+why)
	bps := l.lastBPS
	l.mu.Unlock()
	if cb != nil {
		cb(nl, bps, "限流退让："+why)
	}
}

// Acquire 占一个连接坑（active 到 limit 时等；ctx 取消时返回错）。
func (l *Limiter) Acquire(ctx context.Context) error {
	for {
		l.mu.Lock()
		if l.stopped {
			l.mu.Unlock()
			return context.Canceled
		}
		if l.active < l.limit {
			l.active++
			if l.active > l.peak {
				l.peak = l.active
			}
			l.mu.Unlock()
			return nil
		}
		ch := l.notify
		l.mu.Unlock()
		select {
		case <-ch:
		case <-ctx.Done():
			return ctx.Err()
		}
	}
}

// Release 还坑。
func (l *Limiter) Release() {
	l.mu.Lock()
	if l.active > 0 {
		l.active--
	}
	l.broadcastLocked()
	l.mu.Unlock()
}

// Add 记收到的字节（给窗口吞吐和 rx 总数用）。
func (l *Limiter) Add(n int) {
	l.mu.Lock()
	l.inWin += int64(n)
	l.total += int64(n)
	l.mu.Unlock()
}

// LimiterStats 是 limiter 的快照。
type LimiterStats struct {
	Peak    int
	Limit   int
	Tunes   int
	Active  int
	LastBPS float64
}

func (l *Limiter) Stats() LimiterStats {
	l.mu.Lock()
	defer l.mu.Unlock()
	return LimiterStats{Peak: l.peak, Limit: l.limit, Tunes: l.tunes,
		Active: l.active, LastBPS: l.lastBPS}
}

// PartsForFile 这个大文件拆几片：按文件大小均摊（每片约 SplitTarget），最多 SplitMaxParts 片。
//
// 旧口径按「此刻还剩几个任务」摊（剩 ≥32 个 → 每个文件都只有 1 片），结果是
// 137 个任务在跑的时候，60MB 的 ysm、54MB 的 tacz 等大包从头到尾只占 1 条连接；
// 等小文件跑完、进收尾阶段，整批就在等这几个被按连接限速的包。
// 改为按大小拆之后大包从一开始就摊到多条连接，总连接数仍由 Limiter 闸门封顶。
func PartsForFile(size, splitMin int64) int {
	if size < splitMin {
		return 1
	}
	target := SplitTarget
	if target < splitMin {
		target = splitMin
	}
	p := int((size + target - 1) / target)
	if p < 1 {
		p = 1
	}
	if p > SplitMaxParts {
		p = SplitMaxParts
	}
	return p
}

// RateWindow 是 3 秒滑动窗口的瞬时速率（ticker 显示用）。
type RateWindow struct {
	mu      sync.Mutex
	win     time.Duration
	samples []rateSample
	last    time.Time
	lastV   float64
}

type rateSample struct {
	t time.Time
	v float64
}

func NewRateWindow(win time.Duration) *RateWindow {
	return &RateWindow{win: win}
}

// Rate 喂当前累计值，返回最近窗内的瞬时速率（样本不足时返回 0）。
func (r *RateWindow) Rate(total float64) float64 {
	r.mu.Lock()
	defer r.mu.Unlock()
	now := time.Now()
	r.samples = append(r.samples, rateSample{now, total})
	cut := now.Add(-r.win)
	drop := 0
	for drop < len(r.samples) && r.samples[drop].t.Before(cut) {
		drop++
	}
	if drop > 0 {
		r.samples = r.samples[drop:]
	}
	if len(r.samples) < 2 {
		return 0
	}
	first := r.samples[0]
	dt := now.Sub(first.t)
	if dt < 250*time.Millisecond {
		return 0
	}
	n := len(r.samples)
	dv := r.samples[n-1].v - first.v
	if dv < 0 {
		dv = 0
	}
	r.lastV = dv / dt.Seconds()
	return r.lastV
}
