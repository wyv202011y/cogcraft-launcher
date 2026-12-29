#!/usr/bin/env python3
"""资源包（engine/bundle.py）的导出 / 导入单测：不联网、不碰真客户端目录。"""
import hashlib
import os
import sys
import tempfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "engine"))
import bundle  # noqa: E402


def sha1(b):
    return hashlib.sha1(b).hexdigest()


def main():
    ok = 0
    bad = []

    def check(cond, name):
        nonlocal ok
        if cond:
            ok += 1
        else:
            bad.append(name)

    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "src")
        os.makedirs(os.path.join(src, "mods"))
        os.makedirs(os.path.join(src, "config"))
        m1 = b"AAAA-mod-1"
        m2 = b"BBBB-config"
        open(os.path.join(src, "mods", "a.jar"), "wb").write(m1)
        open(os.path.join(src, "config", "x.toml"), "wb").write(m2)
        # 玩家私货：不该被打进包里
        open(os.path.join(src, "mods", "extra.jar"), "wb").write(b"private")

        mf = {"updated": "2026-12-29 23:00:00", "variants": [{
            "id": "test-full", "name": "测试·高配", "files": [
                {"path": "mods/a.jar", "sha1": sha1(m1), "size": len(m1)},
                {"path": "config/x.toml", "sha1": sha1(m2), "size": len(m2)},
            ]}]}

        zp = os.path.join(td, "bundle.zip")
        r = bundle.export_bundle(src, mf, "test-full", zp)
        check(r.get("ok") is True and r.get("files") == 2, "导出 ok / 2 个文件")
        check(os.path.isfile(zp), "zip 落盘")
        with zipfile.ZipFile(zp) as z:
            names = sorted(z.namelist())
        check("bundle.json" in names, "带 bundle.json")
        check("mods/a.jar" in names and "config/x.toml" in names, "两个清单文件都在")
        check("mods/extra.jar" not in names, "玩家私货没被打进去")

        meta = bundle.read_bundle_meta(zp)
        check(meta.get("ok") and meta.get("variant") == "test-full", "读 meta")

        # 导到 new（空目录）：应写 2 个
        dst = os.path.join(td, "dst")
        os.makedirs(dst)
        r = bundle.import_bundle(zp, dst)
        check(r.get("ok") and r.get("applied") == 2 and r.get("failed_count") == 0, "导入写入 2 个")
        check(open(os.path.join(dst, "mods", "a.jar"), "rb").read() == m1, "内容正确")

        # 再导一次：全部跳过
        r = bundle.import_bundle(zp, dst)
        check(r.get("ok") and r.get("applied") == 0 and r.get("skipped") == 2, "重复导入全跳过")

        # 内容被篡改的条目：不落盘，进 failed
        bad_zip = os.path.join(td, "bad.zip")
        with zipfile.ZipFile(bad_zip, "w") as z:
            z.writestr("bundle.json", meta and __import__("json").dumps({
                "schema": 1, "variant": "test-full",
                "files": [{"path": "mods/a.jar", "sha1": sha1(b"something-else"), "size": 1}]}))
            z.writestr("mods/a.jar", b"tampered")
        dst2 = os.path.join(td, "dst2")
        os.makedirs(dst2)
        r = bundle.import_bundle(bad_zip, dst2)
        check(r.get("ok") and r.get("failed_count") == 1 and not os.path.exists(os.path.join(dst2, "mods", "a.jar")),
              "sha1 不符不落盘")

        # 不是资源包的 zip
        nz = os.path.join(td, "notbundle.zip")
        with zipfile.ZipFile(nz, "w") as z:
            z.writestr("readme.txt", "hi")
        r = bundle.import_bundle(nz, dst2)
        check(r.get("ok") is False and "bundle.json" in (r.get("error") or ""), "拒绝非资源包")

        # 路径穿越（../）条目必须被丢弃
        evil = os.path.join(td, "evil.zip")
        with zipfile.ZipFile(evil, "w") as z:
            z.writestr("bundle.json", __import__("json").dumps({
                "schema": 1, "variant": "test-full",
                "files": [{"path": "../../escape.txt", "sha1": sha1(b"x"), "size": 1}]}))
            z.writestr("../../escape.txt", b"x")
        r = bundle.import_bundle(evil, dst2)
        check(r.get("ok") and r.get("failed_count") == 1 and
              not os.path.exists(os.path.join(td, "escape.txt")), "路径穿越被丢弃")

        # strict 导出：文件缺失就不打
        os.remove(os.path.join(src, "mods", "a.jar"))
        zp2 = os.path.join(td, "b2.zip")
        r = bundle.export_bundle(src, mf, "test-full", zp2)
        check(r.get("ok") is False and "缺 1 个" in (r.get("error") or ""), "strict 导出拦缺失")

    print(f"bundle tests: {ok} passed, {len(bad)} failed")
    for b in bad:
        print("  FAIL:", b)
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
