#!/usr/bin/env python3
"""用 PyInstaller 打当前平台的包，产出 dist/cogcraft-<平台>-<架构>.zip

PyInstaller 不能交叉编译，所以每个平台各用自己的 runner 打。
用法：python3 ci/build.py <arm64|x64>
"""
from __future__ import annotations
import os
import platform as pf
import re
import shutil
import subprocess
import sys
import zipfile

# Windows runner 的控制台是 cp1252，直接 print 中文会 UnicodeEncodeError
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SEP = ";" if os.name == "nt" else ":"          # --add-data 的分隔符各平台不同


def run(cmd: list[str]) -> None:
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, cwd=ROOT)


def app_version() -> str:
    """版本号只在 app.py 有一份 VERSION，别在打包脚本里再写一个常量。"""
    with open(os.path.join(ROOT, "app.py"), encoding="utf-8") as f:
        for line in f:
            m = re.match(r"""^VERSION\s*=\s*["']([^"']+)["']""", line)
            if m:
                return m.group(1)
    raise SystemExit("app.py 里没找到 VERSION")


def inject_mac_version(app_dir: str, ver: str) -> None:
    """把版本号写进 .app 的 Info.plist，然后重新做一次临时签名。

    PyInstaller 只会在 Info.plist 里写 0.0.0（版本号来自它自己的命令行参数），
    访达「显示简介」和系统报告里就显示 0.0.0，跟 latest.json 对不上。

    ⚠️ 顺序不能反：PyInstaller 打完包已经做过一次 ad-hoc 签名，
    而 `_CodeSignature/CodeResources` 里记着 Info.plist 的哈希 —— 改完 plist
    封条就失效，玩家拿到的是「已损坏、无法打开」的包。所以改完必须 codesign --force 重签。
    不加 --deep：包里嵌套的 JRE 二进制签名本来就是好的，只重签外层就够，
    --deep 反而会把它们连同 entitlements 一起覆盖掉。
    """
    plist = os.path.join(app_dir, "Contents", "Info.plist")
    run(["plutil", "-replace", "CFBundleShortVersionString", "-string", ver, plist])
    run(["plutil", "-replace", "CFBundleVersion", "-string", ver, plist])
    run(["codesign", "--force", "--sign", "-", app_dir])

    got = subprocess.run(["plutil", "-extract", "CFBundleShortVersionString", "raw", plist],
                         capture_output=True, text=True).stdout.strip()
    assert got == ver, f"Info.plist 版本号没写进去：{got!r} != {ver!r}"


def build_dmg(ver: str, sysname: str, arch: str) -> str:
    """把 dist/cogcraft.app 装进 dmg（首次安装用；自更新仍然走 zip）。

    布局：卷里 cogcraft.app + 指向 /Applications 的快捷方式 —— 拖进去就装好。
    不签名不公证：Gatekeeper 拦的是 .app 本身，dmg 外壳不解决（首次仍要右键「打开」）。
    名字跟 zip 对齐：cogcraft-mac-arm64.dmg。
    """
    stage = os.path.join(ROOT, "dist", "dmg-stage")
    if os.path.exists(stage):
        shutil.rmtree(stage)
    os.makedirs(stage)
    # 跟打 zip 同一个理由：ditto 才保得住 .app 里的符号链接 / 扩展属性
    run(["ditto", os.path.join("dist", "cogcraft.app"), os.path.join(stage, "cogcraft.app")])
    os.symlink("/Applications", os.path.join(stage, "Applications"))

    dmg_name = f"cogcraft-{sysname}-{arch}.dmg"
    dmg_path = os.path.join(ROOT, "dist", dmg_name)
    if os.path.exists(dmg_path):
        os.remove(dmg_path)
    run(["hdiutil", "create", "-volname", "CogCraft", "-srcfolder", stage,
         "-ov", "-format", "UDZO", dmg_path])
    size = os.path.getsize(dmg_path)
    print(f"\ndmg: {dmg_path}  {size / 1048576:.1f} MB", flush=True)
    assert size > 20 * 1048576, "dmg 太小，说明 .app 没进去"

    # 真挂上去看一眼：app 在、Applications 是指向 /Applications 的符号链接
    run(["hdiutil", "verify", dmg_path])
    mnt = os.path.join(ROOT, "dist", ".dmg-mnt")
    os.makedirs(mnt, exist_ok=True)
    run(["hdiutil", "attach", "-nobrowse", "-readonly", "-mountpoint", mnt, dmg_path])
    try:
        assert os.path.isdir(os.path.join(mnt, "cogcraft.app")), "dmg 里没有 cogcraft.app"
        link = os.path.join(mnt, "Applications")
        assert os.path.islink(link) and os.readlink(link) == "/Applications", \
            "dmg 里的 Applications 快捷方式不对"
        print("+ dmg 内容检查通过：cogcraft.app + Applications -> /Applications", flush=True)
    finally:
        subprocess.run(["hdiutil", "detach", mnt, "-quiet"], cwd=ROOT, check=False)
        shutil.rmtree(mnt, ignore_errors=True)
        shutil.rmtree(stage, ignore_errors=True)
    return dmg_path
    info = subprocess.run(["codesign", "-dv", "--verbose=2", app_dir],
                          capture_output=True, text=True)
    detail = (info.stderr or info.stdout).strip().splitlines()
    print(f"+ Info.plist 版本号 {got}", flush=True)
    print("+ 重签后签名信息:", flush=True)
    for line in detail[:5]:
        print("   ", line, flush=True)


def write_win_version_file(path: str, ver: str) -> None:
    """生成 PyInstaller 的 --version-file（exe「属性→详细信息」里的版本与说明）。

    没有版本资源的话属性页全是空白；SmartScreen / 杀软对「无厂商、无版本」的 exe 更警惕。
    版本号同样只从 app.py 的 VERSION 来。
    """
    nums = [int(x) for x in re.findall(r"\d+", ver)[:3]]
    nums += [0] * (3 - len(nums))
    tup = f"({nums[0]},{nums[1]},{nums[2]},0)"
    sver = ".".join(str(x) for x in nums)
    txt = f"""VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={tup},
    prodvers={tup},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
    ),
  kids=[
    StringFileInfo(
      [
      StringTable(
        '080404B0',
        [StringStruct('CompanyName', 'CogCraft'),
        StringStruct('FileDescription', 'CogCraft 启动器'),
        StringStruct('FileVersion', '{sver}'),
        StringStruct('InternalName', 'cogcraft'),
        StringStruct('OriginalFilename', 'cogcraft.exe'),
        StringStruct('ProductName', 'CogCraft 启动器'),
        StringStruct('ProductVersion', '{sver}')])
      ]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])
  ]
)
"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(txt)
    print(f"+ Windows 版本资源: {ver} → {path}", flush=True)


def overlay_webview2_sdk() -> None:
    """把仓库 vendor/webview2-sdk 里的 WebView2 .NET SDK 覆盖进 pip 装的 pywebview。

    为什么要覆盖：pywebview 6.2.1 自带的 SDK 是 1.0.3856.49（配套 Runtime 146），
    而玩家机的系统 Runtime 已是 159/160。上游自己在 12-14 / 12-30 两次升了这几个 DLL
    （1.0.4402.50 → 1.0.4443.33）却没发新版，pip 装到的最新正式版永远带着老 SDK。
    覆盖只换 DLL 字节，pywebview 的 Python 代码一行不改。
    """
    src = os.path.join(ROOT, "vendor", "webview2-sdk")
    assert os.path.isdir(src), "缺少 vendor/webview2-sdk"
    import importlib.util
    spec = importlib.util.find_spec("webview")
    assert spec and spec.submodule_search_locations, "没装 pywebview"
    pkg = list(spec.submodule_search_locations)[0]
    n = 0
    for dirpath, _dirs, files in os.walk(src):
        for f in files:
            if not f.lower().endswith(".dll"):
                continue
            sp = os.path.join(dirpath, f)
            rel = os.path.relpath(sp, src)
            dst = os.path.join(pkg, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(sp, dst)
            n += 1
            print(f"+ WebView2 SDK 覆盖: {rel} ({os.path.getsize(dst)} B)", flush=True)
    assert n >= 3, f"vendor/webview2-sdk 里 DLL 太少（{n} 个）"
    print(f"+ WebView2 SDK 已覆盖 {n} 个 DLL → {pkg}", flush=True)


def verify_webview2_sdk_in_dist() -> None:
    """打完包确认进包的是 vendor 那份 SDK（不是 pywebview 自带的老 DLL）。"""
    exp = os.path.getsize(os.path.join(
        ROOT, "vendor", "webview2-sdk", "lib", "Microsoft.Web.WebView2.Core.dll"))
    hits = []
    for dp, _dn, fn in os.walk(os.path.join(ROOT, "dist", "cogcraft")):
        if "Microsoft.Web.WebView2.Core.dll" in fn:
            hits.append(os.path.join(dp, "Microsoft.Web.WebView2.Core.dll"))
    assert hits, "包里没找到 WebView2 Core.dll"
    got = os.path.getsize(hits[0])
    assert got == exp, f"包内 WebView2 SDK 不对：Core.dll {got} B，vendor 那份是 {exp} B（1.0.4443.33）"
    print(f"+ 包内 WebView2 SDK: {hits[0]} {got} B（1.0.4443.33，与 vendor 一致）", flush=True)


def main() -> None:
    arch = sys.argv[1] if len(sys.argv) > 1 else ("arm64" if pf.machine() in ("arm64", "aarch64") else "x64")
    sysname = {"darwin": "mac", "win32": "windows", "linux": "linux"}.get(sys.platform, sys.platform)
    jre_platform = {"darwin": "mac", "win32": "windows"}.get(sys.platform, "linux")
    jre_arch = "aarch64" if arch == "arm64" else "x64"

    # certifi 必须显式装：--collect-data certifi 找不到包会让打包直接失败，
    # 而且下载用的根证书就来自它的 cacert.pem。
    run([sys.executable, "-m", "pip", "install", "--upgrade", "pip",
         "pywebview", "pyinstaller", "certifi"])
    run([sys.executable, os.path.join("ci", "prepare_jre.py"), jre_platform, jre_arch])
    # Windows：把自带的 WebView2 .NET SDK（1.0.4443.33）覆盖进 pip 装的 pywebview（它自带的是 1.0.3856.49）
    if sys.platform == "win32":
        overlay_webview2_sdk()

    args = [
        # 用 -m 而不是裸 pyinstaller：Windows 上 Scripts 目录未必在 PATH 里
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--windowed", "--onedir",
        "--name", "cogcraft",
        # 引擎与界面要跟着走；runtime 是自带 JRE（app.py 的 bundled_java() 找它）
        "--add-data", f"ui{SEP}ui",
        "--add-data", f"engine{SEP}engine",
        "--add-data", f"runtime{SEP}runtime",
        "--add-data", f"manifest.example.json{SEP}.",
        # 下载走 urllib，根证书必须和 requests 同源（certifi 的 cacert.pem）。
        # 不显式收进来，macOS 冻结包里就没有可信根证书，HTTPS 下载全崩。
        "--collect-data", "certifi",
    ]
    # 各平台的 pywebview 后端不一样，只隐藏导入对应的那个
    if sys.platform == "darwin":
        args += ["--osx-bundle-identifier", "top.cogcraft.launcher",
                 "--hidden-import", "webview.platforms.cocoa"]
    elif sys.platform == "win32":
        args += ["--hidden-import", "webview.platforms.winforms",
                 "--hidden-import", "clr",
                 # 改资源位置的兜底目录框用 tkinter（函数内 import，静态扫不到）
                 "--hidden-import", "tkinter",
                 "--hidden-import", "tkinter.filedialog",
                 "--collect-all", "webview",
                 # 别用 UPX：压过的 exe 是杀软误报大户，还拖慢首次启动
                 "--noupx"]
        # exe 的版本资源（属性→详细信息）：没有的话全是空白，SmartScreen/杀软对「无厂商
        # 无版本」的 exe 更警惕。版本号同样只从 app.py 的 VERSION 来。
        try:
            vf = os.path.join(ROOT, "build", "win_version_info.txt")
            os.makedirs(os.path.dirname(vf), exist_ok=True)
            write_win_version_file(vf, app_version())
            args += ["--version-file", vf]
        except Exception as e:
            print(f"! 生成 Windows 版本资源失败（不影响打包）: {e}", flush=True)
    else:
        # Linux 不发布（2026-11-24 定）。Linux 没有系统级 webview，只有两条路：
        # Qt（把整个 Chromium 塞进包里，实测 327 MB，是 mac/win 的 5 倍多）或
        # GTK（包小但要求用户机器装 webkit2gtk）。两条都不值当，Linux 版直接不做。
        # 若将来要恢复：PyQt5 那几个模块是 pywebview 延迟 import 的，PyInstaller
        # 静态扫不到，必须显式 --hidden-import；而且项目和 venv 都不能放在含中文的
        # 路径下（Qt 的 QLibraryInfo 会把中文解成 ?，PyInstaller 报插件目录不存在）。
        raise SystemExit(
            "Linux 版不发布。这个分支只在 macOS / Windows 上打包，"
            "要恢复见 ci/build.py 里这段注释。"
        )
    # 图标：mac 必须 .icns（PyInstaller 会自动写进 CFBundleIconFile），win 用 .ico。
    # 上次打成默认 Python 图标就是因为这里没传 --icon、仓库里也没有素材。
    icon = None
    if sys.platform == "darwin" and os.path.exists(os.path.join(ROOT, "assets", "icon.icns")):
        icon = os.path.join("assets", "icon.icns")
    elif sys.platform == "win32" and os.path.exists(os.path.join(ROOT, "assets", "icon.ico")):
        icon = os.path.join("assets", "icon.ico")
    if icon:
        args += ["--icon", icon]
        print(f"+ 使用图标: {icon}", flush=True)
    else:
        print("! 没找到图标素材，产物将使用 PyInstaller 默认图标", flush=True)

    args.append("app.py")
    run(args)

    # Windows：确认进包的是 vendor 那份 WebView2 SDK（1.0.4443.33），不是 pywebview 自带的老 DLL
    if sys.platform == "win32":
        verify_webview2_sdk_in_dist()

    # 校验图标真的进了包（不然等于没设）
    if sys.platform == "darwin" and icon:
        res_dir = os.path.join(ROOT, "dist", "cogcraft.app", "Contents", "Resources")
        icns = [f for f in os.listdir(res_dir) if f.endswith(".icns")] if os.path.isdir(res_dir) else []
        assert icns, "macOS 包内没有 .icns，图标没打进去"
        print(f"+ 包内图标: {icns}", flush=True)

    # 版本号：Info.plist 里的 0.0.0 会让访达「显示简介」和系统报告对不上 latest.json
    if sys.platform == "darwin":
        ver = app_version()
        print(f"+ app.py VERSION = {ver}", flush=True)
        inject_mac_version(os.path.join(ROOT, "dist", "cogcraft.app"), ver)

    # 打包：mac 必须是 .app，用 ditto 才保得住符号链接
    out_name = f"cogcraft-{sysname}-{arch}.zip"
    out_path = os.path.join(ROOT, "dist", out_name)
    if sys.platform == "darwin":
        run(["ditto", "-c", "-k", "--sequesterRsrc", "--keepParent",
             os.path.join("dist", "cogcraft.app"), out_path])
    else:
        target = os.path.join("dist", "cogcraft")
        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
            for dirpath, _dirs, files in os.walk(target):
                for f in files:
                    full = os.path.join(dirpath, f)
                    z.write(full, os.path.relpath(full, os.path.join(ROOT, "dist")))
    size = os.path.getsize(out_path)
    print(f"\n产物: {out_path}  {size / 1048576:.1f} MB", flush=True)
    assert size > 20 * 1048576, "产物太小，说明 JRE 或引擎没打进去"

    # macOS 额外出一份 dmg（首次安装的「拖进 Applications」体验；自更新只用 zip）
    if sys.platform == "darwin":
        build_dmg(ver, sysname, arch)


if __name__ == "__main__":
    main()
