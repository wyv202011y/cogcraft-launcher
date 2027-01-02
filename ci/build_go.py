#!/usr/bin/env python3
"""2.0（Go + Wails v3）构建脚本：在各自平台的 runner 上打测试包。

用法：python3 ci/build_go.py <x64|arm64>

  产出一律带 `2-` 字样，方便和 1.x（PyInstaller 构建）区分：
    Windows → dist/cogcraft-2-win-x64.zip         （cogcraft.exe + runtime/ 自带 JRE）
    macOS   → dist/cogcraft-2-mac-arm64.zip       （cogcraft.app，ad-hoc 签名）
    Linux   → dist/cogcraft-2-linux-x64/          （目录；Linux 需要 GTK4 开发库，只作本机构建验证）

复用 1.x 的 ci/prepare_jre.py 准备 JRE（jlink 精简，≈70MB）。
"""
from __future__ import annotations

import os
import platform as pf
import re
import shutil
import subprocess
import sys
import time
import zipfile

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run(cmd, env=None, check=True):
    print("+", " ".join(str(c) for c in cmd), flush=True)
    subprocess.run(cmd, check=check, cwd=ROOT, env=env)


def goos() -> str:
    return {"win32": "windows", "darwin": "darwin", "linux": "linux"}[sys.platform]


def version_stamp() -> str:
    """正式版 tag（v2.0.0-YYYYMMDD）或 COGCRAFT_VERSION 给定 → 正式版本号（2.0.0）；
    否则 2.0.0-dev.<短 sha>.<日期>：测试包一眼能看出是哪次提交。"""
    env = os.environ.get("COGCRAFT_VERSION", "").strip()
    if env:
        return env.lstrip("v")
    ref = os.environ.get("GITHUB_REF", "").strip()
    if ref.startswith("refs/tags/"):
        m = re.match(r"^v(\d+\.\d+\.\d+)-\d{8}$", ref[len("refs/tags/"):])
        if m:
            return m.group(1)
    try:
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                             capture_output=True, text=True).stdout.strip()
    except Exception:
        sha = ""
    day = time.strftime("%Y%m%d")
    return f"2.0.0-dev.{sha or 'nogit'}.{day}"


def build_binary(goarch: str, out_path: str, ver: str) -> None:
    env = os.environ.copy()
    # Windows: 纯 Go（go-webview2 不要 cgo）；macOS: cgo + 系统 WKWebView
    env["CGO_ENABLED"] = "0" if sys.platform == "win32" else "1"
    env.setdefault("GOPROXY", "https://proxy.golang.org,direct")
    # 仓库根有个 1.x 留下的 vendor/ 目录（WebView2 SDK 的 dll），Go 会误当成依赖 vendor 模式；
    # 强制走 module 模式（本地 shell 里 GOFLAGS=-mod=mod 就是这个效果）。
    env["GOFLAGS"] = "-mod=mod"
    ldflags = f"-s -w -X cogcraft.top/launcher/internal/app.Version={ver}"
    if sys.platform == "win32":
        ldflags += " -H=windowsgui"  # 双击不弹控制台黑框（等价于 Wails CLI 的默认行为）
        # exe 的图标/版本信息/manifest：先生成资源对象（根目录的 rsrc_windows_<arch>.syso 会被 go build 自动链接）
        run(["go", "run", "./tools/genwinres", "-arch", goarch, "-ver", ver], env=env)
    run(["go", "build", "-tags", "desktop production", "-trimpath",
         "-ldflags", ldflags, "-o", out_path, "."], env=env)


def copy_runtime(dst_dir: str) -> None:
    """把 ci/prepare_jre.py 备好的 runtime/ 放到 exe 旁边（store.BundledJava 找 `runtime/bin/java`）。"""
    src = os.path.join(ROOT, "runtime")
    if not os.path.isdir(src):
        raise SystemExit("runtime/ 不存在 —— prepare_jre.py 没跑成？")
    dst = os.path.join(dst_dir, "runtime")
    if os.path.exists(dst):
        shutil.rmtree(dst)
    shutil.copytree(src, dst, symlinks=True)


def zip_dir(src_dir: str, zip_path: str, arc_root: str | None = None) -> None:
    """普通 zip（Windows/Linux 用）；文件名保留可执行位由平台 loader 忽略，无需处理。"""
    if os.path.exists(zip_path):
        os.remove(zip_path)
    base = os.path.dirname(src_dir)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for dirpath, _, files in os.walk(src_dir):
            for fn in files:
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, base)
                z.write(full, rel)
    print(f"+ zip: {zip_path}  {os.path.getsize(zip_path) / 1048576:.1f} MB", flush=True)


INFO_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>CogCraft</string>
  <key>CFBundleDisplayName</key><string>像素工坊</string>
  <key>CFBundleIdentifier</key><string>top.cogcraft.launcher</string>
  <key>CFBundleExecutable</key><string>cogcraft</string>
  <key>CFBundleIconFile</key><string>icon.icns</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>{ver}</string>
  <key>CFBundleVersion</key><string>{ver}</string>
  <key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
  <key>LSMinimumSystemVersion</key><string>11.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSPrincipalClass</key><string>NSApplication</string>
</dict>
</plist>
"""


def build_mac_app(arch: str, ver: str) -> str:
    dist = os.path.join(ROOT, "dist")
    os.makedirs(dist, exist_ok=True)
    app = os.path.join(dist, "cogcraft.app")
    if os.path.exists(app):
        shutil.rmtree(app)
    macos = os.path.join(app, "Contents", "MacOS")
    os.makedirs(macos, exist_ok=True)
    with open(os.path.join(app, "Contents", "Info.plist"), "w", encoding="utf-8") as f:
        f.write(INFO_PLIST.format(ver=ver))
    with open(os.path.join(app, "Contents", "PkgInfo"), "w", encoding="utf-8") as f:
        f.write("APPL????")
    # Finder/Dock 的图标来自 bundle 里的 icon.icns（Info.plist 的 CFBundleIconFile 指它）
    res_dir = os.path.join(app, "Contents", "Resources")
    os.makedirs(res_dir, exist_ok=True)
    icns = os.path.join(ROOT, "assets", "icon.icns")
    if os.path.exists(icns):
        shutil.copy2(icns, os.path.join(res_dir, "icon.icns"))
    build_binary("arm64" if arch == "arm64" else "amd64", os.path.join(macos, "cogcraft"), ver)
    # JRE 放 Contents/Resources/：放 Contents/MacOS 里 codesign 会把 runtime 当嵌套代码报
    # "code object is not signed at all"；Resource 目录是资源位，ad-hoc 签名能过（同 1.x）。
    copy_runtime(os.path.join(app, "Contents", "Resources"))
    # ad-hoc 签名（改了 Info.plist 之后必须重签，否则 Gatekeeper 报「已损坏」）
    run(["codesign", "--force", "--sign", "-", app])
    zip_path = os.path.join(dist, f"cogcraft-2-mac-{arch}.zip")
    if os.path.exists(zip_path):
        os.remove(zip_path)
    # ditto 才保得住 .app 里的符号链接 / 可执行位
    run(["ditto", "-c", "-k", "--keepParent", app, zip_path])
    print(f"+ zip: {zip_path}  {os.path.getsize(zip_path) / 1048576:.1f} MB", flush=True)
    return zip_path


def main() -> None:
    arch = sys.argv[1] if len(sys.argv) > 1 else ("arm64" if pf.machine() in ("arm64", "aarch64") else "x64")
    if arch not in ("x64", "arm64"):
        raise SystemExit("用法: python3 ci/build_go.py <x64|arm64>")
    ver = version_stamp()
    print(f"== CogCraft 2.0 构建: {goos()}-{arch} 版本 {ver}", flush=True)

    jre_platform = {"win32": "windows", "darwin": "mac", "linux": "linux"}[sys.platform]
    jre_arch = "aarch64" if arch == "arm64" else "x64"
    run([sys.executable, os.path.join("ci", "prepare_jre.py"), jre_platform, jre_arch])

    dist = os.path.join(ROOT, "dist")
    os.makedirs(dist, exist_ok=True)

    if sys.platform == "darwin":
        build_mac_app(arch, ver)
    elif sys.platform == "win32":
        stage = os.path.join(dist, "cogcraft-2-win-x64")
        if os.path.exists(stage):
            shutil.rmtree(stage)
        os.makedirs(stage)
        build_binary("amd64" if arch == "x64" else "arm64", os.path.join(stage, "cogcraft.exe"), ver)
        copy_runtime(stage)
        lic = os.path.join(ROOT, "LICENSE")
        if os.path.exists(lic):
            shutil.copy2(lic, stage)
        zip_dir(stage, os.path.join(dist, "cogcraft-2-win-x64.zip"))
    else:
        stage = os.path.join(dist, f"cogcraft-2-linux-{arch}")
        if os.path.exists(stage):
            shutil.rmtree(stage)
        os.makedirs(stage)
        build_binary("amd64" if arch == "x64" else "arm64", os.path.join(stage, "cogcraft"), ver)
        copy_runtime(stage)
        print(f"+ 目录: {stage}", flush=True)


if __name__ == "__main__":
    main()
