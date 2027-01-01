package app

import (
	"net"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"cogcraft.top/launcher/internal/banstate"
	"cogcraft.top/launcher/internal/delstate"
	"cogcraft.top/launcher/internal/jvm"
	"cogcraft.top/launcher/internal/manifest"
	"cogcraft.top/launcher/internal/platform"
	"cogcraft.top/launcher/internal/store"
)

// probeCache TCP 探活缓存（60 秒 TTL，避免每次 state() 都白等超时）。
var (
	probeMu    sync.Mutex
	probeCache = map[string]probeHit{}
)

type probeHit struct {
	at time.Time
	ok bool
}

const probeTTL = 60 * time.Second

// ProbeAddr TCP 探一下 host:port 通不通（内网/公网二选一时用，纯读取）。
func ProbeAddr(addr string, timeout time.Duration) bool {
	if addr == "" {
		return false
	}
	if timeout <= 0 {
		timeout = 1200 * time.Millisecond
	}
	now := time.Now()
	probeMu.Lock()
	if h, ok := probeCache[addr]; ok && now.Sub(h.at) < probeTTL {
		probeMu.Unlock()
		return h.ok
	}
	probeMu.Unlock()
	ok := false
	if c, err := net.DialTimeout("tcp", addr, timeout); err == nil {
		_ = c.Close()
		ok = true
	}
	probeMu.Lock()
	probeCache[addr] = probeHit{at: now, ok: ok}
	probeMu.Unlock()
	return ok
}

func clearProbe(addr string) {
	probeMu.Lock()
	delete(probeCache, addr)
	probeMu.Unlock()
}

// ServerChoice 这次到底连哪个地址：手填 > 内网（探活通才用）> 清单公网地址。
func (a *App) ServerChoice() map[string]any {
	mf := a.EffectiveManifest()
	srv := manifest.Server{}
	if mf != nil {
		srv = mf.Server
	}
	a.mu.RLock()
	manual := strings.TrimSpace(a.settings.ServerAddress)
	a.mu.RUnlock()
	pub := srv.Address
	lan := srv.AddressLan
	base := map[string]any{
		"name": srv.Name, "auto_join": srv.AutoJoin,
		"address_public": pub, "address_lan": lan,
	}
	if manual != "" {
		base["address"] = manual
		base["source"] = "manual"
		return base
	}
	if lan != "" && lan != pub && ProbeAddr(lan, 1200*time.Millisecond) {
		base["address"] = lan
		base["source"] = "lan"
		return base
	}
	base["address"] = pub
	base["source"] = "public"
	return base
}

func copyCache(in map[string]manifest.CacheEntry) map[string]manifest.CacheEntry {
	out := make(map[string]manifest.CacheEntry, len(in))
	for k, v := range in {
		out[k] = v
	}
	return out
}

func ptrStr(p *string) string {
	if p == nil {
		return ""
	}
	return *p
}

// State 界面渲染需要的全部数据（字段名与 1.x state() 对齐）。
// 未移植模块（硬件评分/内存推荐/认证/封禁/自更新）先给空值，界面照常渲染。
func (a *App) State() map[string]any {
	a.mu.RLock()
	st := *a.settings
	hw := a.hw
	hwReady := a.hwReady
	benchRes := a.benchRes
	booted := a.booted
	mfErr := a.manifestErr
	updRes := a.updRes
	updChecking := a.updChecking
	a.mu.RUnlock()

	mf := a.EffectiveManifest()
	tier := a.Tier()
	autoVariant, autoReason := "full", ""
	if hwReady {
		autoVariant, autoReason = jvm.RecommendVariant(hw, benchRes)
	}
	family := a.VariantFamily()
	if family == "" {
		family = autoVariant
	}
	variantID := a.ResolveVariantID(family, mf)
	if variantID == "" {
		variantID = autoVariant
	}

	rec := map[string]any{}
	if booted && hwReady {
		rec = jvm.Recommend(hw, family, st.MemoryMB, benchRes)
	}
	hwText := ""
	if hwReady {
		hwText = jvm.Describe(hw)
	}
	hwVal := any(map[string]any{})
	if hwReady {
		hwVal = hw
	}
	var banVal, delVal any
	if m := banstate.Load(a.dataDir); m != nil {
		banVal = m
	}
	if m := delstate.Load(a.dataDir); m != nil {
		delVal = m
	}
	var benchVal any = map[string]any{}
	if benchRes != nil {
		benchVal = benchRes
	}

	variants := []manifest.VariantSummary{}
	if mf != nil {
		variants = manifest.Summary(mf, tier)
	}

	// 文件计划（校验可能很慢：真算 sha1 的地方放后台 boot；这里读缓存所以快）
	plan := manifest.Plan{}
	if mf != nil && booted {
		if v := manifest.PickVariant(mf, variantID, tier); v != nil {
			a.mu.RLock()
			cache := copyCache(a.fileCache)
			a.mu.RUnlock()
			plan = manifest.PlanSync(v, a.GameDir(), false, cache)
			if plan.Hashed > 0 {
				a.mu.Lock()
				for k, ce := range cache {
					a.fileCache[k] = ce
				}
				a.saveCacheLocked()
				a.mu.Unlock()
			}
		}
	}

	javaPath := ""
	usingBundled := false
	if j, err := store.FindJava(ptrStr(st.JavaPath)); err == nil {
		javaPath = j
		usingBundled = j == store.BundledJava() && j != ""
	}

	links := map[string]string{}
	if mf != nil {
		for k, v := range mf.Links {
			if s, ok := v.(string); ok && strings.HasPrefix(strings.ToLower(strings.TrimSpace(s)), "https://") {
				links[k] = s
			}
		}
	}

	ml := manifest.Modloader{}
	mc := manifest.Minecraft{}
	var serverNotice string
	if mf != nil {
		ml = mf.Modloader
		mc = mf.Minecraft
	}
	if a.Mode() == "test" && mf != nil && mf.ServerTest != nil {
		serverNotice = mf.ServerTest.Notice
	}

	gameDirDefault := filepath.Join(a.dataDir, "client")
	gd := a.GameDir()
	baseSel := ptrStr(st.GameDir)
	if baseSel == "" {
		baseSel = gameDirDefault
	}
	custom := filepath.Clean(baseSel) != filepath.Clean(gameDirDefault)

	out := map[string]any{
		"hardware":       hwVal,
		"hardware_text":  hwText,
		"ban":            banVal,
		"ban_expired":    nil,
		"deleting":       delVal,
		"variants":       variants,
		"variant":        variantID,
		"variant_family": family,
		"variant_auto":   autoVariant,
		"variant_reason": autoReason,
		"bench":          benchVal,
		"memory":         rec,
		"pending": map[string]any{
			"files":    len(plan.Download),
			"bytes":    plan.BytesNeeded,
			"removed":  len(plan.Delete),
			"verified": len(plan.Ready),
			"trusted":  plan.Trusted,
		},
		"app_version":     Version,
		"mode":            a.Mode(),
		"installed":       a.LoaderReady(),
		"tier":            tier,
		"game_dir":        gd,
		"can_choose_dir":  platform.IsWindows(),
		"game_dir_custom": custom,
		"update":          updRes,
		"update_checking": updChecking,
		"server":          a.ServerChoice(),
		"manifest_error":  mfErr,
		"offline":         mf != nil && mf.Offline,
		"java":            map[string]any{"path": nilIfEmpty(javaPath), "bundled": usingBundled},
		"settings":        st,
		"data_dir":        a.dataDir,
		"data_in_app":     store.InBundle(),
		"modloader":       ml,
		"minecraft":       mc,
		"auth":            a.AuthState(),
		"links":           links,
		"launch_count":    st.LaunchCount,
		// 赞助引导：真启动过 10 次以上、还没弹过、清单里下发了 donate 地址，三条缺一不可
		"donate_prompt": !st.DonatePrompted && st.LaunchCount >= 10 && links["donate"] != "",
		"server_notice": serverNotice,
		"booting":       !booted,
		"booted":        booted,
	}
	return out
}

func nilIfEmpty(s string) any {
	if s == "" {
		return nil
	}
	return s
}

func (a *App) saveCacheLocked() {
	manifest.SaveCache(filepath.Join(a.dataDir, "filecache.json"), "", a.fileCache)
}

// CachePath 指纹缓存路径（测试/清理用）。
func (a *App) CachePath() string { return filepath.Join(a.dataDir, "filecache.json") }
