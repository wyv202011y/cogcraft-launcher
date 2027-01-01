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
func (a *App) RefreshTier(force bool) string {
	a.mu.RLock()
	tier := a.settings.Tier
	tierAt := a.settings.TierAt
	a.mu.RUnlock()
	if tier == "" {
		tier = "normal"
	}
	if !force && time.Now().Unix()-tierAt < 6*3600 {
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
		return tier
	}
	a.mu.Lock()
	if got != tier {
		logging.Infof("tier", "%s → %s", tier, got)
	}
	a.settings.Tier = got
	a.settings.TierAt = time.Now().Unix()
	a.saveSettingsLocked()
	a.mu.Unlock()
	return got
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
