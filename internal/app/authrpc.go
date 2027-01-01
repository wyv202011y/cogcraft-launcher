package app

import (
	"context"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/auth"
	"cogcraft.top/launcher/internal/banstate"
	"cogcraft.top/launcher/internal/delstate"
	"cogcraft.top/launcher/internal/device"
	"cogcraft.top/launcher/internal/logging"
)

// ── 登录态与封禁/注销标记（对齐 1.x 的 _auth_state / ban_info / del_info / _ban_check_now）──

func (a *App) authBase() string { return auth.APIBase(a.EffectiveManifest()) }

// AuthState 界面用登录态：只暴露必要字段，token 不发前端。
func (a *App) AuthState() map[string]any {
	rec := auth.Load(a.dataDir)
	if rec == nil {
		return map[string]any{"logged_in": false}
	}
	name := strings.TrimSpace(rec.PlayerName)
	if name == "" {
		a.mu.RLock()
		name = strings.TrimSpace(a.settings.PlayerName)
		a.mu.RUnlock()
	}
	return map[string]any{
		"logged_in":   true,
		"player_name": name,
		"uuid":        rec.UUID,
		"api":         rec.API,
		"expires_at":  rec.ExpiresAt,
	}
}

func deviceInfo() map[string]string {
	info := device.Info()
	out := map[string]string{"eid": info["eid"], "host": info["host"], "os": info["os"]}
	if full := device.FullEID(); full != "" {
		out["eidFull"] = full
	}
	return out
}

func numVal(v any) int64 {
	if f, ok := v.(float64); ok {
		return int64(f)
	}
	return 0
}

// ApplyBan 写封禁标记（含给玩家看的 message）。
func (a *App) ApplyBan(body map[string]any, message string) map[string]any {
	player := ""
	if rec := auth.Load(a.dataDir); rec != nil {
		player = rec.PlayerName
	}
	info := banstate.Normalize(body, player)
	msg, _ := body["errorMessage"].(string)
	if msg == "" {
		msg = message
	}
	if msg == "" {
		msg = a.BanErrorText(info)
	}
	info["message"] = msg
	banstate.Save(a.dataDir, info)
	logging.Warnf("ban", "已写入封禁标记: %s", msg)
	return info
}

// BanErrorText 把封禁标记拼成给玩家看的处罚信息。
func (a *App) BanErrorText(info map[string]any) string {
	parts := []string{}
	if r, _ := info["reason"].(string); r != "" {
		parts = append(parts, "原因："+r)
	}
	if l, _ := info["level"].(string); l != "" {
		parts = append(parts, "处罚等级："+l)
	}
	u := numVal(info["until"])
	txt := "永久"
	if u != 0 {
		txt = banstate.UntilText(u)
	}
	parts = append(parts, "解封时间："+txt)
	return "账号处于封禁期，无法启动游戏（" + strings.Join(parts, "；") + "）"
}

// DeleteErrorText 注销冷静期文案。
func (a *App) DeleteErrorText(info map[string]any) string {
	iso, _ := info["effective_at_iso"].(string)
	if iso == "" {
		if ms := numVal(info["effective_at"]); ms > 0 {
			iso = time.UnixMilli(ms).Format("2006-01-02 15:04")
		}
	}
	tail := ""
	if iso != "" {
		tail = "到期时间：" + iso + "。"
	}
	return "账号注销冷静期中，无法连接服务器（" + tail + "如需恢复请到账号面板取消注销）"
}

// ClearForeignBan 同一台电脑换号登录：旧账号的封禁标记必须清掉。
func (a *App) ClearForeignBan(player string) {
	m := banstate.LoadRaw(a.dataDir)
	if m == nil {
		return
	}
	owner, _ := m["player"].(string)
	if player != "" && owner != "" && owner != player {
		banstate.Clear(a.dataDir)
		logging.Infof("ban", "旧封禁标记属于 %q，与当前账号 %q 不同 → 已清除", owner, player)
	}
}

// BanCheckNow 登录/注册成功后立刻同步一次封禁与注销状态（失败静默）。
func (a *App) BanCheckNow() {
	rec := auth.Load(a.dataDir)
	if rec == nil || rec.AccessToken == "" {
		return
	}
	base := rec.API
	if base == "" {
		base = a.authBase()
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	res := auth.CheckBan(ctx, base, rec.AccessToken, rec.ClientToken, device.Info()["eid"])
	if banned, ok := res["banned"].(bool); ok {
		if banned {
			body := map[string]any{}
			if b, ok := res["body"].(map[string]any); ok {
				body = b
			}
			a.Emit("ban", a.ApplyBan(body, ""))
		} else {
			if m := banstate.Load(a.dataDir); m != nil {
				banstate.Clear(a.dataDir)
				reason, _ := m["reason"].(string)
				logging.Infof("ban", "服务端已解封，本地标记已清除")
				a.Emit("ban_cleared", map[string]any{"reason": reason})
			}
			oldDel := delstate.Load(a.dataDir)
			if del, _ := res["deleting"].(bool); del {
				eff := numVal(res["delete_effective_at"])
				iso, _ := res["delete_effective_at_iso"].(string)
				dinfo := delstate.Save(a.dataDir, eff, iso)
				if oldDel == nil || numVal(oldDel["effective_at"]) != eff {
					a.Emit("deleting", dinfo)
				}
			} else if oldDel != nil {
				delstate.Clear(a.dataDir)
				a.Emit("deleting_cleared", map[string]any{})
			}
		}
	}
	if w, ok := res["warn"].(map[string]any); ok && w != nil {
		if _, has := w["warn_id"]; has {
			a.Emit("warn", w)
		}
	}
}

// RefreshTier 向认证服问档位（拉不到保持原值，不刷 tier_at）。
//
// 对齐 1.x refresh_tier 的三件副作用（缺了它们测试模式就进不去/退不出）：
//   - 档位回落 normal：同时把测试模式收回、清指纹缓存、清掉「手动退回」标记；
//   - 档位刚升到 beta/admin（之前不是、且 tier_at>0、玩家没手动退回）：自动切进测试模式并 emit("tier")；
//   - 档位或模式有变化时 emit("tier", {tier, mode, auto_test})，界面据此重画/提示。
func (a *App) RefreshTier(force bool) string {
	now := time.Now().Unix()
	a.mu.RLock()
	tier := normTier(a.settings.Tier)
	tierAt := a.settings.TierAt
	a.mu.RUnlock()
	if !force && now-tierAt < 6*3600 {
		return tier
	}
	rec := auth.Load(a.dataDir)
	if rec == nil {
		return tier
	}
	base := rec.API
	if base == "" {
		base = a.authBase()
	}
	got := auth.FetchTier(context.Background(), base, rec.AccessToken, 6*time.Second)
	if got == "" {
		// 拉不到：保持原值，并且**不刷 tier_at** —— 记成"问过了"会让位一次
		// 网络抖动换来 6 小时看不到新档位，那才是真坑。
		return tier
	}
	var auto, clearCache, downgraded bool
	a.mu.Lock()
	prev := normTier(a.settings.Tier)
	if got != prev {
		logging.Infof("tier", "%s → %s", prev, got)
	}
	a.settings.Tier = got
	if got == "normal" {
		// 档位掉了就把测试模式一起收回去，别留个进不去的状态；
		// 顺便清掉「手动退回」的旧标记，否则下次重发档位会被它一直挡住。
		if a.settings.Mode == "test" {
			a.settings.Mode = "normal"
			clearCache = true
			downgraded = true
		}
		a.settings.AutoTestOptOut = false
	} else if (prev != "beta" && prev != "admin") &&
		a.settings.TierAt > 0 && !a.settings.AutoTestOptOut {
		// 档位**刚升上来**：直接切进测试模式（玩家在后台开完就不用再点一遍）。
		// 只在「升」这一下切 —— 每次刷新都切会把玩家手动退回的常规又拽回测试服。
		// tier_at>0 才算「升」：这台机器第一次拉档位（刚装/刚登录）不擅自切，
		// 否则新到的 beta 玩家一登录就被扔进会回档的测试服，还白下 465MB。
		if a.settings.Mode != "test" {
			a.settings.Mode = "test"
			clearCache = true
			auto = true
		}
	}
	a.settings.TierAt = now
	a.saveSettingsLocked()
	a.mu.Unlock()
	if clearCache {
		a.clearFilecache()
	}
	if downgraded {
		logging.Infof("tier", "档位回落 normal，测试模式已关闭")
	}
	if auto {
		logging.Infof("tier", "档位升到 %s，已自动切到测试模式，资源目录 %s", got, a.GameDir())
	}
	if auto || got != prev {
		// 通知界面重画：切换条要冒出来、文件计划要按新变体重算
		a.Emit("tier", map[string]any{"tier": got, "mode": a.Mode(), "auto_test": auto})
	}
	return a.Tier()
}

// ── RPC 方法的实现 ──

func (a *App) AuthRegister(username, password string) map[string]any {
	ctx, cancel := context.WithTimeout(context.Background(), 40*time.Second)
	defer cancel()
	base := a.authBase()
	user := strings.TrimSpace(username)
	reg, err := auth.Register(ctx, base, user, password)
	if err != nil {
		if ae, ok := err.(*auth.AuthError); ok && ae.Banned() {
			info := a.ApplyBan(ae.Body, ae.Message)
			msg, _ := info["message"].(string)
			return map[string]any{"ok": false, "error": msg, "banned": true, "ban": info}
		}
		logging.Warnf("auth", "注册失败: %v", err)
		return map[string]any{"ok": false, "error": err.Error()}
	}
	resp, err := auth.Login(ctx, base, user, password, deviceInfo())
	if err != nil {
		logging.Warnf("auth", "注册后登录失败: %v", err)
		return map[string]any{"ok": false, "error": err.Error()}
	}
	name, _ := reg["name"].(string)
	if name == "" {
		name = user
	}
	auth.Save(a.dataDir, base, resp)
	a.mu.Lock()
	a.settings.PlayerName = name
	a.settings.PlayerNameSet = true
	a.saveSettingsLocked()
	a.mu.Unlock()
	logging.Infof("auth", "注册并登录成功: %s", name)
	a.ClearForeignBan(name)
	delstate.Clear(a.dataDir)
	a.BanCheckNow()
	go a.RefreshTier(true)
	return map[string]any{"ok": true, "state": a.AuthState()}
}

func (a *App) AuthLogin(username, password string) map[string]any {
	ctx, cancel := context.WithTimeout(context.Background(), 40*time.Second)
	defer cancel()
	base := a.authBase()
	user := strings.TrimSpace(username)
	resp, err := auth.Login(ctx, base, user, password, deviceInfo())
	if err != nil {
		if ae, ok := err.(*auth.AuthError); ok && ae.Banned() {
			info := a.ApplyBan(ae.Body, ae.Message)
			msg, _ := info["message"].(string)
			return map[string]any{"ok": false, "error": msg, "banned": true, "ban": info}
		}
		logging.Warnf("auth", "登录失败: %v", err)
		return map[string]any{"ok": false, "error": err.Error()}
	}
	rec := auth.Save(a.dataDir, base, resp)
	a.mu.Lock()
	name := rec.PlayerName
	if name == "" {
		name = user
	}
	a.settings.PlayerName = name
	a.settings.PlayerNameSet = true
	a.saveSettingsLocked()
	a.mu.Unlock()
	logging.Infof("auth", "登录成功: %s", rec.PlayerName)
	a.ClearForeignBan(rec.PlayerName)
	delstate.Clear(a.dataDir)
	a.BanCheckNow()
	go a.RefreshTier(true)
	return map[string]any{"ok": true, "state": a.AuthState()}
}

func (a *App) AuthLogout() map[string]any {
	auth.Clear(a.dataDir)
	delstate.Clear(a.dataDir)
	a.mu.Lock()
	a.settings.Tier = "normal"
	a.settings.TierAt = 0
	a.settings.Mode = "normal"
	a.saveSettingsLocked()
	a.mu.Unlock()
	logging.Infof("auth", "已退出登录，档位与模式已重置")
	return map[string]any{"ok": true, "state": a.AuthState()}
}

func (a *App) AuthDeleteAccount() map[string]any {
	rec := auth.Load(a.dataDir)
	if rec == nil {
		return map[string]any{"ok": false, "error": "先登录。"}
	}
	base := rec.API
	if base == "" {
		base = a.authBase()
	}
	ctx, cancel := context.WithTimeout(context.Background(), 25*time.Second)
	defer cancel()
	r := auth.DeleteAccount(ctx, base, rec.AccessToken, rec.ClientToken)
	if ok, _ := r["ok"].(bool); ok {
		a.BanCheckNow()
	}
	return r
}

func (a *App) AuthCancelDelete() map[string]any {
	rec := auth.Load(a.dataDir)
	if rec == nil {
		return map[string]any{"ok": false, "error": "先登录。"}
	}
	base := rec.API
	if base == "" {
		base = a.authBase()
	}
	ctx, cancel := context.WithTimeout(context.Background(), 25*time.Second)
	defer cancel()
	r := auth.CancelDelete(ctx, base, rec.AccessToken, rec.ClientToken)
	if ok, _ := r["ok"].(bool); ok {
		delstate.Clear(a.dataDir)
		a.BanCheckNow()
	}
	return r
}

func (a *App) AuthWarnAck(warnID int) map[string]any {
	rec := auth.Load(a.dataDir)
	if rec == nil {
		return map[string]any{"ok": false, "error": "先登录。"}
	}
	base := rec.API
	if base == "" {
		base = a.authBase()
	}
	ctx, cancel := context.WithTimeout(context.Background(), 25*time.Second)
	defer cancel()
	return auth.WarnAck(ctx, base, rec.AccessToken, rec.ClientToken, warnID)
}

func (a *App) AuthBindCode() map[string]any {
	rec := auth.Load(a.dataDir)
	if rec == nil {
		return map[string]any{"ok": false, "error": "先登录。"}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 25*time.Second)
	defer cancel()
	body, err := auth.BindCode(ctx, a.authBase(), rec.AccessToken)
	if err != nil {
		return map[string]any{"ok": false, "error": err.Error()}
	}
	out := map[string]any{"ok": true}
	for k, v := range body {
		out[k] = v
	}
	return out
}

func (a *App) AuthBindStatus() map[string]any {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	rec := auth.EnsureValid(ctx, a.dataDir, a.manifest)
	if rec == nil {
		return map[string]any{"ok": false, "error": "登录已过期，请重新登录。", "need_login": true}
	}
	base := a.authBase()
	body, err := auth.GetJSON(ctx, base+"/bind/status", rec.AccessToken)
	if err != nil {
		ae, _ := err.(*auth.AuthError)
		if ae != nil && ae.Status == 403 {
			return map[string]any{"ok": false, "error": "登录已过期，请重新登录。", "need_login": true}
		}
		logging.Warnf("auth", "查询绑定状态失败: %v", err)
		return map[string]any{"ok": false, "error": err.Error()}
	}
	out := map[string]any{"ok": true}
	for k, v := range body {
		out[k] = v
	}
	return out
}
