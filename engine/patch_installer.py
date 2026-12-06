#!/usr/bin/env python3
"""
cogcraft 拼装引擎 —— NeoForge 安装器改写器

问题: NeoForge 官方安装器把下载地址写死在 install_profile.json 和 version.json 里,
      共 70 个 url 字段, 分属两个域名:
        maven.neoforged.net/releases/   (51 个) —— 大陆不可达
        libraries.minecraft.net/        (19 个) —— 能连但很慢
      安装器自带的 --mirror 参数实测无效 (只对 Forge 自家域名生效)。

做法: 解包安装器 jar, 把两个 JSON 里的下载 url 改写成国内可用的地址, 重新打包,
      再执行 --installClient。安装器内部的 processor 会从改写后的地址取构件。

      两套改写, 由调用方按顺序尝试:
        mirror(首选): 我们自己的 GitHub Release 资产, 按构件 sha1 命名(内容寻址,
                      换 NeoForge 版本只需补传新文件), 走 cdn.gh-proxy.com 取
                      —— 实测整包 4.3 MB/s, 大步长比 bmclapi 快两个数量级。
        bmcl(兜底):   老的分流方案。阿里云(Maven Central 镜像)覆盖 48/70,
                      neoforged 专属构件仍走 bmclapi(会 302 到 HIT 校园镜像)。

      为什么不继续用站点自托管: 玩家到站点是跨境链路, 30 MB 要一两分钟, 且把
      加载器安装的稳定性绑在自家小机器上。
"""

import zipfile, json, re, shutil, sys, os

OLD_PREFIX = "https://maven.neoforged.net/releases/"
MC_PREFIX = "https://libraries.minecraft.net/"

ALIYUN = "https://maven.aliyun.com/repository/public/"
BMCLAPI = "https://bmclapi2.bangbang93.com/maven/"

# 构件镜像: 一个 GitHub Release, 资产名 = <sha1><原扩展名>
MIRROR_REPO = "wyv202011y/cogcraft-launcher"
MIRROR_TAG = "nf-deps"
GH_PROXY = "https://cdn.gh-proxy.com/"

# 阿里云(= Maven Central 镜像)确实没有的构件, bmcl 兜底模式下必须留在 bmclapi
BMCLAPI_ONLY = (
    "net/neoforged/",
    "cpw/mods/",
    "net/minecraftforge/",
    "com/mojang/logging/",
)

TARGETS = ("install_profile.json", "version.json")

_PREFIXES = (OLD_PREFIX, MC_PREFIX)


def mirror_url(sha1: str, path: str) -> str:
    """构件 → 代理拼接后的 GitHub Release 资产地址"""
    return (GH_PROXY + f"https://github.com/{MIRROR_REPO}/releases/download/"
            f"{MIRROR_TAG}/{sha1}{os.path.splitext(path)[1]}")


# 模组镜像: 另一个 Release, 资产名 = <sha1>.jar（内容寻址，模组换版本只补新文件）
MOD_TAG = "mods"


def mod_mirror_url(sha1: str) -> str:
    """模组 sha1 → 代理拼接后的 GitHub Release 资产地址"""
    return (GH_PROXY + f"https://github.com/{MIRROR_REPO}/releases/download/"
            f"{MOD_TAG}/{sha1}.jar")


def _collect_sha1(node, out: dict) -> None:
    """递归收集 path → sha1 (构件清单里每个 artifact 都带 path 和 sha1)"""
    if isinstance(node, dict):
        art = node.get("artifact")
        if isinstance(art, dict) and art.get("path") and art.get("sha1"):
            out[art["path"]] = art["sha1"].lower()
        art2 = node.get("downloads")
        if isinstance(art2, dict):
            _collect_sha1(art2, out)
        for v in node.values():
            if isinstance(v, (dict, list)):
                _collect_sha1(v, out)
    elif isinstance(node, list):
        for v in node:
            _collect_sha1(v, out)


def _rewrite(node, sha_map: dict, primary: str, stats: dict) -> None:
    """原地改写所有下载 url"""
    if isinstance(node, dict):
        url = node.get("url")
        if isinstance(url, str):
            for pref in _PREFIXES:
                if url.startswith(pref):
                    path = url[len(pref):]
                    sha = sha_map.get(path)
                    if primary == "mirror" and sha:
                        node["url"] = mirror_url(sha, path)
                        stats["mirror"] += 1
                    else:
                        node["url"] = (BMCLAPI if path.startswith(BMCLAPI_ONLY)
                                       else ALIYUN) + path
                        stats["bmclapi" if path.startswith(BMCLAPI_ONLY)
                              else "aliyun"] += 1
                    break
        for v in node.values():
            if isinstance(v, (dict, list)):
                _rewrite(v, sha_map, primary, stats)
    elif isinstance(node, list):
        for v in node:
            _rewrite(v, sha_map, primary, stats)


def patch_json_text(text: str, primary: str = "mirror") -> tuple[str, dict]:
    """改写一段 JSON 文本里的下载地址，返回 (新文本, 统计)"""
    doc = json.loads(text)
    sha_map: dict = {}
    _collect_sha1(doc, sha_map)
    stats = {"mirror": 0, "aliyun": 0, "bmclapi": 0}
    _rewrite(doc, sha_map, primary, stats)
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":")), stats


def patch_installer(src_jar: str, dst_jar: str, primary: str = "mirror") -> dict:
    """生成改写后的安装器（primary: mirror 构件镜像 / bmcl 阿里云+bmclapi 分流）"""
    stats = {"files_patched": [], "mirror": 0, "aliyun": 0, "bmclapi": 0}
    tmp = dst_jar + ".tmp"

    with zipfile.ZipFile(src_jar, "r") as zin, \
         zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)

            if item.filename in TARGETS:
                try:
                    text = data.decode("utf-8")
                    new_text, st = patch_json_text(text, primary)
                    n = st["mirror"] + st["aliyun"] + st["bmclapi"]
                    if n > 0:
                        data = new_text.encode("utf-8")
                        stats["files_patched"].append(
                            f"{item.filename} (镜像 {st['mirror']} / 阿里云 {st['aliyun']}"
                            f" / bmclapi {st['bmclapi']})")
                        for k in ("mirror", "aliyun", "bmclapi"):
                            stats[k] += st[k]
                except Exception as e:
                    stats["files_patched"].append(f"{item.filename} 跳过: {e}")

            zout.writestr(item, data)

    os.replace(tmp, dst_jar)
    stats["dst_size"] = os.path.getsize(dst_jar)
    return stats


if __name__ == "__main__":
    src = sys.argv[1]
    dst = sys.argv[2] if len(sys.argv) > 2 else src.replace(".jar", "-cn.jar")
    primary = sys.argv[3] if len(sys.argv) > 3 else "mirror"
    st = patch_installer(src, dst, primary)
    print(f"源: {src}  ({os.path.getsize(src)} B)")
    print(f"产物: {dst}  ({st['dst_size']} B)  模式: {primary}")
    print(f"替换总数: {st['mirror'] + st['aliyun'] + st['bmclapi']}"
          f"  (镜像 {st['mirror']} / 阿里云 {st['aliyun']} / bmclapi {st['bmclapi']})")
    for f in st["files_patched"]:
        print(f"  - {f}")
