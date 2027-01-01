package app

import (
	"io"
	"os"
	"path/filepath"
	"strings"

	"cogcraft.top/launcher/internal/hardware"
	"cogcraft.top/launcher/internal/logging"
	"cogcraft.top/launcher/internal/manifest"
	"cogcraft.top/launcher/internal/platform"
	"cogcraft.top/launcher/internal/store"
)

// ── 资源目录（choose_game_dir / set_game_dir，对齐 1.x app.py 同名方法）──

// ChooseGameDir 弹系统目录选择框，只返回选择结果，不改任何设置。
func (a *App) ChooseGameDir() map[string]any {
	if !platform.IsWindows() {
		return map[string]any{"error": "这个版本只在 Windows 上支持改位置"}
	}
	if a.Busy() {
		return map[string]any{"error": "正在下载或游戏进行中，等结束后再改"}
	}
	d := a.dialog()
	if d == nil {
		return map[string]any{"error": "没有可用的目录选择框：窗口还没准备好"}
	}
	gd := a.GameDir()
	start := filepath.Dir(gd)
	if fi, err := os.Stat(start); err != nil || !fi.IsDir() {
		start = ""
	}
	// 弹框在后台任务里做：对话框可能等玩家几十秒，别压住 RPC 通道
	return a.jobs.Start("choose_game_dir", func() (any, error) {
		picked, canceled, err := d.PickFolder("选择 cogcraft 资源目录", start)
		if err != nil {
			return map[string]any{"error": "打不开目录选择框：" + err.Error()}, nil
		}
		if canceled || picked == "" {
			return map[string]any{"cancel": true}, nil
		}
		return map[string]any{"dir": picked}, nil
	})
}

// SetGameDir 把资源目录换到 path（后台任务，前端 waitJob 等结果）。
//
// 规则（界面不做判断）：
//
//	· 选普通文件夹 → 用它的 cogcraft-client/ 子目录，避免选到盘根/桌面直接铺一地
//	· 老目录有文件、新的是空的 → 整目录搬过去（同盘等于改名，很快；跨盘是复制）
//	· 搬不动 / 新位置已有文件 → 不搬，按新位置对齐（缺的还是重下）
func (a *App) SetGameDir(path string) map[string]any {
	return a.jobs.Start("set_game_dir", func() (any, error) {
		return a.setGameDirNow(path), nil
	})
}

func (a *App) setGameDirNow(path string) map[string]any {
	if !platform.IsWindows() {
		return map[string]any{"error": "这个版本只在 Windows 上支持改位置"}
	}
	if a.Busy() {
		return map[string]any{"error": "正在下载或游戏进行中，等结束后再改"}
	}
	raw := strings.TrimSpace(strings.Trim(strings.TrimSpace(path), `"`))
	if raw == "" {
		return map[string]any{"error": "没选目录"}
	}
	target := store.TargetGameDir(raw)
	if target == "" {
		return map[string]any{"error": "没选目录"}
	}
	a.mu.RLock()
	oldBase := ""
	if a.settings.GameDir != nil {
		oldBase = *a.settings.GameDir
	}
	a.mu.RUnlock()
	if oldBase == "" {
		oldBase = filepath.Join(a.dataDir, "client")
	}
	oldAbs, _ := filepath.Abs(oldBase)
	newAbs, _ := filepath.Abs(target)
	oldDir := oldAbs
	newDir := newAbs
	if a.Mode() == "test" {
		oldDir = strings.TrimRight(oldDir, `/\`) + "-test"
		newDir = strings.TrimRight(newDir, `/\`) + "-test"
	}
	if filepath.Clean(newDir) == filepath.Clean(oldDir) {
		return a.State()
	}
	if err := os.MkdirAll(newDir, 0o755); err != nil {
		return map[string]any{"error": "这个位置没法写入（可能要管理员权限）：" + err.Error()}
	}
	probe := filepath.Join(newDir, ".cogcraft-write-test")
	if err := os.WriteFile(probe, []byte("ok"), 0o644); err != nil {
		return map[string]any{"error": "这个位置没法写入（可能要管理员权限）：" + err.Error()}
	}
	_ = os.Remove(probe)
	if mb := hardware.FreeMB(newDir); mb != nil && *mb > 0 && *mb < 3*1024 {
		return map[string]any{"error": "这个位置只剩 " + itoa(*mb/1024) + " GB，完整安装需要 3~5 GB"}
	}

	note := "已换到新位置，之前没下过的文件会自动重下"
	hasOld := dirHasEntries(oldDir)
	if hasOld {
		if !dirHasEntries(newDir) {
			// 先把刚建出来的空目录收掉，再整目录改名（同盘瞬时）
			_ = os.Remove(newDir)
			if err := os.Rename(oldDir, newDir); err == nil {
				note = "已把之前下载的文件搬过来了"
			} else {
				logging.Warnf("gamedir", "搬移失败，改为新位置重新下载: %v", err)
				note = "老文件没搬动（可能被占用），会在新位置重新下载"
				_ = os.MkdirAll(newDir, 0o755)
			}
		} else {
			note = "新位置本来就有客户端文件，直接用这一份（老位置的文件没动，可以自己删）"
		}
	}
	if !dirHasEntries(newDir) {
		_ = os.MkdirAll(newDir, 0o755)
	}

	a.mu.Lock()
	a.settings.GameDir = &target
	a.fileCache = map[string]manifest.CacheEntry{}
	a.saveSettingsLocked()
	a.mu.Unlock()
	a.clearFilecache()
	logging.Infof("gamedir", "资源目录 → %s（%s）", a.GameDir(), note)
	// 磁盘类型/剩余空间跟着换到新盘
	a.detectHardware()
	st := a.State()
	st["gamedir_note"] = note
	return st
}

func (a *App) Busy() bool {
	a.mu.RLock()
	defer a.mu.RUnlock()
	return a.busy || a.gameRunning
}

func dirHasEntries(dir string) bool {
	ents, err := os.ReadDir(dir)
	return err == nil && len(ents) > 0
}

func itoa(n int) string {
	if n == 0 {
		return "0"
	}
	neg := n < 0
	if neg {
		n = -n
	}
	var b [20]byte
	i := len(b)
	for n > 0 {
		i--
		b[i] = byte('0' + n%10)
		n /= 10
	}
	if neg {
		i--
		b[i] = '-'
	}
	return string(b[i:])
}

// ── 光影 / 材质包 / 本地存档 管理（list_resources / import_resource / delete_resource）──

// resLabels 顺序照 1.x（界面按这个顺序画卡片）。
var resLabels = []struct{ id, label string }{
	{"shaderpacks", "光影"},
	{"resourcepacks", "材质包"},
	{"saves", "本地存档"},
}

func resLabelOf(key string) (string, bool) {
	for _, r := range resLabels {
		if r.id == key {
			return r.label, true
		}
	}
	return "", false
}

func pathSize(path string, capBytes int64) int64 {
	if fi, err := os.Stat(path); err == nil && !fi.IsDir() {
		return fi.Size()
	}
	var total int64
	_ = filepath.WalkDir(path, func(_ string, d os.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return nil
		}
		if fi, e := d.Info(); e == nil {
			total += fi.Size()
		}
		if total >= capBytes {
			return filepath.SkipAll
		}
		return nil
	})
	return total
}

// ListResources 列出三个目录的内容（后台任务：走存档目录+算大小是磁盘活）。
func (a *App) ListResources() map[string]any {
	return a.jobs.Start("res_list", func() (any, error) {
		return a.listResourcesNow(), nil
	})
}

func (a *App) listResourcesNow() map[string]any {
	gd := a.GameDir()
	groups := []map[string]any{}
	for _, r := range resLabels {
		d := filepath.Join(gd, r.id)
		items := []map[string]any{}
		if ents, err := os.ReadDir(d); err == nil {
			for _, ent := range ents {
				name := ent.Name()
				if strings.HasPrefix(name, ".") {
					continue
				}
				info, ierr := ent.Info()
				if ierr != nil {
					continue
				}
				items = append(items, map[string]any{
					"name":   name,
					"is_dir": info.IsDir(),
					"size":   pathSize(filepath.Join(d, name), 64<<20),
					"mtime":  info.ModTime().Unix(),
				})
			}
		}
		// 文件夹在前，再按名字（忽略大小写）
		sortResourceItems(items)
		groups = append(groups, map[string]any{
			"id": r.id, "label": r.label, "path": d, "items": items,
		})
	}
	return map[string]any{"ok": true, "groups": groups}
}

func sortResourceItems(items []map[string]any) {
	less := func(a, b map[string]any) bool {
		ad, _ := a["is_dir"].(bool)
		bd, _ := b["is_dir"].(bool)
		if ad != bd {
			return ad
		}
		an, _ := a["name"].(string)
		bn, _ := b["name"].(string)
		return strings.ToLower(an) < strings.ToLower(bn)
	}
	// 简单插入排序足够（目录里几十项）
	for i := 1; i < len(items); i++ {
		for j := i; j > 0 && less(items[j], items[j-1]); j-- {
			items[j], items[j-1] = items[j-1], items[j]
		}
	}
}

// ImportResource 弹文件/文件夹选择框，把选中的光影/材质包/存档加进对应目录（后台任务）。
func (a *App) ImportResource(kind string) map[string]any {
	return a.jobs.Start("res_import", func() (any, error) {
		return a.importResourceNow(kind), nil
	})
}

func (a *App) importResourceNow(kind string) map[string]any {
	key := strings.ToLower(strings.TrimSpace(kind))
	if _, ok := resLabelOf(key); !ok {
		return map[string]any{"ok": false, "error": "未知的资源类型"}
	}
	d := a.dialog()
	if d == nil {
		return map[string]any{"ok": false, "error": "窗口还没就绪"}
	}
	dest := filepath.Join(a.GameDir(), key)
	if err := os.MkdirAll(dest, 0o755); err != nil {
		return map[string]any{"ok": false, "error": "建不了目录：" + err.Error()}
	}
	var sel []string
	var canceled bool
	var err error
	if key == "saves" {
		var one string
		one, canceled, err = d.PickFolder("选择存档文件夹", dest)
		if !canceled && one != "" {
			sel = []string{one}
		}
	} else {
		sel, canceled, err = d.PickFiles("选择要添加的压缩包", dest, []string{"*.zip"}, true)
	}
	if err != nil {
		return map[string]any{"ok": false, "error": "文件选择框打不开：" + err.Error()}
	}
	if canceled || len(sel) == 0 {
		return map[string]any{"ok": false, "cancelled": true}
	}
	added := []string{}
	skipped := []string{}
	for _, src := range sel {
		name := filepath.Base(strings.TrimRight(src, `/\`))
		if name == "" || name == "." || strings.HasPrefix(name, ".") {
			continue
		}
		target := filepath.Join(dest, name)
		n := 1
		for {
			if _, statErr := os.Lstat(target); statErr != nil {
				break
			}
			stem := strings.TrimSuffix(name, filepath.Ext(name))
			ext := filepath.Ext(name)
			target = filepath.Join(dest, stem+" ("+itoa(n)+")"+ext)
			n++
		}
		var cerr error
		if fi, serr := os.Stat(src); serr == nil && fi.IsDir() {
			cerr = copyTree(src, target)
		} else {
			cerr = copyFile(src, target)
		}
		if cerr != nil {
			skipped = append(skipped, name+": "+cerr.Error())
		} else {
			added = append(added, filepath.Base(target))
		}
	}
	logging.Infof("res", "导入 %s: 加 %d 个，跳过 %d 个", key, len(added), len(skipped))
	return map[string]any{"ok": true, "added": added, "skipped": skipped, "list": a.listResourcesNow()}
}

// DeleteResource 删掉 光影/材质包/存档 里的一个条目（只认单层文件名，禁止路径穿越）。
func (a *App) DeleteResource(kind, name string) map[string]any {
	return a.jobs.Start("res_delete", func() (any, error) {
		return a.deleteResourceNow(kind, name), nil
	})
}

func (a *App) deleteResourceNow(kind, name string) map[string]any {
	key := strings.ToLower(strings.TrimSpace(kind))
	if _, ok := resLabelOf(key); !ok {
		return map[string]any{"ok": false, "error": "未知的资源类型"}
	}
	nm := name
	if nm == "" || nm == "." || nm == ".." || strings.ContainsAny(nm, `/\`) || nm != filepath.Base(nm) {
		return map[string]any{"ok": false, "error": "文件名不合法"}
	}
	target := filepath.Join(a.GameDir(), key, nm)
	fi, err := os.Lstat(target)
	if err != nil {
		return map[string]any{"ok": false, "error": "找不到这个文件"}
	}
	if fi.Mode()&os.ModeSymlink == 0 && fi.IsDir() {
		err = platform.RmtreeRetry(target)
	} else {
		err = os.Remove(target)
	}
	if err != nil {
		return map[string]any{"ok": false, "error": "删除失败：" + err.Error()}
	}
	logging.Infof("res", "删除 %s/%s", key, nm)
	return map[string]any{"ok": true, "list": a.listResourcesNow()}
}

// ── 文件复制小工具 ──

func copyFile(src, dst string) error {
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	fi, err := in.Stat()
	if err != nil {
		return err
	}
	out, err := os.OpenFile(dst, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, fi.Mode().Perm())
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, in); err != nil {
		out.Close()
		_ = os.Remove(dst)
		return err
	}
	return out.Close()
}

func copyTree(src, dst string) error {
	if err := os.MkdirAll(dst, 0o755); err != nil {
		return err
	}
	return filepath.WalkDir(src, func(p string, d os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, rerr := filepath.Rel(src, p)
		if rerr != nil {
			return rerr
		}
		if rel == "." {
			return nil
		}
		t := filepath.Join(dst, rel)
		if d.IsDir() {
			return os.MkdirAll(t, 0o755)
		}
		return copyFile(p, t)
	})
}
