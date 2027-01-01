package app

import (
	"context"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/auth"
	"cogcraft.top/launcher/internal/logging"
	"cogcraft.top/launcher/internal/manifest"
)

const manifestFetchTimeout = 15 * time.Second

// bootWorker 后台初始化：拉清单（304 条件请求）→ 真算一遍文件计划（可能几十秒 sha1）
// → 置 booted → emit("state")。全程不碰 UI 线程。
func (a *App) bootWorker() {
	t0 := time.Now()
	// 上轮自更新残留（没装成的下载包、旧版本备份可能几 GB）与常驻更新轮询：都丢后台
	go a.cleanupUpdateLeftovers()
	a.StartUpdateWatch()
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	defer cancel()

	// 1) 硬件（带 12h 缓存；Windows 上要起 PowerShell，必须先于清单）
	a.detectHardware()
	// 2) 清单
	mf, err := manifest.Fetch(ctx, ManifestURL, manifestFetchTimeout, a.dataDir, true)
	switch {
	case err != nil:
		a.mu.Lock()
		a.manifestErr = err.Error()
		a.mu.Unlock()
		logging.Warnf("boot", "拉取清单失败: %v", err)
	case manifest.Validate(mf) != nil:
		verr := manifest.Validate(mf)
		a.mu.Lock()
		a.manifestErr = verr.Error()
		a.mu.Unlock()
		logging.Warnf("boot", "清单校验失败: %v", verr)
	default:
		a.mu.Lock()
		a.manifest = mf
		a.manifestErr = ""
		a.mu.Unlock()
		if mf.NotModified {
			logging.Infof("boot", "清单未变（304），用缓存")
		} else {
			logging.Infof("boot", "清单已更新 updated=%s 变体 %d 个", mf.Updated, len(mf.Variants))
		}
	}
	a.refreshPlan(true)
	a.loadBench()
	if auth.Load(a.dataDir) != nil {
		go a.RefreshTier(true)
	}
	a.mu.Lock()
	a.booted = true
	a.booting = false
	a.mu.Unlock()
	logging.Infof("boot", "后台初始化完成，用时 %.1fs", time.Since(t0).Seconds())
	a.Emit("state", a.State())
}

// refreshPlan 真算一遍文件计划（verifyHash=true 时真算 sha1），指纹缓存有变化才落盘。
func (a *App) refreshPlan(verifyHash bool) {
	mf := a.EffectiveManifest()
	if mf == nil {
		return
	}
	family := a.VariantFamily()
	if family == "" {
		family = "full"
	}
	vid := a.ResolveVariantID(family, mf)
	v := manifest.PickVariant(mf, vid, a.Tier())
	if v == nil {
		return
	}
	a.mu.RLock()
	cache := copyCache(a.fileCache)
	a.mu.RUnlock()
	plan := manifest.PlanSync(v, a.GameDir(), verifyHash, cache)
	if plan.Hashed > 0 {
		a.mu.Lock()
		a.fileCache = cache
		a.saveCacheLocked()
		a.mu.Unlock()
	}
	if len(plan.Errors) > 0 {
		logging.Warnf("plan", "%d 个文件校验读取失败，已按需重下：%s",
			len(plan.Errors), strings.Join(plan.Errors, " ; "))
	}
}

// replanLight 换模式/变体后调用：先回轻 state（booting=true），重算丢后台，算完 emit("state")。
// 对齐 1.x _replan_light_state —— 切版本时不要在 JS 桥上算 400MB 的 sha1。
func (a *App) replanLight() map[string]any {
	a.mu.Lock()
	if a.replanning {
		a.mu.Unlock()
		st := a.State()
		return st
	}
	a.replanning = true
	a.booted = false
	a.mu.Unlock()
	st := a.State()
	st["booting"] = true
	go func() {
		defer func() {
			a.mu.Lock()
			a.replanning = false
			a.booted = true
			a.mu.Unlock()
			// 兜底：后台线程 panic 也要把 booted 放回去
			if rec := recover(); rec != nil {
				logging.Errorf("replan", "重算 panic: %v", rec)
			}
			a.Emit("state", a.State())
		}()
		a.refreshPlan(true)
	}()
	return st
}

// clearFilecache 换资源目录后指纹缓存不再适用。
func (a *App) clearFilecache() {
	a.mu.Lock()
	a.fileCache = map[string]manifest.CacheEntry{}
	a.saveCacheLocked()
	a.mu.Unlock()
}
