// Package dl 是统一下载引擎（Go 重写版 engine/downloader.py）。
//
// 核心：
//   - Limiter：固定上限的全局连接闸门（并发稳定，不再按 429/吞吐自动调档——那正是速度锯齿的来源）；
//   - netx 的按站上限 + 冷却：某个源 429/503 只退这个源，其余源照跑；
//   - PartsForFile + RunTasks：大文件按大小拆 Range 分片，任务表逐源试错、校验、证书被拆按 sha1 兜底、
//     失败补轮、实时 stats 给 1 秒 ticker 读。
package dl

import (
	"context"
	"sync"
	"time"
)

// 并发 / 分片参数（对齐 PCL 的下载模型）。
const (
	ConnCap = 48 // 全局并发连接上限（固定，不自动调档）

	SplitMin        int64 = 4 << 20 // 小于 4MB 不拆片（PCL SmallFileThreshold）
	SplitTarget     int64 = 8 << 20 // 每个分片的目标大小（PCL TargetSegmentSize）
	SplitMaxParts         = 8       // 单文件并发上限（PCL 单文件连接上限 8）
	OwnHostCap            = 5       // cogcraft.top：nginx limit_conn perip 8，留余量
	BMCLAPIHostCap        = 16      // bmclapi：按 IP 限流（实测并发 32+ 立刻大量 429，16 无错）
	MojangHostCap         = 16      // resources.download.minecraft.net：实测 48 并发被限速，16 更快
	ModrinthHostCap       = 16      // cdn.modrinth.com：用户定下的上限（按 IP 限流，超过反而被压速）
)

// DefaultHostCaps 默认的按站连接上限（键是 host 子串）。
func DefaultHostCaps() map[string]int {
	return map[string]int{
		"cogcraft.top":           OwnHostCap,
		"bmclapi":                BMCLAPIHostCap,
		"download.minecraft.net": MojangHostCap,
		"modrinth.com":           ModrinthHostCap,
	}
}

// Limiter 是固定上限的连接闸门。
//
// 历史教训：以前收到一个 429 就把全局并发砍半、冷却 10 秒再每 2 秒 +2 试探回升，
// 结果一个源被限流会把所有源一起拖慢，日志里就是 5MB/s ↔ 几百KB/s 反复锯齿
// （真机日志：并发 48 → 24 → 32 → 40 → 48，速度 7.6 → 1.06 → 27.8 → 13.3 MB/s）。
// 现在全局并发保持稳定；限流在 netx 里按站冷却 + 换源，不碰这里。
type Limiter struct {
	mu     sync.Mutex
	notify chan struct{}
	limit  int
	active int
	peak   int
	bytes  int64
}

// NewLimiter 建一个固定上限的闸门；limit <= 0 用 ConnCap。
func NewLimiter(limit int) *Limiter {
	if limit <= 0 {
		limit = ConnCap
	}
	return &Limiter{notify: make(chan struct{}), limit: limit}
}

func (l *Limiter) broadcastLocked() {
	close(l.notify)
	l.notify = make(chan struct{})
}

// Acquire 占一个连接坑（active 到 limit 时等；ctx 取消时返回错）。
func (l *Limiter) Acquire(ctx context.Context) error {
	for {
		l.mu.Lock()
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

// Add 记收到的字节（统计用）。
func (l *Limiter) Add(n int) {
	l.mu.Lock()
	l.bytes += int64(n)
	l.mu.Unlock()
}

// LimiterStats 是 limiter 的快照。
type LimiterStats struct {
	Peak   int
	Limit  int
	Active int
	Total  int64
}

func (l *Limiter) Stats() LimiterStats {
	l.mu.Lock()
	defer l.mu.Unlock()
	return LimiterStats{Peak: l.peak, Limit: l.limit, Active: l.active, Total: l.bytes}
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
	if p < 2 {
		p = 2 // 到了拆片阈值就至少两条连接（单条 8MB 连接在限速 CDN 上要等 10 分钟）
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
