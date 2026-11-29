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
"""
from __future__ import annotations

import base64
import json
import os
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

    def __init__(self, message: str, code: str | None = None, status: int | None = None):
        self.message = message
        self.code = code
        self.status = status
        super().__init__(message)


def api_base(manifest: dict | None) -> str:
    """认证服根地址。清单里给 auth.api，没给就回落到默认值。"""
    if manifest:
        auth = manifest.get("auth") or {}
        url = (auth.get("api") or "").strip()
        if url:
            return url.rstrip("/")
    return DEFAULT_API.rstrip("/")


# ── authlib-injector 注入（外置登录的必需一环）───────────────
# 为什么绕不开：MC 客户端内嵌的 com.mojang.authlib 把 sessionserver 地址
# **写死在字节码里**（https://sessionserver.mojang.com/session/minecraft/join），
# 不是配置项。玩家拿我们的 accessToken 去连服时，客户端仍然会去问 Mojang，
# 而我们服务端的 hasJoined 是在自己认证服上 —— 两边对不上，连接被拒。
#
# authlib-injector 用 javaagent 在类加载时把这些字符串常量改写成我们的地址
# （它 jar 里就是 LdcTransformUnit + com.mojang.authlib.yggdrasil.* 的转换单元）。
# HMCL 之类的「第三方皮肤站登录」也是同一个东西，只是它们把下载和拼参数做掉了。
#
# jar 随启动器包分发（authlib/authlib-injector.jar），API_ROOT 直接复用
# 清单里的 auth.api —— 与登录走同一个地址，不引入第二套配置。
_AUTHLIB_JAR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "authlib", "authlib-injector.jar")


def authlib_jar() -> str | None:
    """随包携带的 authlib-injector.jar 绝对路径；没有则返回 None。"""
    p = os.path.abspath(_AUTHLIB_JAR)
    return p if os.path.isfile(p) else None


# ── 元数据预取：macOS 秒退的唯一解 ───────────────────────
# 实测（2026-11-29，玩家 macOS 真机）：点了「进入游戏」立刻退出、退出码 1，
# game-stderr.log 里是——
#   [authlib-injector] [ERROR] An exception has occurred, exiting
#   java.lang.InternalError: platform encoding not initialized
#       at java.base/java.net.Inet4AddressImpl.lookupAllHostAddr(Native Method)
#       at moe.yushi.authlibinjector.AuthlibInjector.fetchAPIMetadata(...)
#       at moe.yushi.authlibinjector.Premain.premain(...)
#
# 因果链：agent 的 premain 比游戏主体早得多，JVM 那时还没把平台编码初始化完
# （JDK 内部 jni_util.c 里 fastEncoding 仍是 NO_ENCODING_YET），
# 而 authlib-injector 一进 premain 就 HTTPS 请求我们的认证服 → 第一件需要
# 做的事就是把域名 "www.cogcraft.top" 转成 C 字符串 → 直接抛 InternalError
# → JVM 以退出码 1 终止，游戏连 log4j 都没起来，所以只剩一句「退出码 1」。
# 本机（Linux + OpenJDK 21 + 同一个 jar）同样参数一切正常，只有 macOS 撞。
#
# 解法（jar 自己支持的开关，见 javap 出来的 fetchAPIMetadata 字节码）：
# 传入 -Dauthlibinjector.yggdrasil.prefetched=<Base64(UTF-8 元数据 JSON)>，
# 它会走 "Prefetched metadata detected" 分支、**完全不发那次 HTTP 请求**。
# 响应体改由启动器用 Python 取（Python 没这个病），顺带好处是启动不再依赖网络。
_PREFETCH_TTL = 7 * 86400      # 元数据一周内复用（只有公钥/皮肤域变了才需重拉）
_PREFETCH_TIMEOUT = 6.0


def _fetch_meta(base: str) -> bytes | None:
    """取认证服 API Root 的元数据（GET <base>/）。

    优先走 net（唯一 TLS 栈：certifi + 钥匙串证书 + 内网兜底），
    拿不到再退回 urllib，最后返回 None —— 取不到元数据不是错误，
    调用方会退回「让 agent 自己联网」的老行为。
    """
    url = base if base.endswith("/") else base + "/"
    try:
        import net
        try:
            return net.get_bytes(url, timeout=_PREFETCH_TIMEOUT, retries=1)
        except Exception:
            alt = net.lan_auth_url(url)
            if not alt:
                raise
            return net.get_bytes(alt, timeout=min(_PREFETCH_TIMEOUT, LAN_AUTH_TIMEOUT),
                                 retries=1)
    except Exception:
        pass
    try:
        with urllib.request.urlopen(url, timeout=_PREFETCH_TIMEOUT, context=_tls()) as r:
            return r.read()
    except Exception:
        return None


def authlib_prefetched(manifest: dict | None, data_dir: str | None = None) -> str | None:
    """认证服元数据的 Base64（供 -Dauthlibinjector.yggdrasil.prefetched 使用）。

    有缓存就先用缓存（7 天），过期才联网重拉；重拉失败则继续用旧缓存。
    任何异常都不许外溢 —— 这里只是「让 agent 少联网」，失败了该退回老路径，
    不能因为认证服抽风就把启动拦下来。
    """
    base = api_base(manifest)
    path = os.path.join(data_dir, "authlib-meta.json") if data_dir else None

    cached: dict | None = None
    if path and os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                cached = json.load(f)
        except Exception:
            cached = None
    if isinstance(cached, dict) and cached.get("url") == base and cached.get("b64"):
        try:
            fresh = time.time() - float(cached.get("at") or 0) < _PREFETCH_TTL
        except (TypeError, ValueError):
            fresh = False
        if fresh:
            return cached["b64"]

    raw = _fetch_meta(base)
    if raw:
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception:
            obj = None
        # 只认真正的元数据（必须有验签公钥）：拿到 404 页/网关错误页时宁可不传，
        # 否则 agent 会按「预取成功」去解析一坨 HTML，报错更难懂。
        if isinstance(obj, dict) and obj.get("signaturePublickey"):
            enc = base64.b64encode(raw).decode("ascii")
            if path:
                try:
                    tmp = path + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump({"url": base, "at": time.time(), "b64": enc}, f)
                    os.replace(tmp, path)
                except Exception:
                    pass
            return enc
    return (cached or {}).get("b64") or None


def javaagent_args(manifest: dict | None, data_dir: str | None = None) -> list[str]:
    """生成 JVM 的 -javaagent 参数列表（拿不到 jar 或地址就返回空）。

    空列表是**故意允许**的退化：jar 缺失时游戏照常能起，只是连
    online-mode=true 的服会被拒。与其让启动器直接崩，不如让玩家
    还能进单机、并有机会看到「连不上」的具体原因。
    """
    jar = authlib_jar()
    if not jar:
        return []
    args = [f"-javaagent:{jar}={api_base(manifest)}"]
    prefetched = authlib_prefetched(manifest, data_dir)
    if prefetched:
        args.append(f"-Dauthlibinjector.yggdrasil.prefetched={prefetched}")
    return args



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

    if status in (400, 409):
        raise AuthError(msg or "请求无效。", code, status)
    if status == 403:
        raise AuthError(msg or "账号或密码不对。", code, status)
    raise AuthError(msg or f"服务器返回 {status}。", code, status)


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


def login(base: str, username: str, password: str) -> dict:
    """登录，返回认证服的 Yggdrasil 响应（含 accessToken / selectedProfile）。"""
    status, body = _post(f"{base}/authenticate", {
        "agent": {"name": "Minecraft", "version": 1},
        "username": username,
        "password": password,
        "requestUser": True,
    })
    if status != 200:
        _raise_for(status, body)
    if not isinstance(body, dict) or not body.get("accessToken"):
        raise AuthError("服务器没有返回登录凭证。")
    return body


def validate(base: str, access_token: str, client_token: str = "") -> bool:
    status, _ = _post(f"{base}/validate",
                      {"accessToken": access_token, "clientToken": client_token})
    return status == 204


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
    os.replace(tmp, p)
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
        return rec

    fresh = refresh(base, token, ctok)
    if not fresh:
        clear(appdata_dir)            # 刷新不了就清掉，让玩家重新登录
        return None

    return save(appdata_dir, base, fresh)
