// Package auth 认证客户端（Go 版 engine/auth.py）：注册 / 登录 / 校验 / 刷新 / 封禁查询 / QQ 绑定。
//
// 约定（与 1.x 完全一致，共用同一个 <数据目录>/auth.json）：
//   - 只存 token，不存密码；auth.json 里 access_token / client_token / player_name / uuid / api / expires_at
//   - 认证服地址来自清单 auth.api；清单没有就回落 DEFAULT_API
//   - 连不上就换内网地址再试一次（家用出口没有 NAT 回环）；4xx/5xx 不换源
//   - 启动参数用 authlib 自带的 -Dminecraft.api.session.host，不用 -javaagent（macOS 上 agent 会弄坏 JVM 编码）
package auth

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/manifest"
	"cogcraft.top/launcher/internal/netx"
	"cogcraft.top/launcher/internal/platform"
)

// DEFAULT_API 清单里没有 auth.api 时的兜底（本地开发）。
const DEFAULT_API = "http://127.0.0.1:8081"

const (
	timeout         = 15 * time.Second
	lanAuthTimeout  = 4 * time.Second
	servicesHostURL = "https://api.minecraftservices.com" // 官方，验签公钥还靠它
)

var httpClient = &http.Client{}

// AuthError 带玩家可读文案的认证失败。
type AuthError struct {
	Message string
	Code    string
	Status  int
	Body    map[string]any
}

func (e *AuthError) Error() string { return e.Message }

// Banned 当前错误是不是封禁。
func (e *AuthError) Banned() bool {
	if e.Code == "COGCRAFT_BANNED" {
		return true
	}
	if b, ok := e.Body["banned"].(bool); ok && b {
		return true
	}
	return false
}

// APIBase 认证服根地址（清单 auth.api，没有就 DEFAULT_API）。
func APIBase(mf *manifest.Manifest) string {
	if mf != nil && mf.Auth != nil {
		if s, ok := mf.Auth["api"].(string); ok {
			if v := strings.TrimRight(strings.TrimSpace(s), "/"); v != "" {
				return v
			}
		}
	}
	return strings.TrimRight(DEFAULT_API, "/")
}

// YggdrasilArgs 让 authlib 走自家认证服的 -D 参数；拿不到地址返回 nil（退化但能启动）。
func YggdrasilArgs(mf *manifest.Manifest) []string {
	api := APIBase(mf)
	if api == "" {
		return nil
	}
	return []string{
		"-Dminecraft.api.session.host=" + api + "/sessionserver",
		"-Dminecraft.api.services.host=" + servicesHostURL,
	}
}

// ── HTTP ──

func readLimited(r io.Reader, n int64) ([]byte, error) {
	var buf bytes.Buffer
	_, err := io.CopyN(&buf, r, n)
	if err != nil && !errors.Is(err, io.EOF) {
		return buf.Bytes(), err
	}
	return buf.Bytes(), nil
}

// doJSON 发一次请求，返回 (HTTP 状态, 解析后的 body（dict / string / ""）)。传输层错误原样返回。
func doJSON(ctx context.Context, method, url string, payload map[string]any, token string, tmo time.Duration) (int, any, error) {
	var body io.Reader
	if payload != nil {
		b, err := json.Marshal(payload)
		if err != nil {
			return 0, nil, err
		}
		body = bytes.NewReader(b)
	} else if method == "POST" {
		body = bytes.NewReader(nil)
	}
	cctx, cancel := context.WithTimeout(ctx, tmo)
	defer cancel()
	req, err := http.NewRequestWithContext(cctx, method, url, body)
	if err != nil {
		return 0, nil, err
	}
	if payload != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	req.Header.Set("Accept", "application/json")
	req.Header.Set("User-Agent", "cogcraft-launcher/2.0")
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	resp, err := httpClient.Do(req)
	if err != nil {
		return 0, nil, err
	}
	defer resp.Body.Close()
	raw, err := readLimited(resp.Body, 1<<20)
	if err != nil && len(raw) == 0 {
		return resp.StatusCode, nil, err
	}
	text := strings.TrimSpace(string(raw))
	if text == "" {
		return resp.StatusCode, "", nil
	}
	var v any
	if json.Unmarshal(raw, &v) == nil {
		return resp.StatusCode, v, nil
	}
	return resp.StatusCode, text, nil
}

// request 带「连不上就换内网地址再试一次」的统一入口。
func request(ctx context.Context, method, url string, payload map[string]any, token string, tmo time.Duration) (int, any, error) {
	status, body, err := doJSON(ctx, method, url, payload, token, tmo)
	if err == nil {
		return status, body, nil
	}
	alt, ok := netx.LanAuthURL(url)
	if !ok {
		return 0, nil, netErr(err)
	}
	status, body, err2 := doJSON(ctx, method, alt, payload, token, lanAuthTimeout)
	if err2 != nil {
		return 0, nil, netErr(err)
	}
	return status, body, nil
}

func netErr(err error) error {
	if errors.Is(err, context.DeadlineExceeded) {
		return &AuthError{Message: "服务器没响应，可能网络不太行，稍后再试。"}
	}
	return &AuthError{Message: fmt.Sprintf("连不上服务器（%v）。检查一下网络，或者稍后再试。", err)}
}

func asMap(body any) map[string]any {
	if m, ok := body.(map[string]any); ok {
		return m
	}
	return map[string]any{}
}

func raiseFor(status int, body any) *AuthError {
	m := asMap(body)
	msg, _ := m["errorMessage"].(string)
	if msg == "" {
		msg, _ = m["detail"].(string)
	}
	code, _ := m["error"].(string)
	if msg == "" {
		if s, ok := body.(string); ok {
			msg = s
		}
	}
	switch status {
	case 400, 409:
		if msg == "" {
			msg = "请求无效。"
		}
		return &AuthError{Message: msg, Code: code, Status: status, Body: m}
	case 403:
		banned := code == "COGCRAFT_BANNED"
		if b, ok := m["banned"].(bool); ok && b {
			banned = true
		}
		if banned {
			if msg == "" {
				msg = "您已被封禁。"
			}
		} else if msg == "" {
			msg = "账号或密码不对。"
		}
		return &AuthError{Message: msg, Code: code, Status: status, Body: m}
	}
	if msg == "" {
		msg = fmt.Sprintf("服务器返回 %d。", status)
	}
	return &AuthError{Message: msg, Code: code, Status: status, Body: m}
}

// ── 对外接口（与 1.x 同名同行为）──

// Register 注册。
func Register(ctx context.Context, base, username, password string) (map[string]any, error) {
	status, body, err := request(ctx, "POST", base+"/register",
		map[string]any{"username": username, "password": password}, "", timeout)
	if err != nil {
		return nil, err
	}
	if status != 200 {
		return nil, raiseFor(status, body)
	}
	return asMap(body), nil
}

// Login 登录，返回 Yggdrasil 响应（accessToken / selectedProfile ...）。
func Login(ctx context.Context, base, username, password string, device map[string]string) (map[string]any, error) {
	payload := map[string]any{
		"agent":       map[string]any{"name": "Minecraft", "version": 1},
		"username":    username,
		"password":    password,
		"requestUser": true,
	}
	for _, k := range []string{"eid", "eidFull", "host", "os"} {
		if v := device[k]; v != "" {
			payload[k] = v
		}
	}
	status, body, err := request(ctx, "POST", base+"/authenticate", payload, "", timeout)
	if err != nil {
		return nil, err
	}
	if status != 200 {
		return nil, raiseFor(status, body)
	}
	m := asMap(body)
	if tok, _ := m["accessToken"].(string); tok == "" {
		return nil, &AuthError{Message: "服务器没有返回登录凭证。"}
	}
	return m, nil
}

// Validate token 是否还有效（204）。
func Validate(ctx context.Context, base, accessToken, clientToken string) bool {
	status, _, err := request(ctx, "POST", base+"/validate",
		map[string]any{"accessToken": accessToken, "clientToken": clientToken}, "", timeout)
	return err == nil && status == 204
}

// Refresh 刷新 token；失败返回 nil（旧 token 立刻失效，失败就是真失败）。
func Refresh(ctx context.Context, base, accessToken, clientToken string) map[string]any {
	status, body, err := request(ctx, "POST", base+"/refresh",
		map[string]any{"accessToken": accessToken, "clientToken": clientToken}, "", timeout)
	if err != nil || status != 200 {
		return nil
	}
	if m, ok := body.(map[string]any); ok {
		if tok, _ := m["accessToken"].(string); tok != "" {
			return m
		}
	}
	return nil
}

// CheckBan 问服务端账号状态（/ban/status，兼容旧的 /validate 403 COGCRAFT_BANNED）。
// banned 三元：true=封禁 / false=正常 / nil=查不到（错误）—— 查不到绝不当封禁。
func CheckBan(ctx context.Context, base, accessToken, clientToken, eid string) map[string]any {
	payload := map[string]any{"accessToken": accessToken, "clientToken": clientToken}
	if eid != "" {
		payload["eid"] = eid
	}
	status, body, err := request(ctx, "POST", base+"/ban/status", payload, "", timeout)
	if err != nil {
		return map[string]any{"banned": nil, "error": err.Error()}
	}
	m := asMap(body)
	if status == 200 {
		b, has := m["banned"].(bool)
		if !has {
			return map[string]any{"banned": nil, "status": status, "error": "服务端账号状态格式异常"}
		}
		out := map[string]any{"banned": b, "deleting": false, "warn": nil}
		if b {
			out["body"] = m
		}
		if d, ok := m["deleting"].(bool); ok {
			out["deleting"] = d
		}
		if v, ok := m["delete_effective_at"]; ok && v != nil {
			out["delete_effective_at"] = v
			out["delete_effective_at_iso"] = m["delete_effective_at_iso"]
		}
		if w, ok := m["warn"].(map[string]any); ok {
			out["warn"] = w
		}
		return out
	}
	if status == 404 {
		st2, b2, err2 := request(ctx, "POST", base+"/validate",
			map[string]any{"accessToken": accessToken, "clientToken": clientToken}, "", timeout)
		if err2 != nil {
			return map[string]any{"banned": nil, "error": err2.Error()}
		}
		p2 := asMap(b2)
		if st2 == 204 {
			return map[string]any{"banned": false, "deleting": false, "warn": nil}
		}
		code, _ := p2["error"].(string)
		bb, _ := p2["banned"].(bool)
		if st2 == 403 && (code == "COGCRAFT_BANNED" || bb) {
			return map[string]any{"banned": true, "body": p2, "deleting": false, "warn": nil}
		}
		msg, _ := p2["errorMessage"].(string)
		if msg == "" {
			msg = code
		}
		if msg == "" {
			msg = fmt.Sprintf("HTTP %d", st2)
		}
		return map[string]any{"banned": nil, "status": st2, "error": msg}
	}
	msg, _ := m["errorMessage"].(string)
	if msg == "" {
		msg, _ = m["error"].(string)
	}
	if msg == "" {
		msg = fmt.Sprintf("HTTP %d", status)
	}
	return map[string]any{"banned": nil, "status": status, "error": msg}
}

// WarnAck L1 警告回执。
func WarnAck(ctx context.Context, base, accessToken, clientToken string, warnID int) map[string]any {
	status, body, err := request(ctx, "POST", base+"/warn/ack",
		map[string]any{"accessToken": accessToken, "clientToken": clientToken, "warnId": warnID}, "", timeout)
	if err != nil {
		return map[string]any{"ok": false, "error": err.Error()}
	}
	if status == 200 {
		out := asMap(body)
		out["ok"] = true
		return out
	}
	return map[string]any{"ok": false, "status": status, "error": fmt.Sprintf("HTTP %d", status)}
}

// CancelDelete 冷静期内撤销注销。
func CancelDelete(ctx context.Context, base, accessToken, clientToken string) map[string]any {
	status, body, err := request(ctx, "POST", base+"/account/delete/cancel",
		map[string]any{"accessToken": accessToken, "clientToken": clientToken}, "", timeout)
	if err != nil {
		return map[string]any{"ok": false, "error": err.Error()}
	}
	if status == 200 {
		out := asMap(body)
		if _, has := out["ok"]; !has {
			out["ok"] = true
		}
		return out
	}
	m := asMap(body)
	msg, _ := m["errorMessage"].(string)
	if msg == "" {
		msg, _ = m["error"].(string)
	}
	if msg == "" {
		msg = fmt.Sprintf("取消注销失败（HTTP %d）", status)
	}
	return map[string]any{"ok": false, "error": msg, "status": status}
}

// DeleteAccount 申请注销账号。
func DeleteAccount(ctx context.Context, base, accessToken, clientToken string) map[string]any {
	status, body, err := request(ctx, "POST", base+"/account/delete",
		map[string]any{"accessToken": accessToken, "clientToken": clientToken}, "", timeout)
	if err != nil {
		return map[string]any{"ok": false, "error": err.Error()}
	}
	if status == 200 {
		out := asMap(body)
		if _, has := out["ok"]; !has {
			out["ok"] = true
		}
		return out
	}
	m := asMap(body)
	msg, _ := m["errorMessage"].(string)
	if msg == "" {
		msg, _ = m["error"].(string)
	}
	if status == 404 {
		msg = "注销功能暂未开放（服务端接口未上线）"
	}
	if msg == "" {
		msg = fmt.Sprintf("注销失败（HTTP %d）", status)
	}
	return map[string]any{"ok": false, "error": msg, "status": status}
}

// FetchTier 问档位（normal/beta/admin）；拉不到返回 ""（调用方按 normal 处理）。
func FetchTier(ctx context.Context, base, accessToken string, tmo time.Duration) string {
	if accessToken == "" {
		return ""
	}
	if tmo <= 0 {
		tmo = 6 * time.Second
	}
	url := base + "/client/tier"
	status, body, err := doJSON(ctx, "GET", url, nil, accessToken, tmo)
	if err != nil {
		if alt, ok := netx.LanAuthURL(url); ok {
			status, body, err = doJSON(ctx, "GET", alt, nil, accessToken, lanAuthTimeout)
		}
	}
	if err != nil || status != 200 {
		return ""
	}
	t, _ := asMap(body)["tier"].(string)
	t = strings.ToLower(strings.TrimSpace(t))
	switch t {
	case "normal", "beta", "admin":
		return t
	}
	return ""
}

// GetJSON 带内网回退的 GET，返回 200 的 JSON dict；非 200 抛 AuthError。
func GetJSON(ctx context.Context, url, token string) (map[string]any, error) {
	status, body, err := request(ctx, "GET", url, nil, token, timeout)
	if err != nil {
		return nil, err
	}
	m, ok := body.(map[string]any)
	if status != 200 || !ok {
		return nil, raiseFor(status, body)
	}
	return m, nil
}

// BindCode 申请 QQ 绑定码。
func BindCode(ctx context.Context, base, token string) (map[string]any, error) {
	status, body, err := request(ctx, "POST", base+"/bind/code", nil, token, timeout)
	if err != nil {
		return nil, err
	}
	if status != 200 {
		return nil, raiseFor(status, body)
	}
	return asMap(body), nil
}

// ── 本地凭证存储（只存 token，不存密码）──

// Record 是 auth.json 的结构。
type Record struct {
	API         string `json:"api"`
	AccessToken string `json:"access_token"`
	ClientToken string `json:"client_token"`
	ExpiresAt   int64  `json:"expires_at"`
	PlayerName  string `json:"player_name"`
	UUID        string `json:"uuid"`
	SavedAt     int64  `json:"saved_at"`
}

// TokenPath <appdata>/auth.json。
func TokenPath(appdata string) string { return filepath.Join(appdata, "auth.json") }

// Load 读 auth.json；没有或没有 access_token 返回 nil。
func Load(appdata string) *Record {
	b, err := os.ReadFile(TokenPath(appdata))
	if err != nil {
		return nil
	}
	var m map[string]any
	if json.Unmarshal(b, &m) != nil {
		return nil
	}
	r := &Record{
		API:         str(m["api"]),
		AccessToken: str(m["access_token"]),
		ClientToken: str(m["client_token"]),
		PlayerName:  str(m["player_name"]),
		UUID:        str(m["uuid"]),
		ExpiresAt:   i64(m["expires_at"]),
		SavedAt:     i64(m["saved_at"]),
	}
	if r.AccessToken == "" {
		return nil
	}
	return r
}

func str(v any) string {
	if s, ok := v.(string); ok {
		return s
	}
	return ""
}

func i64(v any) int64 {
	if f, ok := v.(float64); ok {
		return int64(f)
	}
	return 0
}

// Save 把登录响应落盘（保留 1.x 的字段名与权限 0600 的语义）。
func Save(appdata, base string, resp map[string]any) *Record {
	prof := asMap(resp["selectedProfile"])
	rec := &Record{
		API:         base,
		AccessToken: str(resp["accessToken"]),
		ClientToken: str(resp["clientToken"]),
		ExpiresAt:   i64(resp["expiresAt"]),
		PlayerName:  str(prof["name"]),
		UUID:        str(prof["id"]),
		SavedAt:     time.Now().Unix(),
	}
	p := TokenPath(appdata)
	_ = os.MkdirAll(appdata, 0o755)
	b, _ := json.MarshalIndent(rec, "", "  ")
	tmp := p + ".tmp"
	if os.WriteFile(tmp, b, 0o600) == nil {
		_ = platform.ReplaceRetry(tmp, p)
	}
	return rec
}

// Clear 清掉本地 token。
func Clear(appdata string) {
	p := TokenPath(appdata)
	_ = os.Remove(p)
}

// EnsureValid 启动游戏前调用：有效原样返回；过期尝试刷新；失败清掉并返回 nil。
func EnsureValid(ctx context.Context, appdata string, mf *manifest.Manifest) *Record {
	rec := Load(appdata)
	if rec == nil {
		return nil
	}
	base := rec.API
	if base == "" {
		base = APIBase(mf)
	}
	base = strings.TrimRight(base, "/")
	if Validate(ctx, base, rec.AccessToken, rec.ClientToken) {
		if rec.PlayerName == "" || rec.UUID == "" {
			if fresh := Refresh(ctx, base, rec.AccessToken, rec.ClientToken); fresh != nil {
				return Save(appdata, base, fresh)
			}
		}
		return rec
	}
	fresh := Refresh(ctx, base, rec.AccessToken, rec.ClientToken)
	if fresh == nil {
		Clear(appdata)
		return nil
	}
	return Save(appdata, base, fresh)
}
