#!/usr/bin/env python3
"""从 assets/icon-1024.png 生成启动器各平台图标：
  assets/icon.png  256×256（main.go 内嵌，窗口图标）
  assets/icon.ico  16/24/32/48/64/128/256（Windows exe，tools/genwinres 读）
  assets/icon.icns 多尺寸 PNG 载荷（macOS .app，build_go.py 拷进 Contents/Resources）

源图：assets/icon.svg（官网左上角 .brand-mark），chromium headless 渲成 1024 PNG 后放这里。
"""
import io
import os
import struct

from PIL import Image

RESAMPLE = Image.Resampling.LANCZOS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS = os.path.join(ROOT, "assets")


def main() -> None:
    src = Image.open(os.path.join(ASSETS, "icon-1024.png")).convert("RGBA")
    if src.size != (1024, 1024):
        raise SystemExit(f"icon-1024.png 必须是 1024×1024，当前 {src.size}")

    src.resize((256, 256), RESAMPLE).save(os.path.join(ASSETS, "icon.png"))

    src.save(os.path.join(ASSETS, "icon.ico"), format="ICO",
             sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])

    # icns 类型 → 像素尺寸（对齐 macOS 图标规范；PNG 载荷，macOS 10.7+ 原生支持）
    types = [("icp4", 16), ("icp5", 32), ("icp6", 64), ("ic07", 128), ("ic08", 256),
             ("ic09", 512), ("ic10", 1024), ("ic11", 32), ("ic12", 64), ("ic13", 256), ("ic14", 512)]
    chunks = b""
    for t, n in types:
        im = src if n == 1024 else src.resize((n, n), RESAMPLE)
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        data = buf.getvalue()
        chunks += t.encode("ascii") + struct.pack(">I", len(data) + 8) + data
    with open(os.path.join(ASSETS, "icon.icns"), "wb") as f:
        f.write(b"icns" + struct.pack(">I", len(chunks) + 8) + chunks)

    for f in ("icon.png", "icon.ico", "icon.icns"):
        print(f, os.path.getsize(os.path.join(ASSETS, f)))


if __name__ == "__main__":
    main()
