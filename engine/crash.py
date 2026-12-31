"""崩溃报告 —— 收集、归类、上传到官网工单系统。

安全模型（重要）
--------------
客户端**不持有任何 API Key**。带 write 权限的 Agent Key 一旦打进安装包，
任何人都能反编译提取出来刷爆工单系统。所以走一个公开的
`/feedback/crash_api.php`，它只做一件事：把崩溃报告变成 bug 工单。

防线全在服务端：
  - 每 IP 每小时条数上限
  - 崩溃签名（栈顶 + 模组指纹哈希）去重：同一个崩溃 100 个玩家只开一张工单，只加计数
  - 单条请求体积上限
  - 只写 ticket，不给任何读权限
"""
from __future__ import annotations
import hashlib
import hmac
import json
import os
import re
import time

# ─────────────── 崩溃报告加密标识头（简单鉴别） ───────────────
# 用途：官网工单系统识别到这个头才允许上传崩溃报告（避免玩家随便传东西上来）。
# 只是「能简单鉴别是我们客户端产出的」，**不是安全边界**（KEY 打进客户端，可被提取）；
# 真正的防线在服务端：限流 / 体积上限 / 签名去重 / 只写不读。
CRASH_SIGN_KEY = b"cogcraft-crash-v1:8f3c1a7e5b2d49f0a6c8e1d3b5f7a9c2"
CRASH_SIGN_PREFIX = "COGCRAFT-CRASH-V1"


# ── 凭据脱敏 ─────────────────────────────────────────────────────────────────
# 2026-12-31：一份外发的崩溃日志里带着玩家完整的 `--accessToken` / `--uuid`
# （来自启动命令行，被 launcher.log 原样记下来了）。崩溃日志是要往群里/工单发的，
# 组装时统一抹掉：命令行参数、JSON 字段、Authorization 头都过一遍。
_SECRET_FLAGS = ("--accessToken", "--clientToken", "--session", "--uuid", "--xuid",
                 "--clientId", "--password")
_SECRET_KEYS = ("accessToken", "clientToken", "session", "refreshToken", "token",
                "password")
REDACT_MASK = "[已隐藏]"
# 外发提示：必须写在报告开头，玩家照不照做至少看见了。
PRIVACY_NOTICE = ("⚠️ 本文件含账号/系统信息，凭据已自动隐藏；请只发给 CogCraft 管理人员，"
                  "或通过官网工单 https://www.cogcraft.top 提交，不要发到群聊/论坛。")


def redact_sensitive(text: str) -> str:
    """把崩溃日志里的账号凭据抹掉（命令行参数 / JSON 字段 / Bearer 头）。"""
    if not text:
        return text
    out = text
    for k in _SECRET_FLAGS:
        # `--accessToken abc`  （后面不能紧跟 --，否则是缺值）
        out = re.sub(r"(?i)(" + re.escape(k) + r")(\s+)(?!--)\S+",
                     r"\1\2" + REDACT_MASK, out)
        # `--accessToken=abc`
        out = re.sub(r"(?i)(" + re.escape(k) + r"=)(\S+)",
                     r"\1" + REDACT_MASK, out)
    for k in _SECRET_KEYS:
        # "accessToken": "abc"
        out = re.sub(r'(?i)("' + re.escape(k) + r'"\s*:\s*")([^"]*)(")',
                     r"\1" + REDACT_MASK + r"\3", out)
    # Authorization: Bearer xxx
    out = re.sub(r"(?i)(Bearer\s+)\S+", r"\1" + REDACT_MASK, out)
    return out


def sign_payload(text: str) -> str:
    """HMAC-SHA256(payload) 取前 32 位 hex —— 崩溃报告/上传请求的加密标识。"""
    return hmac.new(CRASH_SIGN_KEY, (text or "").encode("utf-8", "replace"),
                    hashlib.sha256).hexdigest()[:32]


def sign_header(text: str) -> str:
    """导出文件首行：COGCRAFT-CRASH-V1 <hmac>。"""
    return f"{CRASH_SIGN_PREFIX} {sign_payload(text)}"


def verify_signed_export(text: str) -> bool:
    """校验一份导出崩溃日志的首行标识（供测试 / 服务端参考实现）。"""
    if not text:
        return False
    head, _, body = text.partition("\n")
    if not head.startswith(CRASH_SIGN_PREFIX + " "):
        return False
    got = head.split(" ", 1)[1].strip()
    return hmac.compare_digest(got, sign_payload(body))

# 崩溃类型判定：顺序有意义，先判最具体的
KIND_PATTERNS = [
    ("oom_heap",   [r"java\.lang\.OutOfMemoryError:\s*Java heap space"]),
    ("oom_meta",   [r"java\.lang\.OutOfMemoryError:\s*Metaspace",
                    r"java\.lang\.OutOfMemoryError:\s*Compressed class space"]),
    ("oom_native", [r"java\.lang\.OutOfMemoryError:\s*Unable to create new native thread",
                    r"Could not reserve enough space",
                    r"Native memory allocation.*failed"]),
    ("graphics",   [r"OpenGL", r"GLFW", r"Pixel format not accelerated",
                    r"No more available texture units", r"Iris.*shader",
                    r"org\.lwjgl"]),
    ("mixin",      [r"MixinApplyError", r"MixinTransformerError",
                    r"org\.spongepowered\.asm\.mixin"]),
    ("modconflict",[r"Missing or unsupported mandatory dependencies",
                    r"ModResolutionException", r"Duplicate mods",
                    r"Incompatible mod set"]),
    # 模组加载失败（不是依赖冲突，是加载阶段直接抛异常）
    ("modload",    [r"ModLoadingException", r"LoadingFailedException",
                    r"Failed to create mod instance", r"Error during mod loading",
                    r"Mod loading failed", r"Not a valid mod file",
                    r"Invalid mod file", r"Mod file .* is corrupt",
                    r"Failed to load mod"]),
    # 内存问题导致的意外退出（不是 Java 堆 OOM 的几种形态）
    ("mem",        [r"Failed to allocate memory", r"Out of native memory",
                    r"OS::commit_memory", r"Insufficient system resources",
                    r"paging file is too small", r"Not enough memory"]),
    ("worldcorrupt",[r"Chunk file at .* is in the wrong location",
                     r"Region file.*corrupt", r"java\.util\.zip\.ZipException"]),
    ("jvm",        [r"UnsupportedClassVersionError", r"Error: Could not find or load main class",
                    r"unrecognized VM option", r"EXCEPTION_ACCESS_VIOLATION"]),
]

# 从堆栈里捞疑似元凶：出现在 at xx.yy 行里的非原版包名
_SKIP_PKG = ("java.", "jdk.", "sun.", "javax.", "net.minecraft.", "com.mojang.",
             "org.lwjgl.", "it.unimi.", "com.google.", "org.slf4j.", "io.netty.",
             # 加载器自己的包不算元凶
             "net.neoforged.", "net.minecraftforge.", "cpw.mods.", "org.spongepowered.",
             "dev.architectury.", "org.objectweb.")


def classify(text: str) -> tuple[str, str]:
    """返回 (类型, 人话原因)。类型用于统计聚合，原因用于工单标题。"""
    for kind, pats in KIND_PATTERNS:
        for p in pats:
            m = re.search(p, text, re.I)
            if m:
                return kind, m.group(0)[:120]
    m = re.search(r"^(\w[\w.]*(?:Exception|Error))", text, re.M)
    if m:
        return "other", m.group(1)[:120]
    return "unknown", "未能归类（可能是硬崩溃或直接被系统杀掉）"


def suspect_mods(text: str, limit: int = 6) -> list[str]:
    """从堆栈里提取非原版的包前缀，作为疑似冲突模组。"""
    seen, out = set(), []
    for m in re.finditer(r"^\s+at\s+([a-z][\w$]*\.[\w.$]+)\(", text, re.M):
        fq = m.group(1)
        if fq.startswith(_SKIP_PKG):
            continue
        pkg = ".".join(fq.split(".")[:2])
        if pkg not in seen:
            seen.add(pkg)
            out.append(pkg)
            if len(out) >= limit:
                break
    return out


def newest_crash(game_dir: str) -> tuple[str, str] | None:
    """找最新的崩溃报告；没有就退回 logs/latest.log。返回 (路径, 内容) 或 None。"""
    cands = []
    cr = os.path.join(game_dir, "crash-reports")
    if os.path.isdir(cr):
        for f in os.listdir(cr):
            if f.endswith(".txt"):
                p = os.path.join(cr, f)
                try:
                    cands.append((os.path.getmtime(p), p))
                except OSError:
                    pass
    cands.sort(reverse=True)
    if cands:
        p = cands[0][1]
        try:
            return p, _read_head_tail(p, 400_000)
        except OSError:
            return None
    lg = os.path.join(game_dir, "logs", "latest.log")
    if os.path.isfile(lg):
        try:
            return lg, _read_head_tail(lg, 400_000)
        except OSError:
            return None
    return None


def _read_head_tail(path: str, cap: int) -> str:
    """读头 100KB + 尾 300KB：崩溃报告开头有环境信息，结尾有真正的堆栈。"""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size <= cap:
            return f.read().decode("utf-8", "replace")
        head = f.read(100_000).decode("utf-8", "replace")
        f.seek(max(0, size - (cap - 100_000)))
        tail = f.read().decode("utf-8", "replace")
        return head + "\n\n[... 中间省略 ...]\n\n" + tail


def signature(text: str, variant: str, mods_count: int) -> str:
    """崩溃签名：同一类崩溃（同栈顶 + 同版本 + 同模组数）归并为一张工单。"""
    top = ""
    m = re.search(r"^(?:Caused by:\s*)?([\w.$]+(?:Exception|Error)[^\n]*)", text, re.M)
    if m:
        top = m.group(1)
    else:
        first_frames = re.findall(r"^\s+at\s+([\w$.]+)\(", text, re.M)[:3]
        top = "|".join(first_frames)
    raw = f"{variant}|{mods_count}|{top}"
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:16]


def build(game_dir: str, state: dict, launcher_ver: str = "0.1.0") -> dict | None:
    """组装一份崩溃报告。没有崩溃文件时返回 None。"""
    got = newest_crash(game_dir)
    if not got:
        return None
    path, text = got
    text = redact_sensitive(text)          # 凭据不外发（accessToken / uuid 等）
    kind, reason = classify(text)
    hw = (state.get("hardware") or {})
    bench = (state.get("bench") or {})
    variant = state.get("variant") or "?"
    variants = state.get("variants") or []
    mods_count = 0
    for v in variants:
        if v.get("id") == variant:
            mods_count = v.get("mods_count") or 0
    mem = state.get("memory") or {}

    # 工单正文：≤2000 字（agent_api 的上限），只放定位需要的东西
    lines = [
        f"崩溃类型：{kind}",
        f"原因：{reason}",
        f"客户端：{variant}（{mods_count} 模组） · 启动器 {launcher_ver}",
        f"内存设置：-Xmx{mem.get('xmx_mb', '?')}M · {mem.get('gc', '?')}",
        f"Java：{(hw.get('java') or {}).get('version', '?')}"
        f"（{(hw.get('java') or {}).get('bits', '?')} 位）",
        f"CPU：{(hw.get('cpu') or {}).get('name', '?')}"
        f"（{(hw.get('cpu') or {}).get('threads', '?')} 线程）",
        f"内存：{int(((hw.get('ram') or {}).get('total_mb') or 0) / 1024)} GB",
        f"显卡：{', '.join(g.get('name', '?') for g in (hw.get('gpu') or [])[:2])}",
    ]
    if bench.get("score"):
        lines.append(f"性能实测：{bench['score']}×（停顿 "
                     f"{(bench.get('raw') or {}).get('stall_ms', '?')}ms）")
    sus = suspect_mods(text)
    if sus:
        lines.append("疑似相关模组包：" + "、".join(sus))

    # 堆栈摘要：取第一段异常 + Caused by
    stack = []
    for pat in (r"^[\w.$]+(?:Exception|Error)[^\n]*", r"^Caused by:[^\n]*"):
        for m in re.finditer(pat, text, re.M):
            s = m.group(0).strip()
            if s not in stack:
                stack.append(s)
            if len(stack) >= 6:
                break
        if len(stack) >= 6:
            break
    if stack:
        lines.append("")
        lines.append("堆栈摘要：")
        lines.extend(stack)

    content = "\n".join(lines)[:1950]
    title = f"[崩溃] {kind} · {variant} · {reason}"[:95]

    return {
        "title": title,
        "content": content,
        "kind": kind,
        "sig": signature(text, variant, mods_count),
        "variant": variant,
        "launcher_ver": launcher_ver,
        "mods_count": mods_count,
        "log_path": path,
        "log_tail": text[-12000:],       # 完整尾部另外落盘，不进工单正文
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def save_local(report: dict, appdata: str) -> str:
    """本地留一份，上传失败也不丢。"""
    d = os.path.join(appdata, "crash-reports")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, f"{report['sig']}-{int(time.time())}.txt")
    with open(p, "w", encoding="utf-8") as f:
        f.write(report["title"] + "\n\n" + report["content"])
        f.write("\n\n──────── 完整日志尾部 ────────\n")
        f.write(report["log_tail"])
    return p


def _tail_text(path: str, cap: int) -> str:
    """读文件末尾 cap 字符（大文件不整份读进来）。"""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        f.seek(max(0, size - cap))
        return f.read().decode("utf-8", "replace")


def collect_export(game_dir: str, state: dict, launcher_ver: str, code: int | None = None,
                   stderr_path: str | None = None, launcher_log: str | None = None,
                   since: float | None = None) -> dict | None:
    """组装「一键另存」用的完整崩溃日志（玩家导出到任意位置发给管理员）。

    与 build() 给工单的精简正文不同，这里是完整证据包：
      头部摘要（版本 / 退出码 / 内存 / 硬件 / 分类 / 疑似模组）
      + 完整崩溃报告（crash-reports 最新一份；刚崩的那次没有报告就退回 logs/latest.log）
      + 游戏进程输出（game-stderr.log 末尾）
      + 启动器日志（launcher.log 末尾）

    since：本次启动的时间戳（秒）。给了就只认这之后写出的崩溃报告 / latest.log；
    不给（例如重启启动器后在设置里点导出）只认 crash-reports 里现成的报告 ——
    没有崩溃报告就不算崩溃，别把一份正常的 latest.log 当崩溃日志导出。
    没有任何证据时返回 None。
    """
    gd = game_dir or ""
    crash_path, crash_text = "", ""

    cr = os.path.join(gd, "crash-reports")
    cands = []
    if os.path.isdir(cr):
        for f in os.listdir(cr):
            if not f.endswith(".txt"):
                continue
            p = os.path.join(cr, f)
            try:
                mt = os.path.getmtime(p)
            except OSError:
                continue
            if since is not None and mt < since - 5:
                continue
            cands.append((mt, p))
    cands.sort(reverse=True)
    if cands:
        crash_path = cands[0][1]
        try:
            crash_text = _read_head_tail(crash_path, 400_000)
        except OSError:
            crash_text = ""

    if not crash_text and since is not None:
        lg = os.path.join(gd, "logs", "latest.log")
        if os.path.isfile(lg):
            try:
                mt = os.path.getmtime(lg)
            except OSError:
                mt = 0
            if mt >= since - 5:
                crash_path = lg
                try:
                    crash_text = _read_head_tail(lg, 400_000)
                except OSError:
                    crash_text = ""

    stderr_text = ""
    if stderr_path and os.path.isfile(stderr_path):
        try:
            stderr_text = _tail_text(stderr_path, 20_000)
        except OSError:
            pass

    if not crash_text and (since is None or not stderr_text.strip()):
        return None

    main_text = crash_text or stderr_text
    kind, reason = classify(main_text)
    sus = suspect_mods(main_text)

    hw = state.get("hardware") or {}
    mem = state.get("memory") or {}
    java = hw.get("java") or {}
    cpu = hw.get("cpu") or {}
    ram = hw.get("ram") or {}
    gpu = ", ".join(g.get("name", "?") for g in (hw.get("gpu") or [])[:2])
    variant = state.get("variant") or "?"
    mods_count = 0
    for v in (state.get("variants") or []):
        if v.get("id") == variant:
            mods_count = v.get("mods_count") or 0

    import platform as _pf
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        "════════ CogCraft 崩溃日志 ════════",
        PRIVACY_NOTICE,
        f"时间：{ts}",
        f"启动器：{launcher_ver} · {_pf.system()} {_pf.release()} {_pf.machine()}",
        f"客户端：{variant}（{mods_count} 模组）",
    ]
    if code is not None:
        lines.append(f"退出码：{code}")
    lines += [
        f"内存：-Xmx{mem.get('xmx_mb', '?')}M · {mem.get('gc', '?')}",
        f"Java：{java.get('version', '?')}（{java.get('bits', '?')} 位）",
        f"CPU：{cpu.get('name', '?')}（{cpu.get('threads', '?')} 线程）",
        f"系统内存：{int(((ram.get('total_mb') or 0)) / 1024)} GB",
        f"显卡：{gpu}",
        f"崩溃类型：{kind}",
        f"原因：{reason}",
    ]
    if sus:
        lines.append("疑似相关模组：" + "、".join(sus))
    lines.append("")
    if crash_text:
        lines += [f"──────── 崩溃报告（{os.path.basename(crash_path)}）────────",
                  crash_text]
    if stderr_text.strip():
        lines += ["", "──────── 游戏进程输出（game-stderr.log 末尾）────────", stderr_text]
    launcher_text = ""
    if launcher_log and os.path.isfile(launcher_log):
        try:
            launcher_text = _tail_text(launcher_log, 12_000)
        except OSError:
            pass
    if launcher_text.strip():
        lines += ["", "──────── 启动器日志（launcher.log 末尾）────────", launcher_text]

    # 凭据脱敏：崩溃报告 / stderr / launcher.log 尾部都可能带命令行或令牌，统一抹掉。
    body = redact_sensitive("\n".join(lines) + "\n")
    # 加密标识头：首行 COGCRAFT-CRASH-V1 <hmac>，hmac 对「标识行之后的正文」计算。
    # 官网工单系统识别到这个头才允许上传；后台下载到的报告也靠它鉴别来自客户端。
    text = sign_header(body) + "\n" + body
    return {
        "name": "cogcraft-crash-%s.txt" % time.strftime("%Y%m%d-%H%M%S"),
        "text": text,
        "sig": sign_payload(body),
        "kind": kind,
        "reason": reason,
        "path": crash_path,
        "at": ts,
    }


def upload(report: dict, endpoint: str, timeout: float = 15.0) -> dict:
    """上传到官网。失败不抛异常，返回 {ok:False,error}，由界面决定怎么提示。"""
    import urllib.request
    payload = json.dumps({
        "sig": report["sig"],
        "title": report["title"],
        "content": report["content"],
        "kind": report["kind"],
        "variant": report["variant"],
        "launcher_ver": report["launcher_ver"],
        "mods_count": report["mods_count"],
        "log_tail": report["log_tail"],
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(endpoint, data=payload, method="POST")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    req.add_header("User-Agent", "cogcraft-launcher/" + report["launcher_ver"])
    # 加密标识头：HMAC 覆盖整个请求体；服务端校验通过才收（简单鉴别，非安全边界）
    req.add_header("X-CogCraft-Crash-Sig", sign_payload(payload.decode("utf-8")))
    req.add_header("X-CogCraft-Crash-Ver", "1")
    try:
        try:
            import net as _n
            _ctx = _n._tls_ctx()
        except Exception:
            _ctx = None
        with urllib.request.urlopen(req, timeout=timeout, context=_ctx) as r:
            body = r.read().decode("utf-8", "replace")
        d = json.loads(body)
        return {"ok": bool(d.get("success")), "id": d.get("id"),
                "dedup": bool(d.get("dedup")), "raw": d}
    except Exception as e:
        return {"ok": False, "error": str(e)}


if __name__ == "__main__":
    import sys
    gd = sys.argv[1] if len(sys.argv) > 1 else "."
    got = newest_crash(gd)
    if not got:
        print("没有崩溃文件")
    else:
        p, t = got
        k, r = classify(t)
        print(f"文件: {p}\n类型: {k}\n原因: {r}\n疑似模组: {suspect_mods(t)}")
