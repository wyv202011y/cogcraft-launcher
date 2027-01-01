// Package assets 是 Minecraft 资源（assets）下载（Go 版 engine/assets.py）。
package assets

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/dl"
	"cogcraft.top/launcher/internal/netx"
)

const (
	AttemptTimeout   = 12 * time.Second // 单次请求 socket 空闲超时（不是整文件上限）
	AttemptsPerSource = 2
	ExtraRounds      = 2

	OfficialObjects = "https://resources.download.minecraft.net"
	OfficialVersionManifest = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
)

// BMCLAPIROOTS 候选镜像（按顺序试）。
var BMCLAPIROOTS = []string{
	"https://bmclapi2.bangbang93.com",
	"https://bmclapi.bangbang93.com",
}

// version json 的内容哈希：https 被拆时只有知道哈希才敢免校验下再核对。
var (
	VersionJSONSHA1 = map[string]string{"1.21.1": "46a0d7e24a0c94496e0390bbe6e6c416d1ee16be"}
	VersionJSONSize = map[string]int64{"1.21.1": 38472}
)

// Object 是资源索引里的一项。
type Object struct {
	Hash string `json:"hash"`
	Size int64  `json:"size"`
}

// Index 是 assets/indexes/<id>.json。
type Index struct {
	Objects map[string]Object `json:"objects"`
}

// ObjectURLs 一个资源对象的候选地址：两个 BMCLAPI 镜像 + 官方 CDN。
func ObjectURLs(h string) []string {
	h = strings.ToLower(h)
	out := make([]string, 0, 3)
	for _, root := range BMCLAPIROOTS {
		out = append(out, fmt.Sprintf("%s/assets/%s/%s", root, h[:2], h))
	}
	out = append(out, fmt.Sprintf("%s/%s/%s", OfficialObjects, h[:2], h))
	return out
}

// getVerified 按候选源顺序取内容，第一个下完且 sha1 / 大小对得上的就返回。
// 证书被拆且手上有 sha1 → 在该源上免校验再下一遍，内容照样核对。
func getVerified(ctx context.Context, urls []string, sha1 string, size int64, stat *dl.Stats, attempts int) ([]byte, error) {
	if attempts < 1 {
		attempts = 1
	}
	var last error
	for _, u := range urls {
		for i := 0; i < attempts; i++ {
			data, err := netx.GetBytes(ctx, u, AttemptTimeout, 1)
			if err != nil && sha1 != "" && netx.IsCertErr(err) {
				data, err = netx.GetBytesInsecure(ctx, u, AttemptTimeout, 1)
				if err == nil && stat != nil {
					stat.AddInsecure()
				}
			}
			if err == nil {
				if sha1 != "" && !strings.EqualFold(netx.Sha1Bytes(data), sha1) {
					err = fmt.Errorf("内容 sha1 不符：%s", u)
				} else if size > 0 && int64(len(data)) != size {
					err = fmt.Errorf("大小不符：期望 %d 实得 %d（%s）", size, len(data), u)
				}
			}
			if err == nil {
				return data, nil
			}
			last = err
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
		}
	}
	if last == nil {
		last = errors.New("没有可用的下载源")
	}
	return nil, last
}

func officialVersionJSONURL(ctx context.Context, mcVersion string) string {
	blob, err := netx.GetBytes(ctx, OfficialVersionManifest, AttemptTimeout, 1)
	if err != nil {
		return ""
	}
	var m struct {
		Versions []struct {
			ID  string `json:"id"`
			URL string `json:"url"`
		} `json:"versions"`
	}
	if json.Unmarshal(blob, &m) != nil {
		return ""
	}
	for _, v := range m.Versions {
		if v.ID == mcVersion {
			return v.URL
		}
	}
	return ""
}

type versionJSON struct {
	AssetIndex struct {
		ID        string `json:"id"`
		SHA1      string `json:"sha1"`
		Size      int64  `json:"size"`
		TotalSize int64  `json:"totalSize"`
		URL       string `json:"url"`
	} `json:"assetIndex"`
}

// EnsureAssetIndex 获取并写入 assets/indexes/<id>.json，返回 (indexId, 索引)。
func EnsureAssetIndex(ctx context.Context, mcVersion, gameDir string, stat *dl.Stats) (string, *Index, error) {
	var urls []string
	for _, r := range BMCLAPIROOTS {
		urls = append(urls, fmt.Sprintf("%s/version/%s/json", r, mcVersion))
	}
	vsha, vsize := VersionJSONSHA1[mcVersion], VersionJSONSize[mcVersion]
	raw, err := getVerified(ctx, urls, vsha, vsize, stat, AttemptsPerSource)
	if err != nil {
		// 两个镜像都不行才去查官方清单，免得每轮启动白打一次 mojang
		u := officialVersionJSONURL(ctx, mcVersion)
		if u == "" {
			return "", nil, err
		}
		raw, err = getVerified(ctx, []string{u}, vsha, vsize, stat, AttemptsPerSource)
		if err != nil {
			return "", nil, err
		}
	}
	var vj versionJSON
	if err := json.Unmarshal(raw, &vj); err != nil {
		return "", nil, fmt.Errorf("version json 解析失败: %w", err)
	}
	ai := vj.AssetIndex
	if ai.ID == "" {
		return "", nil, errors.New("version json 里没有 assetIndex")
	}
	idxDir := filepath.Join(gameDir, "assets", "indexes")
	if err := os.MkdirAll(idxDir, 0o755); err != nil {
		return "", nil, err
	}
	idxPath := filepath.Join(idxDir, ai.ID+".json")
	if _, err := os.Stat(idxPath); err != nil {
		var cand []string
		for _, r := range BMCLAPIROOTS {
			cand = append(cand, fmt.Sprintf("%s/assets/indexes/%s.json", r, ai.ID))
		}
		if ai.URL != "" {
			cand = append(cand, ai.URL)
		}
		data, err := getVerified(ctx, cand, ai.SHA1, ai.Size, stat, AttemptsPerSource)
		if err != nil {
			return "", nil, err
		}
		if !json.Valid(data) {
			return "", nil, errors.New("资源索引不是合法 JSON")
		}
		if err := os.WriteFile(idxPath, data, 0o644); err != nil {
			return "", nil, err
		}
	}
	b, err := os.ReadFile(idxPath)
	if err != nil {
		return "", nil, err
	}
	var idx Index
	if err := json.Unmarshal(b, &idx); err != nil {
		return "", nil, fmt.Errorf("资源索引解析失败: %w", err)
	}
	if idx.Objects == nil {
		idx.Objects = map[string]Object{}
	}
	return ai.ID, &idx, nil
}

// DownloadResult 是 DownloadObjects 的汇总。
type DownloadResult struct {
	SkippedAll bool
	Files      int
	Downloaded int
	Total      int
	Bytes      int64
	ErrorCount int
	Errors     []string
	Insecure   int
	Rounds     int
}

// DownloadObjects 并发下载所有资源对象（走统一下载引擎）。
func DownloadObjects(ctx context.Context, objects map[string]Object, gameDir string, workers int,
	stats *dl.Stats, shouldStop func() bool, logf func(tag, format string, args ...any)) DownloadResult {
	objRoot := filepath.Join(gameDir, "assets", "objects")
	_ = os.MkdirAll(objRoot, 0o755)
	var tasks []dl.Task
	for _, o := range objects {
		h := strings.ToLower(o.Hash)
		if len(h) < 2 {
			continue
		}
		dst := filepath.Join(objRoot, h[:2], h)
		if fi, err := os.Stat(dst); err == nil && fi.Size() == o.Size {
			continue
		}
		tasks = append(tasks, dl.Task{
			Key: h, Dest: dst, Size: o.Size, SHA1: h,
			URLs: ObjectURLs(h), Timeout: AttemptTimeout, Retries: AttemptsPerSource,
		})
	}
	if stats == nil {
		stats = &dl.Stats{}
	}
	if len(tasks) == 0 {
		stats.Reset(0, 0)
		return DownloadResult{SkippedAll: true, Files: len(objects)}
	}
	res := dl.RunTasks(ctx, tasks, dl.Options{
		Workers: workers, Stats: stats, ShouldStop: shouldStop,
		ExtraRounds: ExtraRounds, RoundPause: time.Second, Logf: logf,
	})
	errs := res.Errors
	if len(errs) > 5 {
		errs = errs[:5]
	}
	return DownloadResult{
		Files: len(objects), Downloaded: res.Downloaded, Total: len(tasks),
		Bytes: res.Bytes, ErrorCount: res.ErrorCount, Errors: errs,
		Insecure: res.Insecure, Rounds: res.Rounds,
	}
}
