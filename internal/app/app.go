// Package app 是启动器后端的大脑：设置/清单/变体解析/RPC 分发/事件与后台任务。
// 对应 1.x 的 app.py::Api（把桥从 pywebview 换成 Wails v3 的 RPC）。
//
// 铁律（docs/plans/2027-01-01-go-rewrite-plan.md §九）：
//   - 每个 RPC handler 只做能立刻做完的事；重活一律 `a.jobs.Start(key, fn)` 或 go func；
//   - 事件先落进可轮询的 Events 状态，再尝试推送（推送失败/没窗口都不影响功能）；
//   - 任何网络/磁盘重活都带 ctx。
package app

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"sync"

	"cogcraft.top/launcher/internal/bench"
	"cogcraft.top/launcher/internal/crash"
	"cogcraft.top/launcher/internal/hardware"
	"cogcraft.top/launcher/internal/logging"
	"cogcraft.top/launcher/internal/manifest"
	"cogcraft.top/launcher/internal/store"
	"cogcraft.top/launcher/internal/update"
)

// Version 启动器版本（构建时可用 ldflags 覆盖：-X cogcraft.top/launcher/internal/app.Version=...）。
var Version = "2.0.0-dev"

// 固定地址（与 1.x app.py 顶部常量对齐）。
const (
	ManifestURL     = "https://www.cogcraft.top/client/manifest.json"
	LauncherMetaURL = "https://www.cogcraft.top/client/launcher/latest.json"
)

// App 是绑定给前端的服务对象（Wails 侧只暴露 RPC 方法）。
type App struct {
	mu sync.RWMutex

	dataDir  string
	settings *store.Settings
	hw       hardware.Report
	hwReady  bool // 硬件探测已经做过（state 里 hardware_text 等据此决定给不给）

	// 清单与指纹缓存
	manifest    *manifest.Manifest
	manifestErr string
	fileCache   map[string]manifest.CacheEntry

	// 后台初始化状态（bootstrap → boot_worker）
	booted      bool
	booting     bool
	bootStarted bool
	replanning  bool

	events *Events
	jobs   *Jobs

	emitFn func(kind string, payload map[string]any)

	// 运行期：单并发闸门（准备/启动任务）+ 安装取消
	busy      bool
	runCancel context.CancelFunc

	// 性能实测（来自 settings.bench，硬件指纹对得上才算数）
	benchRes     *bench.Result
	benchRunning bool

	// 原生对话框（由桌面外壳注入；nil = 无窗口/测试环境）
	dialogs Dialogs

	// 游戏进程在跑（Busy 判据之一）
	gameRunning bool

	// 启动器更新检查状态（对齐 1.x self.update / update_checking）
	updRes      map[string]any
	updChecking bool
	updLa       *update.LauncherUpdate

	// 自更新进度（对齐 1.x su_state）与常驻轮询线程
	suState     map[string]any
	suRunning   bool
	watchOn     bool
	watchCancel context.CancelFunc

	// 最近一次崩溃现场（export_crash_log 用）
	lastCrash *crash.Export
}

// New 初始化后端（不联网、不阻塞）。
func New(dataDir string) *App {
	if dataDir == "" {
		dataDir = store.DataDir()
	}
	a := &App{
		dataDir:   dataDir,
		settings:  store.LoadSettings(dataDir),
		fileCache: manifest.LoadCache(filepath.Join(dataDir, "filecache.json")),
		events:    &Events{},
		jobs:      NewJobs(),
	}
	return a
}

// SetEmitter 由外壳（Wails 窗口）注入「推事件到 JS」的回调；nil = 只靠 poll()。
func (a *App) SetEmitter(fn func(kind string, payload map[string]any)) {
	a.mu.Lock()
	a.emitFn = fn
	a.mu.Unlock()
}

// DataDir 数据目录。
func (a *App) DataDir() string { return a.dataDir }

// Settings 返回当前设置快照的 JSON 安全副本。
func (a *App) Settings() *store.Settings {
	a.mu.RLock()
	defer a.mu.RUnlock()
	cp := *a.settings
	return &cp
}

func (a *App) saveSettingsLocked() {
	if err := store.SaveSettings(a.dataDir, a.settings); err != nil {
		logging.Warnf("settings", "保存设置失败: %v", err)
	}
}

// ── 模式 / 档位 / 变体（对齐 1.x 的 mode()/tier()/variant_family()/resolve_variant_id()）──

// normTier 归一档位：未知值一律按 normal（对齐 1.x tier()，防手改 settings.json）。
func normTier(t string) string {
	switch strings.ToLower(strings.TrimSpace(t)) {
	case "beta", "admin":
		return strings.ToLower(strings.TrimSpace(t))
	}
	return "normal"
}

func (a *App) Tier() string {
	a.mu.RLock()
	t := a.settings.Tier
	a.mu.RUnlock()
	return normTier(t)
}

// Mode 当前真正生效的模式：档位不够/清单没 server_test 一律回落 normal。
func (a *App) Mode() string {
	a.mu.RLock()
	want := strings.ToLower(strings.TrimSpace(a.settings.Mode))
	tier := normTier(a.settings.Tier)
	mf := a.manifest
	a.mu.RUnlock()
	if want == "test" && (tier == "beta" || tier == "admin") {
		if mf != nil && mf.ServerTest != nil && mf.ServerTest.Address != "" {
			return "test"
		}
	}
	return "normal"
}

// EffectiveManifest 当前模式实际生效的清单：测试模式把 server/modloader 换成 server_test。
// 返回浅拷贝（不修改缓存里的清单）。
func (a *App) EffectiveManifest() *manifest.Manifest {
	a.mu.RLock()
	mf := a.manifest
	mode := strings.ToLower(strings.TrimSpace(a.settings.Mode))
	tier := normTier(a.settings.Tier)
	a.mu.RUnlock()
	if mf == nil {
		return nil
	}
	if mode != "test" || (tier != "beta" && tier != "admin") || mf.ServerTest == nil {
		return mf
	}
	ts := mf.ServerTest
	if ts.Address == "" {
		return mf
	}
	out := *mf
	out.Server = manifest.Server{Name: ts.Name, Address: ts.Address, AddressLan: ts.AddressLan, AutoJoin: ts.AutoJoin}
	out.Modloader = mf.Modloader
	if ts.Modloader != nil && strings.TrimSpace(ts.Modloader.Version) != "" {
		out.Modloader.Version = strings.TrimSpace(ts.Modloader.Version)
		// 版本变了，旧安装器地址与 sha1 必须丢掉（错的 sha1 比没有更糟）
		out.Modloader.InstallerURL = ""
		out.Modloader.InstallerSHA1 = ""
	}
	out.Notice = ts.Notice
	if ts.Modloader != nil && ts.Modloader.Version != "" && ts.Modloader.Type == "" {
		out.Modloader.Type = mf.Modloader.Type
	}
	return &out
}

// GameDir 当前模式的资源目录（测试模式 = 同级的 <base>-test）。
func (a *App) GameDir() string {
	a.mu.RLock()
	st := *a.settings
	a.mu.RUnlock()
	base := ""
	if st.GameDir != nil {
		base = *st.GameDir
	}
	if base == "" {
		base = filepath.Join(a.dataDir, "client")
	}
	base = store.FixDriveRelative(base)
	if a.Mode() != "test" {
		return base
	}
	return strings.TrimRight(base, `/\`) + "-test"
}

// VariantFamily 玩家选的是哪个系列（full / simple；test- 前缀只是模式）。
func (a *App) VariantFamily() string {
	a.mu.RLock()
	v := ""
	if a.settings.Variant != nil {
		v = *a.settings.Variant
	}
	a.mu.RUnlock()
	v = strings.TrimSpace(v)
	return strings.TrimPrefix(v, "test-")
}

// ResolveVariantID 把系列按模式解析成清单里真实的变体 id（test 模式要 test-<系列>）。
func (a *App) ResolveVariantID(family string, mf *manifest.Manifest) string {
	if mf == nil {
		mf = a.EffectiveManifest()
	}
	if family == "" {
		family = a.VariantFamily()
	}
	family = strings.TrimSpace(family)
	if family == "" {
		return ""
	}
	plain := strings.TrimPrefix(family, "test-")
	if mf == nil {
		return family
	}
	has := func(id string) bool {
		for i := range mf.Variants {
			if mf.Variants[i].ID == id {
				return true
			}
		}
		return false
	}
	if a.Mode() == "test" {
		if tid := "test-" + plain; has(tid) {
			return tid
		}
	} else if has(plain) {
		return plain
	}
	return family
}

// LoaderID 加载器 id（如 neoforge-21.1.268）。
func (a *App) LoaderID() string {
	mf := a.EffectiveManifest()
	if mf == nil {
		return ""
	}
	t := mf.Modloader.Type
	if t == "" {
		t = "neoforge"
	}
	return t + "-" + mf.Modloader.Version
}

// LoaderReady 加载器版本 json 在不在（界面据此决定「开始准备」还是「进入游戏」）。
func (a *App) LoaderReady() bool {
	mf := a.EffectiveManifest()
	if mf == nil || strings.TrimSpace(mf.Modloader.Version) == "" {
		return true
	}
	vid := a.LoaderID()
	p := filepath.Join(a.GameDir(), "versions", vid, vid+".json")
	_, err := os.Stat(p)
	return err == nil
}

// ── 事件 ──

// Emit 记事件（可被 poll() 取走）并尝试即时推给前端（失败不影响）。
func (a *App) Emit(kind string, payload map[string]any) {
	if payload == nil {
		payload = map[string]any{}
	}
	a.events.Emit(kind, payload)
	if kind == "error" {
		if t, ok := payload["text"].(string); ok {
			logging.Errorf("error", "%s", t)
		}
	}
	a.mu.RLock()
	fn := a.emitFn
	a.mu.RUnlock()
	if fn != nil {
		fn(kind, payload)
	}
}

// Poll 返回最后一次事件（前端 300ms 轮询兜底）。
func (a *App) Poll() map[string]any { return a.events.Snapshot() }

// ── 启动准备（重活丢后台，绝不阻塞 bootstrap）──

// Bootstrap 立刻返回轻量 state（booting=true），重活丢后台；完成后 emit("state")。
func (a *App) Bootstrap() map[string]any {
	a.mu.Lock()
	a.booting = true
	booted := a.booted
	a.mu.Unlock()
	st := a.State()
	st["booting"] = !booted
	a.startBootHeavy()
	return st
}

// Booted 后台初始化做完了没有。
func (a *App) Booted() bool {
	a.mu.RLock()
	defer a.mu.RUnlock()
	return a.booted
}

func (a *App) startBootHeavy() {
	a.mu.Lock()
	if a.booting && a.bootStarted {
		a.mu.Unlock()
		return
	}
	a.bootStarted = true
	a.mu.Unlock()
	go a.bootWorker()
}
