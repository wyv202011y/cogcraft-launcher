package dl

import (
	"context"
	"crypto/sha1"
	"encoding/hex"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

func sha1hex(b []byte) string {
	h := sha1.Sum(b)
	return hex.EncodeToString(h[:])
}

type testServer struct {
	*httptest.Server
	big        []byte
	small      map[string][]byte
	mu         sync.Mutex
	rangeReqs  []string
	curSlow    int
	maxSlow    int
	flakyCount int
}

func newTestServer(t *testing.T) *testServer {
	t.Helper()
	ts := &testServer{big: make([]byte, 2<<20), small: map[string][]byte{}}
	for i := range ts.big {
		ts.big[i] = byte((i*7 + 3) % 256)
	}
	for i := 0; i < 8; i++ {
		ts.small[fmt.Sprintf("s%d", i)] = []byte(strings.Repeat(fmt.Sprintf("small-%d-", i), 12))
	}
	ts.Server = httptest.NewServer(http.HandlerFunc(ts.handle))
	t.Cleanup(ts.Close)
	return ts
}

func (ts *testServer) handle(w http.ResponseWriter, r *http.Request) {
	p := r.URL.Path
	rng := r.Header.Get("Range")
	ts.mu.Lock()
	if rng != "" {
		ts.rangeReqs = append(ts.rangeReqs, rng)
	}
	ts.mu.Unlock()
	switch {
	case strings.HasPrefix(p, "/small/"):
		b := ts.small[strings.TrimPrefix(p, "/small/")]
		w.Header().Set("Content-Length", strconv.Itoa(len(b)))
		_, _ = w.Write(b)
	case p == "/big":
		if strings.HasPrefix(rng, "bytes=") {
			spec := strings.TrimPrefix(rng, "bytes=")
			parts := strings.SplitN(spec, "-", 2)
			a, _ := strconv.Atoi(parts[0])
			e := len(ts.big) - 1
			if parts[1] != "" {
				e, _ = strconv.Atoi(parts[1])
			}
			if e > len(ts.big)-1 {
				e = len(ts.big) - 1
			}
			part := ts.big[a : e+1]
			w.Header().Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", a, e, len(ts.big)))
			w.Header().Set("Content-Length", strconv.Itoa(len(part)))
			w.WriteHeader(http.StatusPartialContent)
			_, _ = w.Write(part)
			return
		}
		w.Header().Set("Content-Length", strconv.Itoa(len(ts.big)))
		_, _ = w.Write(ts.big)
	case p == "/flaky":
		ts.mu.Lock()
		ts.flakyCount++
		n := ts.flakyCount
		ts.mu.Unlock()
		if n == 1 {
			// 用 500 而不是 429/503：429/503 现在触发按站冷却 + 任务内等待重试，不会再走到补轮
			w.WriteHeader(http.StatusInternalServerError)
			_, _ = w.Write([]byte("busy"))
			return
		}
		_, _ = w.Write([]byte("flaky-ok"))
	case strings.HasPrefix(p, "/slow/"):
		ts.mu.Lock()
		ts.curSlow++
		if ts.curSlow > ts.maxSlow {
			ts.maxSlow = ts.curSlow
		}
		ts.mu.Unlock()
		time.Sleep(150 * time.Millisecond)
		ts.mu.Lock()
		ts.curSlow--
		ts.mu.Unlock()
		_, _ = w.Write([]byte("slow-ok"))
	default:
		http.NotFound(w, r)
	}
}

func TestSmallBatchAndStats(t *testing.T) {
	ts := newTestServer(t)
	dir := t.TempDir()
	var tasks []Task
	total := 0
	for k, b := range ts.small {
		total += len(b)
		tasks = append(tasks, Task{Key: k, Dest: filepath.Join(dir, k+".bin"),
			Size: int64(len(b)), SHA1: sha1hex(b), URLs: []string{ts.URL + "/small/" + k}})
	}
	st := &Stats{}
	res := RunTasks(context.Background(), tasks, Options{Workers: 4, Stats: st, ExtraRounds: 1, RoundPause: 20 * time.Millisecond})
	if res.Downloaded != 8 || res.ErrorCount != 0 {
		t.Fatalf("res=%+v", res)
	}
	for k, b := range ts.small {
		got, err := os.ReadFile(filepath.Join(dir, k+".bin"))
		if err != nil || string(got) != string(b) {
			t.Fatalf("file %s mismatch: %v", k, err)
		}
	}
	s := st.Snapshot()
	if s.Done != 8 || s.Total != 8 || s.Bytes != int64(total) || s.TotalBytes != int64(total) || s.Failed != 0 {
		t.Fatalf("stats=%+v", s)
	}
	if s.Rx < int64(total) {
		t.Fatalf("rx=%d < total", s.Rx)
	}
}

func TestSHA1MismatchRemovesFile(t *testing.T) {
	ts := newTestServer(t)
	dir := t.TempDir()
	dst := filepath.Join(dir, "bad.bin")
	b := ts.small["s0"]
	res := RunTasks(context.Background(), []Task{{
		Key: "bad", Dest: dst, Size: int64(len(b)), SHA1: strings.Repeat("0", 40),
		URLs: []string{ts.URL + "/small/s0"}}}, Options{Workers: 1})
	if res.ErrorCount != 1 || res.Downloaded != 0 {
		t.Fatalf("res=%+v", res)
	}
	if _, err := os.Stat(dst); !os.IsNotExist(err) {
		t.Fatalf("bad file should be removed")
	}
	if len(res.Errors) == 0 || !strings.Contains(res.Errors[0], "sha1") {
		t.Fatalf("errors=%v", res.Errors)
	}
}

func TestBigFileSplitsIntoRanges(t *testing.T) {
	ts := newTestServer(t)
	dir := t.TempDir()
	dst := filepath.Join(dir, "big.bin")
	res := RunTasks(context.Background(), []Task{{
		Key: "big", Dest: dst, Size: int64(len(ts.big)), SHA1: sha1hex(ts.big),
		URLs: []string{ts.URL + "/big"}}}, Options{Workers: 4, SplitMin: 1 << 20})
	if res.ErrorCount != 0 {
		t.Fatalf("res=%+v", res)
	}
	got, err := os.ReadFile(dst)
	if err != nil || len(got) != len(ts.big) || sha1hex(got) != sha1hex(ts.big) {
		t.Fatalf("content mismatch err=%v", err)
	}
	ts.mu.Lock()
	var dataRanges []string
	for _, r := range ts.rangeReqs {
		if r != "bytes=0-0" {
			dataRanges = append(dataRanges, r)
		}
	}
	ts.mu.Unlock()
	// 2MB 按大小拆片（每片约 1MB）→ 2 条 Range
	if len(dataRanges) != 2 {
		t.Fatalf("expected 2 range requests, got %d: %v", len(dataRanges), dataRanges)
	}
}

// 大文件旁边排着一堆任务时照样按大小拆片：旧口径按「剩余任务数」摊，
// 剩 ≥32 个时 60MB 的包也只有 1 片，被单连接限速拖死（真机日志里 53 分钟没下完）。
func TestBigFileSplitsWithManyPending(t *testing.T) {
	ts := newTestServer(t)
	dir := t.TempDir()
	var tasks []Task
	for i := 0; i < 40; i++ {
		k := fmt.Sprintf("s%d", i%8)
		b := ts.small[k]
		tasks = append(tasks, Task{Key: fmt.Sprintf("t%d", i),
			Dest: filepath.Join(dir, fmt.Sprintf("t%d.bin", i)),
			Size: int64(len(b)), SHA1: sha1hex(b),
			URLs: []string{fmt.Sprintf("%s/small/%s", ts.URL, k)}})
	}
	bigDst := filepath.Join(dir, "big.bin")
	tasks = append(tasks, Task{Key: "big", Dest: bigDst,
		Size: int64(len(ts.big)), SHA1: sha1hex(ts.big),
		URLs: []string{ts.URL + "/big"}})
	res := RunTasks(context.Background(), tasks, Options{Workers: 64, Stats: &Stats{}, SplitMin: 1 << 20})
	if res.ErrorCount != 0 || res.Downloaded != 41 {
		t.Fatalf("res=%+v", res)
	}
	ts.mu.Lock()
	var dataRanges []string
	for _, r := range ts.rangeReqs {
		if r != "bytes=0-0" {
			dataRanges = append(dataRanges, r)
		}
	}
	ts.mu.Unlock()
	if len(dataRanges) != 2 {
		t.Fatalf("big file should split into 2 ranges with 40 pending tasks, got %d: %v",
			len(dataRanges), dataRanges)
	}
	if b, err := os.ReadFile(bigDst); err != nil || sha1hex(b) != sha1hex(ts.big) {
		t.Fatalf("big content mismatch err=%v", err)
	}
}

func TestHostCap(t *testing.T) {
	ts := newTestServer(t)
	dir := t.TempDir()
	var tasks []Task
	for i := 0; i < 6; i++ {
		tasks = append(tasks, Task{Key: fmt.Sprintf("slow%d", i),
			Dest: filepath.Join(dir, fmt.Sprintf("slow%d.bin", i)), Size: 7,
			URLs: []string{fmt.Sprintf("%s/slow/%d", ts.URL, i)}})
	}
	res := RunTasks(context.Background(), tasks, Options{Workers: 6,
		HostCaps: map[string]int{"127.0.0.1": 2}})
	if res.ErrorCount != 0 || res.Downloaded != 6 {
		t.Fatalf("res=%+v", res)
	}
	ts.mu.Lock()
	got := ts.maxSlow
	ts.mu.Unlock()
	if got > 2 || got < 1 {
		t.Fatalf("max concurrent to host = %d, want <=2", got)
	}
}

func TestExtraRound(t *testing.T) {
	ts := newTestServer(t)
	dir := t.TempDir()
	dst := filepath.Join(dir, "flaky.bin")
	st := &Stats{}
	res := RunTasks(context.Background(), []Task{{
		Key: "flaky", Dest: dst, Size: 8, URLs: []string{ts.URL + "/flaky"}, Retries: 1}},
		Options{Workers: 1, Stats: st, ExtraRounds: 1, RoundPause: 30 * time.Millisecond})
	if res.ErrorCount != 0 || res.Downloaded != 1 || res.Rounds != 2 {
		t.Fatalf("res=%+v", res)
	}
	b, _ := os.ReadFile(dst)
	if string(b) != "flaky-ok" {
		t.Fatalf("content=%q", b)
	}
}

func TestStopIsNotFailure(t *testing.T) {
	ts := newTestServer(t)
	dir := t.TempDir()
	var tasks []Task
	for k := range ts.small {
		tasks = append(tasks, Task{Key: k, Dest: filepath.Join(dir, k+".bin"),
			Size: 1, URLs: []string{ts.URL + "/small/" + k}})
	}
	res := RunTasks(context.Background(), tasks, Options{Workers: 4,
		ShouldStop: func() bool { return true }})
	if res.Downloaded != 0 || res.ErrorCount != 0 {
		t.Fatalf("res=%+v", res)
	}
}

func TestPartsForFileTable(t *testing.T) {
	const mb = int64(1 << 20)
	cases := []struct {
		size int64
		want int
	}{
		{0, 1}, {4*mb - 1, 1},
		{4 * mb, 2}, {8 * mb, 2}, {16 * mb, 2},
		{40 * mb, 5}, {60 * mb, 8}, {100 * mb, 8},
	}
	for _, c := range cases {
		if got := PartsForFile(c.size, SplitMin); got != c.want {
			t.Errorf("PartsForFile(%d)=%d want %d", c.size, got, c.want)
		}
	}
}

func TestFixedLimiterCapsConcurrency(t *testing.T) {
	l := NewLimiter(2)
	ctx := context.Background()
	if err := l.Acquire(ctx); err != nil {
		t.Fatal(err)
	}
	if err := l.Acquire(ctx); err != nil {
		t.Fatal(err)
	}
	waitCtx, cancel := context.WithTimeout(ctx, 50*time.Millisecond)
	defer cancel()
	if err := l.Acquire(waitCtx); err == nil {
		t.Fatal("third acquire should block at limit 2")
	}
	l.Release()
	if err := l.Acquire(ctx); err != nil {
		t.Fatalf("acquire after release: %v", err)
	}
	if s := l.Stats(); s.Peak != 2 || s.Limit != 2 {
		t.Fatalf("stats=%+v", s)
	}
}
