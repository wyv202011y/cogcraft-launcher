package update

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/netx"
)

// Sha256File 流式算 sha256。
func Sha256File(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

// RankMirrors 并行探首字节，快的排前面；探不到的排最后（保持原顺序）。
//
// 每个探测各自受 timeout 限制，整体最多多等 1 秒：全都不通也不会卡住，
// 后面的下载循环照样挨个试（对齐 1.x updater.rank_mirrors）。
func RankMirrors(ctx context.Context, urls []string, timeout time.Duration) []string {
	if len(urls) <= 1 {
		return urls
	}
	if timeout <= 0 {
		timeout = 6 * time.Second
	}
	type probeResult struct {
		u   string
		ok  bool
		lat time.Duration
	}
	ch := make(chan probeResult, len(urls))
	for _, u := range urls {
		go func(u string) {
			d, ok := netx.ProbeFirstByte(ctx, u, timeout, 0)
			ch <- probeResult{u: u, ok: ok, lat: d}
		}(u)
	}
	got := map[string]probeResult{}
	deadline := time.NewTimer(timeout + time.Second)
	defer deadline.Stop()
	for remaining := len(urls); remaining > 0; {
		select {
		case r := <-ch:
			got[r.u] = r
			remaining--
		case <-deadline.C:
			remaining = 0
		}
	}
	idx := make(map[string]int, len(urls))
	for i, u := range urls {
		idx[u] = i
	}
	out := append([]string{}, urls...)
	sort.SliceStable(out, func(a, b int) bool {
		x, y := got[out[a]], got[out[b]]
		if x.ok != y.ok {
			return x.ok
		}
		if x.ok && x.lat != y.lat {
			return x.lat < y.lat
		}
		return idx[out[a]] < idx[out[b]]
	})
	return out
}

// DownloadPkg 把更新包下到 destDir，校验 sha256 + 字节数，返回本地路径。
// 多个地址按 pkg.URLs 顺序依次试，进度用 progress(pct, text) 回调。
// 校验失败立刻删半成品：绝不把没验过的包交给安装环节。
func DownloadPkg(ctx context.Context, pkg Pkg, destDir string, progress func(float64, string)) (string, error) {
	urls := []string{}
	for _, u := range pkg.URLs {
		if u != "" {
			urls = append(urls, u)
		}
	}
	if len(urls) == 0 && pkg.URL != "" {
		urls = []string{pkg.URL}
	}
	if len(urls) == 0 {
		return "", fmt.Errorf("更新包没有下载地址")
	}
	if len(urls) > 1 {
		if progress != nil {
			progress(0.0, "正在挑选最快的下载源…")
		}
		urls = RankMirrors(ctx, urls, 6*time.Second)
	}
	if err := os.MkdirAll(destDir, 0o755); err != nil {
		return "", err
	}
	name := filepath.Base(strings.SplitN(urls[0], "?", 2)[0])
	if name == "" || name == "." || name == "/" {
		name = "update.zip"
	}
	dest := filepath.Join(destDir, name)
	wantSize := pkg.Size
	wantSHA := strings.ToLower(pkg.SHA256)
	var fails []string
	for i, u := range urls {
		_ = os.Remove(dest)
		tag := fmt.Sprintf("[%d/%d] %s", i+1, len(urls), shortURL(u))
		var got int64
		t0 := time.Now()
		var lastT time.Time
		lastFrac := 0.0
		onChunk := func(n int) {
			got += int64(n)
			if progress == nil || wantSize <= 0 {
				return
			}
			now := time.Now()
			frac := float64(got) / float64(wantSize)
			if frac > 1 {
				frac = 1
			}
			if now.Sub(lastT) < 400*time.Millisecond && frac-lastFrac < 0.01 {
				return
			}
			lastT = now
			lastFrac = frac
			el := now.Sub(t0).Seconds()
			if el < 0.1 {
				el = 0.1
			}
			rate := float64(got) / el
			progress(frac, fmt.Sprintf("下载更新包 %.1f/%.1f MB · %.1f MB/s",
				float64(got)/1048576, float64(wantSize)/1048576, rate/1048576))
		}
		if progress != nil {
			if len(urls) > 1 {
				progress(0.0, "开始下载更新包…"+tag)
			} else {
				progress(0.0, "开始下载更新包…")
			}
		}
		_, derr := netx.DownloadTo(ctx, u, dest, netx.DownloadOpts{
			Timeout: 25 * time.Second, Retries: 2, ChunkSize: 1 << 17,
			OnChunk: onChunk, ExpectSize: wantSize,
		})
		if derr == nil {
			fi, serr := os.Stat(dest)
			if serr != nil {
				derr = serr
			} else {
				size := fi.Size()
				switch {
				case wantSize > 0 && size != wantSize:
					derr = fmt.Errorf("大小不符：期望 %d 实际 %d", wantSize, size)
				case wantSHA != "":
					if progress != nil {
						progress(1.0, "校验更新包…")
					}
					gotSHA, herr := Sha256File(dest)
					if herr != nil {
						derr = herr
					} else if gotSHA != wantSHA {
						n := min(12, len(wantSHA))
						derr = fmt.Errorf("校验失败：期望 %s… 实际 %s…", wantSHA[:n], gotSHA[:min(12, len(gotSHA))])
					}
				}
				if derr == nil {
					if progress != nil {
						progress(1.0, fmt.Sprintf("更新包已就绪（%.1f MB）", float64(size)/1048576))
					}
					return dest, nil
				}
			}
		}
		fails = append(fails, fmt.Sprintf("%s → %v", tag, derr))
		_ = os.Remove(dest)
		if ctx.Err() != nil {
			break
		}
	}
	_ = os.Remove(dest)
	return "", fmt.Errorf("更新包下载失败，换了 %d 个地址都不行：\n%s", len(urls), strings.Join(fails, "\n"))
}

func shortURL(u string) string {
	s := u
	if i := strings.Index(s, "//"); i >= 0 {
		s = s[i+2:]
	}
	if len(s) > 60 {
		s = s[:60]
	}
	return s
}
