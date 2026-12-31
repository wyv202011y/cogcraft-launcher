#!/usr/bin/env python3
"""资源包（bundle）：把一个客户端变体的文件打成一个 zip，玩家导入后跳过大量下载。

为什么要它：国内玩家从外链（modrinth CDN / GitHub 代理 / 自家香港站）拉 500MB+
的模组与配置又慢又不稳。管理员把已同步好的客户端目录导出成一个 zip 丢 QQ 群文件，
国内 QQ 群文件下载速度是几十 MB/s；玩家在启动器里「导入资源包」解到自己的客户端
目录，之后正常同步只剩增量（多半是 0 个文件）。

包格式（普通 zip，全部是相对路径，和清单里的 path 一致）：

    bundle.json        {"schema":1, "variant":"test-full", "title":"测试·高配",
                        "manifest_updated":"...", "created":"...",
                        "files":[{"path":"mods/x.jar","size":123,"sha1":"..."}, ...]}
    mods/...           清单里该变体的文件，原路径原文件名
    config/...

只带清单里该变体列出的文件（不多带玩家的私货），并且每个文件导出前/导入后各校验一次
sha1 —— 内容不对的文件绝不落进客户端目录。
"""

from __future__ import annotations

import json
import os
try:
    import wincompat
except ImportError:   # 按包导入（from engine import xxx）时 engine 目录不在 sys.path
    from engine import wincompat  # type: ignore
import time
import zipfile

SCHEMA = 1
META_NAME = "bundle.json"


def _norm_rel(rel: str) -> str | None:
    """清单里的 path → zip 内用的相对路径；不安全的（..、绝对路径、盘符）返回 None。"""
    s = str(rel or "").strip().replace("\\", "/").lstrip("/")
    if not s or s == "." or s == "..":
        return None
    parts = s.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    if ":" in parts[0]:                      # C:/xxx 这种
        return None
    return s


def _sha1_file(path: str, chunk: int = 1 << 20) -> str:
    import hashlib
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(chunk), b""):
            h.update(b)
    return h.hexdigest()


def find_variant(manifest: dict, variant_id: str) -> dict | None:
    for v in (manifest or {}).get("variants") or []:
        if isinstance(v, dict) and v.get("id") == variant_id:
            return v
    return None


def export_bundle(game_dir: str, manifest: dict, variant_id: str, dest_zip: str,
                  progress=None, strict: bool = True) -> dict:
    """把 game_dir 里属于 variant_id 的文件打成 dest_zip。

    返回 {"ok":True,"files":N,"bytes":..,"missing":[...],"mismatch":[...],"path":..,"size":..}
    strict=True 时：文件缺失或 sha1 不符就不打（管理员导出的一定是完整且正确的一份）。
    strict=False：能带的都带（缺的记进 missing）。
    """
    v = find_variant(manifest, variant_id)
    if not v:
        return {"ok": False, "error": f"清单里没有变体 {variant_id}"}
    listed = v.get("files") or []
    todo, missing, mismatch = [], [], []
    for f in listed:
        rel = _norm_rel(f.get("path"))
        if not rel:
            continue
        src = os.path.join(game_dir, rel.replace("/", os.sep))
        if not os.path.isfile(src):
            missing.append(rel)
            continue
        want = (f.get("sha1") or "").lower()
        if want and _sha1_file(src) != want:
            mismatch.append(rel)
            if strict:
                continue
        todo.append((rel, src, int(f.get("size") or os.path.getsize(src)),
                     want or _sha1_file(src)))

    if strict and (missing or mismatch):
        return {"ok": False,
                "error": ("导出失败：客户端里这份文件不全/不对（先让启动器同步完再导出）"
                          f"缺 {len(missing)} 个，内容不符 {len(mismatch)} 个"),
                "missing": missing[:20], "mismatch": mismatch[:20]}

    tmp = dest_zip + ".part"
    total = len(todo)
    nbytes = 0
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
            meta = {
                "schema": SCHEMA,
                "variant": variant_id,
                "title": v.get("name") or variant_id,
                "manifest_updated": (manifest or {}).get("updated") or "",
                "created": time.strftime("%Y-%m-%d %H:%M:%S"),
                "files": [{"path": rel, "size": size, "sha1": sha}
                          for rel, _src, size, sha in todo],
            }
            z.writestr(META_NAME, json.dumps(meta, ensure_ascii=False, indent=1))
            for i, (rel, src, size, _sha) in enumerate(todo):
                z.write(src, rel)
                nbytes += size
                if progress:
                    try:
                        progress(i + 1, total)
                    except Exception:
                        pass
        wincompat.replace_retry(tmp, dest_zip)
    except Exception as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return {"ok": False, "error": f"写资源包失败：{e}"}

    return {"ok": True, "variant": variant_id, "title": v.get("name") or variant_id,
            "files": total, "bytes": nbytes, "missing": missing[:20],
            "mismatch": mismatch[:20], "path": dest_zip,
            "size": os.path.getsize(dest_zip),
            "name": os.path.basename(dest_zip)}


def read_bundle_meta(zip_path: str) -> dict:
    """只读 bundle.json（给 UI 预览用）。返回 {"ok":..., "variant":..., "files":N, ...}"""
    try:
        with zipfile.ZipFile(zip_path) as z:
            meta = json.loads(z.read(META_NAME).decode("utf-8"))
    except KeyError:
        return {"ok": False, "error": "这不是资源包（里面没有 bundle.json）"}
    except Exception as e:
        return {"ok": False, "error": f"读不了这个 zip：{e}"}
    if not isinstance(meta, dict) or int(meta.get("schema") or 0) != SCHEMA:
        return {"ok": False, "error": "资源包格式不认识（可能太新或太旧）"}
    return {"ok": True, "variant": meta.get("variant") or "",
            "title": meta.get("title") or "", "files": len(meta.get("files") or []),
            "manifest_updated": meta.get("manifest_updated") or "",
            "created": meta.get("created") or ""}


def import_bundle(zip_path: str, game_dir: str, progress=None,
                  verify: bool = True) -> dict:
    """把资源包解到 game_dir。每个文件都校验 sha1，不符的不落盘（记进 failed）。

    不会删任何东西：包里没提到的文件原样保留。解完正常同步会自己补齐差异。
    """
    try:
        z = zipfile.ZipFile(zip_path)
    except Exception as e:
        return {"ok": False, "error": f"打不开这个 zip：{e}"}
    with z:
        try:
            meta = json.loads(z.read(META_NAME).decode("utf-8"))
        except KeyError:
            return {"ok": False, "error": "这不是资源包（里面没有 bundle.json）"}
        except Exception as e:
            return {"ok": False, "error": f"bundle.json 坏了：{e}"}
        if not isinstance(meta, dict) or int(meta.get("schema") or 0) != SCHEMA:
            return {"ok": False, "error": "资源包格式不认识（可能太新或太旧）"}
        entries = [f for f in (meta.get("files") or [])
                   if isinstance(f, dict) and f.get("path")]
        if not entries:
            return {"ok": False, "error": "资源包里没有文件清单"}

        names = set(z.namelist())
        applied = 0
        skipped = 0
        failed: list[str] = []
        total = len(entries)
        for i, f in enumerate(entries):
            rel = _norm_rel(f.get("path"))
            want = (f.get("sha1") or "").lower()
            if not rel or rel not in names:
                failed.append(str(f.get("path")))
                continue
            dest = os.path.join(game_dir, rel.replace("/", os.sep))
            try:
                os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
                tmp = dest + ".bundlepart"
                with z.open(rel) as src, open(tmp, "wb") as out:
                    while True:
                        b = src.read(1 << 18)
                        if not b:
                            break
                        out.write(b)
                if verify and want and _sha1_file(tmp) != want:
                    os.remove(tmp)
                    failed.append(rel)
                    continue
                # 同目录里已经一模一样的就不重复写（省 IO，也让「导入了 N 个」更实）
                try:
                    if os.path.isfile(dest) and os.path.getsize(dest) == os.path.getsize(tmp) \
                            and (not want or _sha1_file(dest) == want):
                        os.remove(tmp)
                        skipped += 1
                        if progress:
                            progress(i + 1, total)
                        continue
                except OSError:
                    pass
                wincompat.replace_retry(tmp, dest)
                applied += 1
            except Exception:
                failed.append(rel)
            if progress:
                try:
                    progress(i + 1, total)
                except Exception:
                    pass

    return {"ok": True, "variant": meta.get("variant") or "",
            "title": meta.get("title") or "", "applied": applied, "skipped": skipped,
            "failed": failed[:20], "failed_count": len(failed), "total": total}
