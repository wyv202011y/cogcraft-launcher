// Package logging 是启动器唯一的日志出口（架构铁律 §七 / §九）。
//
// 三条硬要求：
//   - 不阻塞调用方：写日志只是往有界 chan 塞一条，满了丢弃并计数，绝不等待磁盘；
//   - 会轮转：单文件到 MaxSize 就改名归档，只留最近 Keep 个；
//   - 写盘前脱敏：走 internal/redact，凭据不出现在 launcher.log 里。
package logging

import (
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"cogcraft.top/launcher/internal/redact"
)

type Level int

const (
	Debug Level = iota
	Info
	Warn
	Error
)

func (lv Level) String() string {
	switch lv {
	case Debug:
		return "DEBUG"
	case Info:
		return "INFO"
	case Warn:
		return "WARN"
	case Error:
		return "ERROR"
	}
	return "?"
}

// Options 初始化参数；零值字段用下面的默认值。
type Options struct {
	Dir      string // 日志目录；空 = 不落盘（只保留内存/控制台）
	FileName string // 默认 launcher.log
	MaxSize  int64  // 单文件上限，默认 5MB
	Keep     int    // 保留几个归档，默认 10
	Console  bool   // 同时打到 stderr（开发用）
	Queue    int    // 异步队列长度，默认 4096
	Mask     func(string) string
}

type entry struct {
	t     time.Time
	lvl   Level
	tag   string
	msg   string
}

type Logger struct {
	opt   Options
	path  string
	ch    chan entry
	stop  chan struct{}
	done  chan struct{}
	wg    sync.WaitGroup
	once  sync.Once
	closd atomic.Bool
	drop  atomic.Int64

	f    *os.File
	size int64
}

// Init 初始化全局 logger，返回一个 error 仅作为提示（打不开文件时降级为不落盘）。
func Init(opt Options) error {
	if opt.FileName == "" {
		opt.FileName = "launcher.log"
	}
	if opt.MaxSize <= 0 {
		opt.MaxSize = 5 << 20
	}
	if opt.Keep <= 0 {
		opt.Keep = 10
	}
	if opt.Queue <= 0 {
		opt.Queue = 4096
	}
	if opt.Mask == nil {
		opt.Mask = redact.Text
	}
	l := &Logger{
		opt:  opt,
		ch:   make(chan entry, opt.Queue),
		stop: make(chan struct{}),
		done: make(chan struct{}),
	}
	var err error
	if opt.Dir != "" {
		l.path = filepath.Join(opt.Dir, opt.FileName)
		err = l.openLocked()
	}
	std.Store(l)
	l.wg.Add(1)
	go l.loop()
	Infof("log", "日志启动 %s（上限 %dKB，保留 %d 个）", l.path, opt.MaxSize>>10, opt.Keep)
	return err
}

var std atomic.Pointer[Logger]

func get() *Logger { return std.Load() }

// Close 停止接收新日志，尽量在 timeout 内写完剩下的（最多等 timeout）。
func Close(timeout time.Duration) {
	l := get()
	if l == nil {
		return
	}
	l.closd.Store(true)
	l.once.Do(func() { close(l.stop) })
	select {
	case <-l.done:
	case <-time.NewTimer(timeout).C:
	}
}

func Debugf(tag, format string, args ...any) { logf(Debug, tag, format, args...) }
func Infof(tag, format string, args ...any)  { logf(Info, tag, format, args...) }
func Warnf(tag, format string, args ...any)  { logf(Warn, tag, format, args...) }
func Errorf(tag, format string, args ...any) { logf(Error, tag, format, args...) }

func logf(lv Level, tag, format string, args ...any) {
	l := get()
	if l == nil {
		return
	}
	if l.closd.Load() {
		return
	}
	msg := format
	if len(args) > 0 {
		msg = fmt.Sprintf(format, args...)
	}
	e := entry{t: time.Now(), lvl: lv, tag: tag, msg: msg}
	select {
	case l.ch <- e:
	default:
		l.drop.Add(1)
	}
}

// Tail 取当前日志文件末尾 maxBytes 字节（上报/导出用）。
func Tail(maxBytes int64) []byte {
	l := get()
	if l == nil || l.path == "" {
		return nil
	}
	f, err := os.Open(l.path)
	if err != nil {
		return nil
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil {
		return nil
	}
	off := st.Size() - maxBytes
	if off < 0 {
		off = 0
	}
	buf := make([]byte, st.Size()-off)
	if _, err := f.ReadAt(buf, off); err != nil {
		return buf
	}
	return buf
}

// Path 当前日志文件路径（未落盘时为空）。
func Path() string {
	if l := get(); l != nil {
		return l.path
	}
	return ""
}

// ── 内部实现 ──

func (l *Logger) openLocked() error {
	if err := os.MkdirAll(l.opt.Dir, 0o755); err != nil {
		return err
	}
	f, err := os.OpenFile(l.path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
	if err != nil {
		return err
	}
	st, err := f.Stat()
	if err != nil {
		f.Close()
		return err
	}
	l.f = f
	l.size = st.Size()
	// 接着上次继续写；已经超限就转走（启动时查一次）
	if l.size >= l.opt.MaxSize {
		l.rotate(time.Now())
	}
	return nil
}

func (l *Logger) loop() {
	defer l.wg.Done()
	tick := time.NewTicker(time.Second)
	defer tick.Stop()
	for {
		select {
		case e := <-l.ch:
			l.write(e)
		case <-tick.C:
			if n := l.drop.Swap(0); n > 0 {
				l.raw(fmt.Sprintf("%s [WARN] [log] 日志队列满，已丢弃 %d 条\n",
					time.Now().Format("2006-01-02 15:04:05.000"), n))
			}
		case <-l.stop:
			for {
				select {
				case e := <-l.ch:
					l.write(e)
					continue
				default:
				}
				break
			}
			if n := l.drop.Swap(0); n > 0 {
				l.raw(fmt.Sprintf("%s [WARN] [log] 关闭前丢弃 %d 条\n",
					time.Now().Format("2006-01-02 15:04:05.000"), n))
			}
			if l.f != nil {
				_ = l.f.Sync()
				_ = l.f.Close()
				l.f = nil
			}
			close(l.done)
			return
		}
	}
}

func (l *Logger) write(e entry) {
	msg := l.opt.Mask(e.msg)
	line := fmt.Sprintf("%s [%s] [%s] %s\n",
		e.t.Format("2006-01-02 15:04:05.000"), e.lvl, e.tag, msg)
	l.raw(line)
}

func (l *Logger) raw(line string) {
	if l.opt.Console {
		_, _ = os.Stderr.WriteString(line)
	}
	if l.f == nil {
		return
	}
	// 一轮写超限就先把旧文件转走（写之前转，保证单文件不超太多）
	if l.size > 0 && l.size+int64(len(line)) > l.opt.MaxSize {
		if err := l.rotate(time.Now()); err != nil {
			// 轮转失败（文件被占等）：继续写当前文件，不能因为轮转把日志丢掉
			_, _ = os.Stderr.WriteString("logging: rotate failed: " + err.Error() + "\n")
		}
	}
	n, err := l.f.WriteString(line)
	if err != nil {
		return
	}
	l.size += int64(n)
}

// rotate 把当前 launcher.log 改名归档，再开新文件。
func (l *Logger) rotate(now time.Time) error {
	if l.f != nil {
		_ = l.f.Sync()
		_ = l.f.Close()
		l.f = nil
	}
	base := filepath.Base(l.path)
	ext := filepath.Ext(base)
	stem := strings.TrimSuffix(base, ext)
	dst := filepath.Join(l.opt.Dir, fmt.Sprintf("%s-%s%s", stem, now.Format("20060102-150405"), ext))
	if err := os.Rename(l.path, dst); err != nil {
		// 改名失败：原文件继续用（append 模式），下轮再试
		f, e2 := os.OpenFile(l.path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
		if e2 != nil {
			return e2
		}
		l.f = f
		st, e3 := f.Stat()
		if e3 == nil {
			l.size = st.Size()
		}
		return err
	}
	l.prune(stem, ext)
	f, err := os.OpenFile(l.path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
	if err != nil {
		return err
	}
	l.f = f
	l.size = 0
	return nil
}

// prune 只留最近 Keep-1 个归档（当前文件另算）。
func (l *Logger) prune(stem, ext string) {
	ents, err := os.ReadDir(l.opt.Dir)
	if err != nil {
		return
	}
	var names []string
	for _, e := range ents {
		n := e.Name()
		if strings.HasPrefix(n, stem+"-") && strings.HasSuffix(n, ext) && n != filepath.Base(l.path) {
			names = append(names, n)
		}
	}
	sort.Strings(names)
	max := l.opt.Keep - 1
	if max < 0 {
		max = 0
	}
	for len(names) > max {
		_ = os.Remove(filepath.Join(l.opt.Dir, names[0]))
		names = names[1:]
	}
}
