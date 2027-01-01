// archtest 是「绝不把进程拖死」的机械守卫（计划 §九-7）。
//
// 它扫全仓的 .go 源码（不看注释和 _test.go），出现下列写法直接让 CI 红：
//
//	time.Sleep(                     —— 只能走 internal/timex.Sleep(ctx, d)
//	http.Get( / http.Post( / http.DefaultClient / http.DefaultTransport
//	exec.Command(                   —— 必须 exec.CommandContext
//	log.Print* / log.Fatal*(        —— 只能走 internal/logging
//	io.ReadAll(                     —— 只在 internal/netx 里用（有界读），其它地方
//	                                  要用 io.Copy 到有大小上限的缓冲
//
// 要豁免：在下面 allowed 表里加一条并写原因。
package archtest

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

type rule struct {
	name string
	pat  string
	// 允许出现的包（相对仓库根的路径前缀）
	allowDirs []string
}

var rules = []rule{
	{"time.Sleep", "time.Sleep(", []string{"internal/timex/"}},
	{"http.Get", "http.Get(", nil},
	{"http.Post", "http.Post(", nil},
	{"http.DefaultClient", "http.DefaultClient", nil},
	{"http.DefaultTransport", "http.DefaultTransport", nil},
	{"exec.Command", "exec.Command(", nil},
	{"log.Print", "log.Print", []string{"internal/logging/"}},
	{"log.Fatal", "log.Fatal", nil},
	{"io.ReadAll", "io.ReadAll(", []string{"internal/netx/"}},
}

func repoRoot(t *testing.T) string {
	t.Helper()
	wd, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	// internal/archtest -> 仓库根
	return filepath.Dir(filepath.Dir(wd))
}

func TestForbiddenPatterns(t *testing.T) {
	root := repoRoot(t)
	var bad []string
	err := filepath.WalkDir(root, func(path string, d os.DirEntry, err error) error {
		if err != nil {
			return nil
		}
		if d.IsDir() {
			n := d.Name()
			if n == ".git" || n == "node_modules" || n == "vendor" || n == "dist" || n == "build" || n == "tmp" {
				return filepath.SkipDir
			}
			return nil
		}
		if !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") {
			return nil
		}
		rel, _ := filepath.Rel(root, path)
		rel = filepath.ToSlash(rel)
		if strings.HasPrefix(rel, "internal/archtest/") {
			return nil
		}
		b, err := os.ReadFile(path)
		if err != nil {
			return nil
		}
		for i, line := range strings.Split(string(b), "\n") {
			tr := strings.TrimSpace(line)
			if strings.HasPrefix(tr, "//") {
				continue
			}
			for _, r := range rules {
				if !strings.Contains(line, r.pat) {
					continue
				}
				ok := false
				for _, a := range r.allowDirs {
					if strings.HasPrefix(rel, a) {
						ok = true
						break
					}
				}
				if !ok {
					bad = append(bad, rel+":"+itoa(i+1)+": "+strings.TrimSpace(r.name)+" ← "+tr)
				}
			}
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(bad) > 0 {
		t.Fatalf("架构铁律违规（见 docs/plans/2027-01-01-go-rewrite-plan.md §九）：\n%s", strings.Join(bad, "\n"))
	}
}

func itoa(n int) string {
	if n == 0 {
		return "0"
	}
	var b [20]byte
	i := len(b)
	for n > 0 {
		i--
		b[i] = byte('0' + n%10)
		n /= 10
	}
	return string(b[i:])
}
