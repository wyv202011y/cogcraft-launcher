// Package manifest 是客户端清单（manifest）的获取、校验与本地状态比对（Go 版 engine/manifest.py）。
package manifest

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/netx"
)

const SchemaVersion = 1

// ManifestError 是清单层面的错误（消息直接给玩家看）。
type ManifestError struct{ Msg string }

func (e *ManifestError) Error() string { return e.Msg }

// Minecraft 是 minecraft 段。
type Minecraft struct {
	Version string `json:"version"`
	Type    string `json:"type"`
}

// Modloader 是 modloader 段（server_test 里也可能带一个）。
type Modloader struct {
	Type          string `json:"type,omitempty"`
	Version       string `json:"version,omitempty"`
	InstallerURL  string `json:"installer_url,omitempty"`
	InstallerSHA1 string `json:"installer_sha1,omitempty"`
}

// Server 是 server / server_test 段。
type Server struct {
	Name       string    `json:"name"`
	Address    string    `json:"address"`
	AddressLan string    `json:"address_lan,omitempty"`
	AutoJoin   bool      `json:"auto_join"`
	Modloader  *Modloader `json:"modloader,omitempty"`
	Notice     string    `json:"notice,omitempty"`
}

// JVM 是 jvm 段。
type JVM struct {
	ExtraArgs []string `json:"extra_args"`
}

// File 是变体里的一个文件条目。
type File struct {
	Path      string `json:"path"`
	URL       string `json:"url"`
	SHA1      string `json:"sha1"`
	Size      int64  `json:"size"`
	Source    string `json:"source,omitempty"`
	Mirror    string `json:"mirror,omitempty"`
	FirstOnly bool   `json:"first_only,omitempty"`
}

// Variant 是清单里的一个客户端版本。
type Variant struct {
	ID        string   `json:"id"`
	Name      string   `json:"name"`
	Desc      string   `json:"desc"`
	Access    string   `json:"access"`
	ModsCount int      `json:"mods_count"`
	MinRAMMB  int      `json:"min_ram_mb"`
	Files     []File   `json:"files"`
	Delete    []string `json:"delete"`
}

// Manifest 是整份客户端清单。保留未知字段不用管：2.0 只读它认识的。
type Manifest struct {
	Schema     int            `json:"schema"`
	ClientID   string         `json:"client_id"`
	ClientName string         `json:"client_name"`
	Channel    string         `json:"channel"`
	Updated    string         `json:"updated"`
	Notice     string         `json:"notice"`
	Auth       map[string]any `json:"auth"`
	Links      map[string]any `json:"links"`
	Minecraft  Minecraft      `json:"minecraft"`
	Modloader  Modloader      `json:"modloader"`
	Server     Server         `json:"server"`
	ServerTest *Server        `json:"server_test"`
	JVM        JVM            `json:"jvm"`
	Variants   []Variant      `json:"variants"`
	ModsMeta   map[string]any `json:"mods_meta"`

	// 运行期标记（不进 JSON）
	NotModified bool  `json:"-"`
	Offline     bool  `json:"-"`
	CachedAt    int64 `json:"-"`
}

// ── 缓存文件 ──

type cacheBlob struct {
	FetchedAt    int64           `json:"_fetched_at"`
	URL          string          `json:"_url"`
	ETag         string          `json:"_etag"`
	LastModified string          `json:"_last_modified"`
	Data         json.RawMessage `json:"data"`
}

// Fetch 拉清单；失败时若有本地缓存就降级用（带 Offline 标记）。
// conditional=true 时带 ETag/Last-Modified 去问，304 直接复用缓存（NotModified 标记）。
func Fetch(ctx context.Context, rawurl string, timeout time.Duration, cacheDir string, conditional bool) (*Manifest, error) {
	if timeout <= 0 {
		timeout = 15 * time.Second
	}
	var blob *cacheBlob
	if cacheDir != "" {
		if b, err := os.ReadFile(filepath.Join(cacheDir, "manifest.cache.json")); err == nil {
			var cb cacheBlob
			if json.Unmarshal(b, &cb) == nil && len(cb.Data) > 0 {
				blob = &cb
			}
		}
	}
	var err error
	var m *Manifest
	if conditional && blob != nil {
		var got netx.Conditional
		got, err = netx.GetConditional(ctx, rawurl, blob.ETag, blob.LastModified, timeout, 2)
		if err == nil {
			if got.Status == 304 {
				m = &Manifest{}
				if e := json.Unmarshal(blob.Data, m); e == nil {
					m.NotModified = true
					m.CachedAt = blob.FetchedAt
					return m, nil
				}
				err = errors.New("清单缓存损坏")
			} else {
				m = &Manifest{}
				if e := json.Unmarshal(got.Body, m); e != nil {
					err = fmt.Errorf("清单解析失败: %w", e)
				} else {
					saveManifestCache(cacheDir, rawurl, m, got.ETag, got.LastModified, got.Body)
					return m, nil
				}
			}
		}
	}
	if m == nil || err != nil {
		var got netx.Conditional
		got, err = netx.GetConditional(ctx, rawurl, "", "", timeout, 2)
		if err == nil {
			m = &Manifest{}
			if e := json.Unmarshal(got.Body, m); e != nil {
				err = fmt.Errorf("清单解析失败: %w", e)
			} else {
				saveManifestCache(cacheDir, rawurl, m, got.ETag, got.LastModified, got.Body)
				return m, nil
			}
		}
	}
	if cacheDir != "" {
		if b, e := os.ReadFile(filepath.Join(cacheDir, "manifest.cache.json")); e == nil {
			var cb cacheBlob
			if json.Unmarshal(b, &cb) == nil && len(cb.Data) > 0 {
				var cm Manifest
				if json.Unmarshal(cb.Data, &cm) == nil {
					cm.Offline = true
					cm.CachedAt = cb.FetchedAt
					return &cm, nil
				}
			}
		}
	}
	return nil, &ManifestError{Msg: fmt.Sprintf("无法连接服务器获取客户端清单：%v", err)}
}

func saveManifestCache(cacheDir, rawurl string, m *Manifest, etag, lastMod string, raw []byte) {
	if cacheDir == "" {
		return
	}
	if err := os.MkdirAll(cacheDir, 0o755); err != nil {
		return
	}
	if len(raw) == 0 {
		b, e := json.Marshal(m)
		if e != nil {
			return
		}
		raw = b
	}
	cb := cacheBlob{FetchedAt: time.Now().Unix(), URL: rawurl, ETag: etag,
		LastModified: lastMod, Data: raw}
	b, err := json.Marshal(cb)
	if err != nil {
		return
	}
	tmp := filepath.Join(cacheDir, "manifest.cache.json.tmp")
	if err := os.WriteFile(tmp, b, 0o644); err != nil {
		return
	}
	_ = os.Rename(tmp, filepath.Join(cacheDir, "manifest.cache.json"))
}

// Validate 校验并补齐默认值；不合格返回 *ManifestError（逐条说明哪里错）。
func Validate(m *Manifest) error {
	if m == nil {
		return &ManifestError{Msg: "清单不是合法的 JSON 对象"}
	}
	if m.Schema > SchemaVersion {
		return &ManifestError{Msg: fmt.Sprintf("清单格式版本 %d 比启动器新，请更新启动器", m.Schema)}
	}
	var problems []string
	if m.ClientID == "" {
		problems = append(problems, "缺少字段 `client_id`")
	}
	if m.Minecraft.Version == "" {
		problems = append(problems, "清单未指定 Minecraft 版本")
	}
	if m.Modloader.Version == "" {
		problems = append(problems, "清单未指定模组加载器版本")
	}
	if len(m.Variants) == 0 {
		problems = append(problems, "清单没有任何可用的客户端版本")
	}
	if len(problems) > 0 {
		return &ManifestError{Msg: "清单元数据不完整：" + strings.Join(problems, "；")}
	}
	if m.Modloader.Type == "" {
		m.Modloader.Type = "neoforge"
	}
	for i := range m.Variants {
		v := &m.Variants[i]
		if v.ID == "" || v.Name == "" {
			return &ManifestError{Msg: "版本条目缺少 `id` 或 `name` 字段"}
		}
		if v.MinRAMMB == 0 {
			v.MinRAMMB = 3072
		}
		for j := range v.Files {
			if v.Files[j].Path == "" || v.Files[j].URL == "" {
				return &ManifestError{Msg: fmt.Sprintf("版本 `%s` 有文件条目缺少 path 或 url", v.ID)}
			}
		}
	}
	if m.JVM.ExtraArgs == nil {
		m.JVM.ExtraArgs = []string{}
	}
	return nil
}

// ── 变体可见性 ──

var accessByTier = map[string][]string{
	"normal": {"public"},
	"beta":   {"public", "beta"},
	"admin":  {"public", "beta", "op", "admin"},
}

// AllowedAccess 档位 → 允许看到的 access 集合（未知档位按 normal）。
func AllowedAccess(tier string) []string {
	if a, ok := accessByTier[strings.ToLower(strings.TrimSpace(tier))]; ok {
		return a
	}
	return accessByTier["normal"]
}

// VisibleVariants 按档位过滤变体（access 缺省 = public）。
func VisibleVariants(m *Manifest, tier string) []*Variant {
	allow := map[string]bool{}
	for _, a := range AllowedAccess(tier) {
		allow[a] = true
	}
	var out []*Variant
	for i := range m.Variants {
		acc := m.Variants[i].Access
		if acc == "" {
			acc = "public"
		}
		if allow[acc] {
			out = append(out, &m.Variants[i])
		}
	}
	return out
}

// PickVariant 取版本；找不到回退到第一个（按档位过滤后）。
func PickVariant(m *Manifest, variantID, tier string) *Variant {
	vs := VisibleVariants(m, tier)
	if len(vs) == 0 {
		if len(m.Variants) == 0 {
			return nil
		}
		vs = []*Variant{&m.Variants[0]}
	}
	if variantID != "" {
		for _, v := range vs {
			if v.ID == variantID {
				return v
			}
		}
	}
	return vs[0]
}

// VariantSummary 给 UI 用的版本摘要。
type VariantSummary struct {
	ID         string `json:"id"`
	Name       string `json:"name"`
	Desc       string `json:"desc"`
	Access     string `json:"access"`
	ModsCount  int    `json:"mods_count"`
	MinRAMMB   int    `json:"min_ram_mb"`
	TotalFiles int    `json:"total_files"`
	TotalBytes int64  `json:"total_bytes"`
}

// Summary 生成版本摘要列表。
func Summary(m *Manifest, tier string) []VariantSummary {
	var out []VariantSummary
	for _, v := range VisibleVariants(m, tier) {
		acc := v.Access
		if acc == "" {
			acc = "public"
		}
		mc := v.ModsCount
		if mc == 0 {
			for _, f := range v.Files {
				if strings.HasPrefix(f.Path, "mods/") {
					mc++
				}
			}
		}
		var tb int64
		for _, f := range v.Files {
			tb += f.Size
		}
		out = append(out, VariantSummary{ID: v.ID, Name: v.Name, Desc: v.Desc, Access: acc,
			ModsCount: mc, MinRAMMB: v.MinRAMMB, TotalFiles: len(v.Files), TotalBytes: tb})
	}
	return out
}

// ── 文件指纹缓存（{rel: [size, mtime, sha1]}）──

// CacheEntry 是单个文件的指纹。
type CacheEntry struct {
	Size  int64
	Mtime int64
	SHA1  string
}

// MarshalJSON 按 1.x 的 [size, mtime, sha1] 形状落盘（兼容旧 filecache.json）。
func (c CacheEntry) MarshalJSON() ([]byte, error) {
	return json.Marshal([]any{c.Size, c.Mtime, c.SHA1})
}

// UnmarshalJSON 读 1.x 形状。
func (c *CacheEntry) UnmarshalJSON(b []byte) error {
	var a []json.RawMessage
	if err := json.Unmarshal(b, &a); err != nil || len(a) != 3 {
		return errors.New("bad cache entry")
	}
	var sz, mt int64
	var sha string
	if err := json.Unmarshal(a[0], &sz); err != nil {
		return err
	}
	if err := json.Unmarshal(a[1], &mt); err != nil {
		return err
	}
	if err := json.Unmarshal(a[2], &sha); err != nil {
		return err
	}
	c.Size, c.Mtime, c.SHA1 = sz, mt, strings.ToLower(sha)
	return nil
}

// LoadCache 读文件指纹缓存（损坏一律当空缓存，绝不拦住启动）。
func LoadCache(path string) map[string]CacheEntry {
	out := map[string]CacheEntry{}
	b, err := os.ReadFile(path)
	if err != nil {
		return out
	}
	var blob struct {
		Files map[string]CacheEntry `json:"files"`
	}
	if json.Unmarshal(b, &blob) != nil || blob.Files == nil {
		return out
	}
	return blob.Files
}

// SaveCache 写文件指纹缓存（临时文件 + 改名）。
func SaveCache(path, kind string, files map[string]CacheEntry) {
	if files == nil {
		files = map[string]CacheEntry{}
	}
	b, err := json.Marshal(struct {
		Kind  string                `json:"kind"`
		Files map[string]CacheEntry `json:"files"`
	}{kind, files})
	if err != nil {
		return
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return
	}
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, b, 0o644); err != nil {
		return
	}
	_ = os.Rename(tmp, path)
}

// ── 本地状态比对 ──

// Plan 是 plan_sync 的结果。
type Plan struct {
	Download    []File  `json:"download"`
	Ready       []File  `json:"ready"`
	Delete      []string `json:"delete"`
	BytesNeeded int64   `json:"bytes_needed"`
	Hashed      int     `json:"hashed"`
	Trusted     int     `json:"trusted"`
	Errors      []string `json:"errors"`
	Stale       []string `json:"stale"`
	Extra       []string `json:"extra"`
}

// PlanSync 算出「哪些要下、哪些已就绪、哪些要删」。
func PlanSync(v *Variant, gameDir string, verifyHash bool, cache map[string]CacheEntry) Plan {
	plan := Plan{Download: []File{}, Ready: []File{}, Delete: []string{}, Errors: []string{}}
	if cache == nil {
		cache = map[string]CacheEntry{}
	}
	for _, f := range v.Files {
		rel := strings.ReplaceAll(strings.TrimLeft(f.Path, "/"), "\\", "/")
		dest := filepath.Join(gameDir, filepath.FromSlash(rel))
		fi, err := os.Stat(dest)
		if err != nil {
			plan.Download = append(plan.Download, f)
			plan.BytesNeeded += f.Size
			continue
		}
		if f.FirstOnly {
			// 仅首次同步：本地已有就归玩家所有，不校验、不覆盖
			plan.Ready = append(plan.Ready, f)
			continue
		}
		size := fi.Size()
		if f.Size > 0 && size != f.Size {
			plan.Download = append(plan.Download, f)
			plan.BytesNeeded += f.Size
			continue
		}
		wantSHA := strings.ToLower(f.SHA1)
		mtime := fi.ModTime().Unix()
		if wantSHA != "" {
			if c, ok := cache[rel]; ok && c.Size == size && c.Mtime == mtime && c.SHA1 == wantSHA {
				plan.Ready = append(plan.Ready, f)
				plan.Trusted++
				continue
			}
		}
		if verifyHash && wantSHA != "" {
			got, herr := netx.Sha1File(dest)
			if herr != nil {
				plan.Errors = append(plan.Errors, rel+": "+herr.Error())
				plan.Download = append(plan.Download, f)
				plan.BytesNeeded += f.Size
				continue
			}
			plan.Hashed++
			if got != wantSHA {
				plan.Download = append(plan.Download, f)
				plan.BytesNeeded += f.Size
				continue
			}
			cache[rel] = CacheEntry{Size: size, Mtime: mtime, SHA1: wantSHA}
		}
		plan.Ready = append(plan.Ready, f)
	}
	// 清单明确要求删的
	for _, rel := range v.Delete {
		dest := filepath.Join(gameDir, filepath.FromSlash(strings.TrimLeft(rel, "/")))
		if _, err := os.Stat(dest); err == nil {
			plan.Delete = append(plan.Delete, rel)
		}
	}
	// 同族旧版本 + 清单外模组
	plan.Stale = StaleSameFamily(v, gameDir)
	plan.Extra = ExtraMods(v, gameDir)
	for _, rel := range append(append([]string{}, plan.Stale...), plan.Extra...) {
		dup := false
		for _, d := range plan.Delete {
			if d == rel {
				dup = true
				break
			}
		}
		if !dup {
			plan.Delete = append(plan.Delete, rel)
		}
	}
	return plan
}

var verRe = regexp.MustCompile(`\d+\.\d+`)

// JarFamily "tacz-neoforge-1.21.1-1.2.0-hotfix.jar" → "tacz-neoforge-"（第一个版本号前的部分）。
func JarFamily(name string) string {
	loc := verRe.FindStringIndex(name)
	if loc == nil || loc[0] == 0 {
		return ""
	}
	return strings.ToLower(strings.TrimRight(name[:loc[0]], "-_ ."))
}

func shippedMods(v *Variant) map[string]bool {
	out := map[string]bool{}
	for _, f := range v.Files {
		rel := strings.ToLower(strings.ReplaceAll(strings.TrimLeft(f.Path, "/"), "\\", "/"))
		if strings.HasPrefix(rel, "mods/") {
			out[rel] = true
		}
	}
	return out
}

// StaleSameFamily mods/ 顶层同族旧版本 jar。
func StaleSameFamily(v *Variant, gameDir string) []string {
	shipped := map[string]string{}
	for _, f := range v.Files {
		rel := strings.ReplaceAll(strings.TrimLeft(f.Path, "/"), "\\", "/")
		if !strings.HasPrefix(rel, "mods/") || strings.Contains(rel[len("mods/"):], "/") {
			continue
		}
		name := rel[len("mods/"):]
		if !strings.HasSuffix(strings.ToLower(name), ".jar") {
			continue
		}
		if fam := JarFamily(name); fam != "" {
			shipped[fam] = name
		}
	}
	if len(shipped) == 0 {
		return nil
	}
	modsDir := filepath.Join(gameDir, "mods")
	ents, err := os.ReadDir(modsDir)
	if err != nil {
		return nil
	}
	var out []string
	for _, e := range ents {
		if e.IsDir() {
			continue
		}
		name := e.Name()
		if !strings.HasSuffix(strings.ToLower(name), ".jar") {
			continue
		}
		fam := JarFamily(name)
		if fam == "" || shipped[fam] == "" || name == shipped[fam] {
			continue
		}
		out = append(out, "mods/"+name)
	}
	sort.Strings(out)
	return out
}

// ExtraMods mods/ 里清单没有的 jar（含 .jar.disabled 与一层子目录）。
func ExtraMods(v *Variant, gameDir string) []string {
	shipped := shippedMods(v)
	modsDir := filepath.Join(gameDir, "mods")
	if st, err := os.Stat(modsDir); err != nil || !st.IsDir() {
		return nil
	}
	var out []string
	var scan func(dir string, depth int)
	scan = func(dir string, depth int) {
		ents, err := os.ReadDir(dir)
		if err != nil {
			return
		}
		for _, e := range ents {
			p := filepath.Join(dir, e.Name())
			if e.IsDir() {
				if depth == 0 {
					scan(p, depth+1)
				}
				continue
			}
			low := strings.ToLower(e.Name())
			if !strings.HasSuffix(low, ".jar") && !strings.HasSuffix(low, ".jar.disabled") {
				continue
			}
			rel, err := filepath.Rel(gameDir, p)
			if err != nil {
				continue
			}
			rel = strings.ReplaceAll(rel, "\\", "/")
			if shipped[strings.ToLower(rel)] {
				continue
			}
			out = append(out, rel)
		}
	}
	scan(modsDir, 0)
	sort.Strings(out)
	return out
}

// MissingMods 清单要求的 mods/ 文件里本地缺哪些。
func MissingMods(v *Variant, gameDir string) []string {
	var out []string
	for _, f := range v.Files {
		rel := strings.ReplaceAll(strings.TrimLeft(f.Path, "/"), "\\", "/")
		if !strings.HasPrefix(rel, "mods/") {
			continue
		}
		if _, err := os.Stat(filepath.Join(gameDir, filepath.FromSlash(rel))); err == nil {
			continue
		}
		out = append(out, rel)
	}
	return out
}
