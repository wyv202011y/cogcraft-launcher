"""认证客户端 —— 注册 / 登录 / 校验 / 刷新。

设计原则（已和服主敲定）：
  · 只有一套账号：所有玩家（含正版玩家）都在我们自己的认证服注册，
    UUID 由服务端按离线算法 MD5("OfflinePlayer:"+小写名) 生成，与老存档一致。
  · 启动器只保存 token，绝不保存密码。切换账号 = 清掉 token 回登录页重输。
  · 认证服地址从清单下发，改地址不用发新版启动器。

服务端契约（见 auth-server 项目）：
  POST /register   {username, password} -> {ok, name, uuid}
  POST /authenticate {username, password} -> Yggdrasil 标准响应
  POST /validate   {accessToken, clientToken} -> 204 / 403
  POST /refresh    {accessToken, clientToken} -> 同 authenticate
  POST /ban/status {accessToken, clientToken} -> 200 {banned: false} / {banned: true, reason…}
                   （封禁不拦登录/校验：登录态保留，进服由 /join、/hasJoined 拒）
"""
from __future__ import annotations

import json
import os
try:
    import wincompat
except ImportError:   # 按包导入（from engine import xxx）时 engine 目录不在 sys.path
    from engine import wincompat  # type: ignore
import time
import urllib.error
import urllib.request
from typing import NoReturn

# 没有下发清单时的兜底地址（本地开发 / 内网调试用）
DEFAULT_API = "http://127.0.0.1:8081"

TIMEOUT = 15
LAN_AUTH_TIMEOUT = 4.0      # 换内网地址那一跳只给 4 秒（与 net.LAN_TIMEOUT 对齐）


def _tls():
    """认证请求用的 TLS 上下文 —— 必须和清单/下载用同一套根证书。

    为什么单拎出来：macOS 冻结包里的 Python **没有系统根证书**（坑的完整说明见
    `net._make_tls` 的注释），裸 `urlopen` 默认走 `create_default_context()`，
    在玩家机上一律 CERTIFICATE_VERIFY_FAILED。

    以前认证请求只是"看起来正常"：它们都有「连不上就换内网 http 地址再试一次」
    这一跳，明文 HTTP 不需要证书，于是被兜底掩盖了。查询绑定状态那条路径没有兜底，
    就表现成「查询绑定状态失败」—— 服务端其实一切正常（同 token 直连
    /auth/bind/status 实测 200、bound:true）。所有认证请求都必须显式带这个 ctx。
    """
    try:
        import net
        return net._tls_ctx()
    except Exception:
        import ssl
        return ssl.create_default_context()


class AuthError(Exception):
    """带用户可读文案的认证失败。code 是认证服返回的 error 字段。"""

    def __init__(self, message: str, code: str | None = None, status: int | None = None,
                 body: dict | None = None):
        self.message = message
        self.code = code
        self.status = status
        # 认证服的原始错误体。封禁要读里面的 reason/until/wipe，
        # 文案本身由服务端下发（前端不写死中文），禁止在客户端拼。
        self.body = body if isinstance(body, dict) else {}

    @property
    def banned(self) -> bool:
        return self.code == "COGCRAFT_BANNED" or bool(self.body.get("banned"))


def api_base(manifest: dict | None) -> str:
    """认证服根地址。清单里给 auth.api，没给就回落到默认值。"""
    if manifest:
        auth = manifest.get("auth") or {}
        url = (auth.get("api") or "").strip()
        if url:
            return url.rstrip("/")
    return DEFAULT_API.rstrip("/")


# ── 外置登录：走 authlib 自带的官方开关，不用 javaagent ──────────
# MC 客户端内嵌的 com.mojang.authlib 把 sessionserver 地址**写死在字节码里**
# （https://sessionserver.mojang.com/session/minecraft/join），不是配置项。
# 社区通行做法是 authlib-injector 拿 -javaagent 在类加载时改写这些常量。
#
# 但这条路在 macOS 上会把 JVM 弄坏，实测（2026-11-29，玩家 M 系 MacBook Air）：
#   java.lang.InternalError: platform encoding not initialized
#       at java.base/java.net.Inet4AddressImpl.lookupAllHostAddr(Native Method)
#       at moe.yushi.authlibinjector.AuthlibInjector.fetchAPIMetadata(...)
#       at moe.yushi.authlibinjector.Premain.premain(...)
# 逐项排除后确认**与 authlib-injector 无关**：
#   - 换成一个 premain 里只 println 的空 agent，照崩；
#   - -Xshare:off 无用；去掉 -Djava.net.preferIPv4Stack 无用；
#   - 同样参数不带 agent，host/dns 全部正常；
#   - 挂上 agent 后连 InetAddress.getLocalHost() 都抛同一个 InternalError。
# 即：这份 JRE（Temurin 21.0.13+9）上只要出现 -javaagent，native 层的平台编码
# 就停在 jni_util.c 的 NO_ENCODING_YET（System.c 的 PUTPROP 是纯 native，照常把
# sun.jnu.encoding 写成 UTF-8，所以属性看着正常、行为全坏），之后任何一次域名
# 解析都炸。JVM 内部时序问题，启动器层面改不了。
#
# 所以改用 authlib 自己就支持的开关（javap 出来的字节码证据）：
#   YggdrasilAuthenticationService.determineEnvironment()
#     = EnvironmentParser.getEnvironmentFromProperties().orElse(YggdrasilEnvironment.PROD)
# 而 getEnvironmentFromProperties 读两个系统属性：
#   minecraft.api.session.host / minecraft.api.services.host
# **两个必须同时给**，只给一个会静默回落 Mojang（本机实测过）。
#
# 路径能对上是因为我们的认证服就是按 yggdrasil 规范实现的：
#   authlib 请求 {sessionHost}/session/minecraft/{join,hasJoined,profile/<uuid>}
#   服务端是  /auth/sessionserver/session/minecraft/{join,hasJoined,profile/<uuid>}
# 所以 sessionHost 取 {api}/sessionserver。
#
# servicesHost 仍然指向官方：客户端启动时会 GET {servicesHost}/publickeys 取
# Mojang 签名公钥（验签用），这个我们没实现，交给官方最稳。副作用是按名字查
# 玩家档案也走官方、查不到自家玩家，只影响「点名字看资料」这类功能，
# 皮肤和登录都不走它。
_SERVICES_HOST = "https://api.minecraftservices.com"


def yggdrasil_args(manifest: dict | None) -> list[str]:
    """生成让 authlib 走我们认证服的 -D 参数（拿不到地址就返回空）。

    空列表是**故意允许**的退化：地址缺失时游戏照常能起，只是连
    online-mode=true 的服会被拒 —— 比启动器直接崩掉好。
    """
    api = api_base(manifest)
    if not api:
        return []
    return [f"-Dminecraft.api.session.host={api}/sessionserver",
            f"-Dminecraft.api.services.host={_SERVICES_HOST}"]


def _request_once(method: str, url: str, payload: dict | None, token: str | None,
                  timeout: float) -> tuple[int, dict | str]:
    """发一次请求。传输层错误原样抛出，由上层决定要不要换内网地址再试。

    `context=_tls()` 不是可选项：漏了它，macOS 玩家机上每一个 https 认证请求
    都会证书验证失败（见 _tls 的说明）。
    """
    data = (json.dumps(payload).encode("utf-8") if payload is not None
            else (b"" if method == "POST" else None))
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_tls()) as r:
            raw = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(raw) if raw.strip() else "")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, (json.loads(raw) if raw.strip() else "")
        except json.JSONDecodeError:
            return e.code, raw


def _post_once(url: str, payload: dict | None, token: str | None,
               timeout: float) -> tuple[int, dict | str]:
    return _request_once("POST", url, payload, token, timeout)


def _post(url: str, payload: dict | None, token: str | None = None) -> tuple[int, dict | str]:
    """统一 POST。返回 (status, 解析后的 body)。

    连不上认证服时**换内网地址再试一次**（服主在家用局域网调试：
    家用出口没有 NAT 回环，公网域名或者没有清单时的 127.0.0.1:8081 都连不上）。
    只试一次，且只对「压根没连上」生效 —— 4xx/5xx 是认证服在正常回话，绝不改源。
    """
    try:
        return _post_once(url, payload, token, TIMEOUT)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        alt = _lan_auth_url(url)
        if alt is None:
            _raise_net(e)
        try:
            return _post_once(alt, payload, token, LAN_AUTH_TIMEOUT)
        except (urllib.error.URLError, TimeoutError, OSError):
            _raise_net(e)


def _raise_net(e: BaseException) -> NoReturn:
    """把传输层错误翻成人话（文案保持原样，别让玩家看到 traceback）。"""
    if isinstance(e, urllib.error.URLError):
        raise AuthError(f"连不上服务器（{e.reason}）。检查一下网络，或者稍后再试。") from e
    if isinstance(e, TimeoutError):
        raise AuthError("服务器没响应，可能网络不太行，稍后再试。") from e
    raise AuthError(f"连不上服务器（{e}）。检查一下网络，或者稍后再试。") from e


def _lan_auth_url(url: str) -> str | None:
    """问 net 要内网地址；engine 目录可能在 sys.path 里，也可能不在，稳妥起见动态导入。"""
    try:
        import net
        return net.lan_auth_url(url)
    except Exception:
        return None


def _raise_for(status: int, body) -> NoReturn:
    """把认证服的标准错误体转成可读文案。"""
    if isinstance(body, dict):
        msg = body.get("errorMessage") or body.get("detail") or ""
        code = body.get("error")
    else:
        msg, code = str(body or ""), None

    payload = body if isinstance(body, dict) else {}
    if status in (400, 409):
        raise AuthError(msg or "请求无效。", code, status, payload)
    if status == 403:
        # 403 有两种：密码错 / 被封禁。封禁的文案由服务端给（含"自动删除资源"那句），
        # 不能退化成"账号或密码不对"，否则玩家以为是自己记错密码。
        if code == "COGCRAFT_BANNED" or payload.get("banned"):
            raise AuthError(msg or "您已被封禁。", code, status, payload)
        raise AuthError(msg or "账号或密码不对。", code, status, payload)
    raise AuthError(msg or f"服务器返回 {status}。", code, status, payload)


def get(url: str, token: str = "", timeout: float = TIMEOUT) -> dict:
    """GET 一个认证接口，返回解析后的 JSON；非 200 抛 AuthError。

    与 `_post` 共用同一套传输层：net 的根证书 + 连不上就换内网地址再试一次。
    以前 app.py 里的「查询绑定状态」是裸 urlopen，两个保障都没有 ——
    macOS 上证书链验不过，界面就只剩下「查询绑定状态失败」这一句，
    而服务端明明返回 200。
    """
    try:
        status, body = _request_once("GET", url, None, token or None, timeout)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        alt = _lan_auth_url(url)
        if alt is None:
            _raise_net(e)
        try:
            status, body = _request_once("GET", alt, None, token or None, LAN_AUTH_TIMEOUT)
        except (urllib.error.URLError, TimeoutError, OSError):
            _raise_net(e)
    if status != 200 or not isinstance(body, dict):
        _raise_for(status, body)
    return body


# ── 对外接口 ────────────────────────────────────

def register(base: str, username: str, password: str) -> dict:
    status, body = _post(f"{base}/register",
                         {"username": username, "password": password})
    if status != 200:
        _raise_for(status, body)
    return body if isinstance(body, dict) else {}


def login(base: str, username: str, password: str, device: dict | None = None) -> dict:
    """登录，返回认证服的 Yggdrasil 响应（含 accessToken / selectedProfile）。

    device 是 engine.device.info() 的结果（eid/host/os）：认证服据此记设备台账、
    并在封设备时拦住登录。老启动器不带这些字段也能登录（服务端字段全可选）。
    """
    payload = {
        "agent": {"name": "Minecraft", "version": 1},
        "username": username,
        "password": password,
        "requestUser": True,
    }
    if device:
        for k in ("eid", "eidFull", "host", "os"):
            if device.get(k):
                payload[k] = device[k]
    status, body = _post(f"{base}/authenticate", payload)
    if status != 200:
        _raise_for(status, body)
    if not isinstance(body, dict) or not body.get("accessToken"):
        raise AuthError("服务器没有返回登录凭证。")
    return body


def validate(base: str, access_token: str, client_token: str = "") -> bool:
    status, _ = _post(f"{base}/validate",
                      {"accessToken": access_token, "clientToken": client_token})
    return status == 204


def check_ban(base: str, access_token: str, client_token: str = "", eid: str = "") -> dict:
    """问服务端账号状态（每 60s 一次 + 登录后立刻问一次，POST /ban/status）。

    2026-12-23/24 口径：封禁、注销冷静期都不拦登录（登录态保留，启动器照常进账号面板），
    只在进服时由服务端 /join、/hasJoined 拒。返回：
      · {"banned": False, "deleting": bool, "delete_effective_at": ms|None, "warn": {...}|None}
      · {"banned": True, "body": 封禁体, "deleting": ..., ...}
      · {"banned": None, "error": "..."}  —— 令牌失效 / 5xx / 网络 / 未知：绝不当封禁

    兼容旧认证服：没有 /ban/status（404）时退回旧口径 /validate 的 403 COGCRAFT_BANNED。
    """
    payload_in = {"accessToken": access_token, "clientToken": client_token}
    if eid:
        payload_in["eid"] = eid
    try:
        status, body = _post(f"{base}/ban/status", payload_in)
    except AuthError as e:
        return {"banned": None, "error": e.message}
    payload = body if isinstance(body, dict) else {}
    if status == 200:
        if "banned" not in payload:
            return {"banned": None, "status": status, "error": "服务端账号状态格式异常"}
        out: dict = {"banned": bool(payload.get("banned"))}
        if out["banned"]:
            out["body"] = payload
        out["deleting"] = bool(payload.get("deleting"))
        if payload.get("delete_effective_at"):
            out["delete_effective_at"] = int(payload.get("delete_effective_at") or 0)
            out["delete_effective_at_iso"] = str(payload.get("delete_effective_at_iso") or "")
        out["warn"] = payload.get("warn") if isinstance(payload.get("warn"), dict) else None
        return out
    if status == 404:
        try:
            st2, b2 = _post(f"{base}/validate",
                            {"accessToken": access_token, "clientToken": client_token})
        except AuthError as e:
            return {"banned": None, "error": e.message}
        p2 = b2 if isinstance(b2, dict) else {}
        if st2 == 204:
            return {"banned": False, "deleting": False, "warn": None}
        if st2 == 403 and (p2.get("error") == "COGCRAFT_BANNED" or p2.get("banned")):
            return {"banned": True, "body": p2, "deleting": False, "warn": None}
        msg2 = p2.get("errorMessage") or p2.get("error") or f"HTTP {st2}"
        return {"banned": None, "status": st2, "error": str(msg2)}
    msg = payload.get("errorMessage") or payload.get("error") or f"HTTP {status}"
    return {"banned": None, "status": status, "error": str(msg)}


def warn_ack(base: str, access_token: str, client_token: str = "", warn_id: int = 0) -> dict:
    """L1 警告弹窗展示完回执（POST /warn/ack）。失败不抛，下次轮询会再给。"""
    try:
        status, body = _post(f"{base}/warn/ack",
                             {"accessToken": access_token, "clientToken": client_token,
                              "warnId": int(warn_id)})
    except AuthError as e:
        return {"ok": False, "error": e.message}
    if status == 200 and isinstance(body, dict):
        return {**body, "ok": True}
    return {"ok": False, "status": status, "error": f"HTTP {status}"}


def cancel_delete_account(base: str, access_token: str, client_token: str = "") -> dict:
    """冷静期内撤销注销（POST /account/delete/cancel）。撤销后账号恢复正常
    （若本来在封禁期则继续封禁，封禁记录不受影响）。"""
    try:
        status, body = _post(f"{base}/account/delete/cancel",
                             {"accessToken": access_token, "clientToken": client_token})
    except AuthError as e:
        return {"ok": False, "error": e.message}
    if status == 200 and isinstance(body, dict):
        return {**body, "ok": bool(body.get("ok", True))}
    msg = ""
    if isinstance(body, dict):
        msg = str(body.get("errorMessage") or body.get("error") or "")
    return {"ok": False, "error": msg or f"取消注销失败（HTTP {status}）", "status": status}


def delete_account(base: str, access_token: str, client_token: str = "") -> dict:
    """申请注销账号（POST /account/delete，需求 20261223 一.2）。

    规则在服务端执行：正常 7 天冷静期；正处于封禁期时 30 天 + 该 QQ 号永久禁止
    再次注册并绑定。服务端没上这个接口时返回 {ok: False, error}，不静默失败。
    """
    try:
        status, body = _post(f"{base}/account/delete",
                             {"accessToken": access_token, "clientToken": client_token})
    except AuthError as e:
        return {"ok": False, "error": e.message}
    if status == 200 and isinstance(body, dict):
        return {**body, "ok": bool(body.get("ok", True))}
    msg = ""
    if isinstance(body, dict):
        msg = str(body.get("errorMessage") or body.get("error") or "")
    if status == 404:
        msg = "注销功能暂未开放（服务端接口未上线）"
    return {"ok": False, "error": msg or f"注销失败（HTTP {status}）", "status": status}


def refresh(base: str, access_token: str, client_token: str = "") -> dict | None:
    """刷新 token。旧 token 会在服务端立即失效，所以失败就是真失败。"""
    status, body = _post(f"{base}/refresh",
                         {"accessToken": access_token, "clientToken": client_token})
    if status != 200 or not isinstance(body, dict):
        return None
    return body


# ── 本地凭证存储（只存 token，不存密码）──────────

def fetch_tier(base: str, access_token: str, timeout: float = 6.0) -> str | None:
    """问认证服「我这个账号是什么档位」。Phase 5 用：normal / beta / admin。

    **拉不到一律返回 None，调用方按 normal 处理。** 档位查询只是锦上添花，
    绝不能因为它超时/报错就挡住登录或启动 —— 那会把「服务器抖一下」放大成
    「所有人都进不了游戏」。
    """
    if not access_token:
        return None

    def _get(url: str, tmo: float) -> str | None:
        req = urllib.request.Request(url, method="GET")
        req.add_header("Accept", "application/json")
        req.add_header("Authorization", f"Bearer {access_token}")
        try:
            with urllib.request.urlopen(req, timeout=tmo, context=_tls()) as r:
                return r.read().decode("utf-8", "replace")
        except Exception:
            return None

    tier_url = f"{base}/client/tier"
    raw = _get(tier_url, timeout)
    if raw is None:                      # 公网连不上就换内网再问一次
        alt = _lan_auth_url(tier_url)
        if alt:
            raw = _get(alt, LAN_AUTH_TIMEOUT)
    if raw is None:
        return None
    try:
        d = json.loads(raw) if raw.strip() else {}
    except Exception:
        return None
    t = (d.get("tier") or "").strip().lower()
    return t if t in ("normal", "beta", "admin") else None


def token_path(appdata_dir: str) -> str:
    return os.path.join(appdata_dir, "auth.json")


def load(appdata_dir: str) -> dict | None:
    p = token_path(appdata_dir)
    if not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        if not d.get("access_token"):
            return None
        return d
    except Exception:
        return None


def save(appdata_dir: str, base: str, resp: dict) -> dict:
    """把登录响应落盘。expiresAt 是毫秒时间戳（Yggdrasil 规范）。"""
    prof = resp.get("selectedProfile") or {}
    rec = {
        "api": base,
        "access_token": resp.get("accessToken", ""),
        "client_token": resp.get("clientToken", ""),
        "expires_at": int(resp.get("expiresAt") or 0),
        "player_name": prof.get("name", ""),
        "uuid": prof.get("id", ""),
        "saved_at": int(time.time()),
    }
    p = token_path(appdata_dir)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(tmp, 0o600)          # 只有本人可读
    except OSError:
        pass                          # Windows 上不生效，忽略
    wincompat.replace_retry(tmp, p)
    return rec


def clear(appdata_dir: str) -> None:
    p = token_path(appdata_dir)
    try:
        if os.path.exists(p):
            os.remove(p)
    except OSError:
        pass


def ensure_valid(appdata_dir: str, manifest: dict | None) -> dict | None:
    """启动游戏前调用：凭证还有效就原样返回，过期就尝试刷新，失败返回 None。

    返回的 dict 里一定有 player_name / uuid / access_token 三个键，
    直接喂给 engine/launch.py 的参数模板。
    """
    rec = load(appdata_dir)
    if not rec:
        return None

    base = rec.get("api") or api_base(manifest)
    token = rec.get("access_token", "")
    ctok = rec.get("client_token", "")

    if validate(base, token, ctok):
        # 早期版本的启动器只把 token 落盘，没存 selectedProfile —— 于是 auth.json
        # 里没有 player_name / uuid。这不会让登录失效（validate 照样通过），但界面
        # 账号卡会一直空白、启动参数里的名字会退化成 "Player"，而且永远自愈不了：
        # validate 只回 204，不带任何身份信息。
        # 所以一旦发现字段缺失，就用 /refresh 换一次完整响应补回来（不用重新输密码）。
        if not rec.get("player_name") or not rec.get("uuid"):
            fresh = refresh(base, token, ctok)
            if fresh:
                return save(appdata_dir, base, fresh)
        return rec

    fresh = refresh(base, token, ctok)
    if not fresh:
        clear(appdata_dir)            # 刷新不了就清掉，让玩家重新登录
        return None

    return save(appdata_dir, base, fresh)
