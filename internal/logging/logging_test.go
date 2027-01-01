package logging

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestRotateAndMask(t *testing.T) {
	dir := t.TempDir()
	if err := Init(Options{Dir: dir, MaxSize: 400, Keep: 3}); err != nil {
		t.Fatal(err)
	}
	defer Close(2 * time.Second)
	for i := 0; i < 40; i++ {
		Infof("t", "line %d --accessToken SECRET-%d 这是一行填充内容让文件超过阈值", i, i)
	}
	Close(2 * time.Second)

	ents, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	for _, e := range ents {
		names = append(names, e.Name())
	}
	archives := 0
	for _, n := range names {
		if n != "launcher.log" {
			archives++
		}
	}
	if archives == 0 {
		t.Fatalf("no rotation happened: %v", names)
	}
	if archives > 2 {
		t.Fatalf("keep=3 violated, archives=%d: %v", archives, names)
	}
	cur, err := os.ReadFile(filepath.Join(dir, "launcher.log"))
	if err != nil {
		t.Fatal(err)
	}
	s := string(cur)
	if strings.Contains(s, "SECRET-") {
		t.Fatalf("token leaked into log: %s", s)
	}
	if !strings.Contains(s, "[已隐藏]") {
		t.Fatalf("expected mask marker, got: %s", s)
	}
	if tail := Tail(64); tail == nil {
		t.Fatalf("Tail returned nil")
	}
}

func TestNonBlockingQueue(t *testing.T) {
	// 队列 1 条、不落盘：狂打日志不能卡住
	if err := Init(Options{Dir: "", Queue: 1, Console: false}); err != nil {
		t.Fatal(err)
	}
	done := make(chan struct{})
	go func() {
		for i := 0; i < 2000; i++ {
			Infof("t", "x=%d", i)
		}
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("logging blocked caller")
	}
	Close(time.Second)
}
