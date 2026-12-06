#!/usr/bin/env python3
"""主题自检：颜色只能写在 style.css 的两块调色板里。

查三件事：
  1. style.css 正文、index.html、ui/js/*.js 里不能出现颜色字面量（#rrggbb / rgba()）
     —— 写了就绕过主题，浅色下会留深色斑块；
  2. 正文里用到的 var(--x) 必须在深色和浅色两块里都有定义（少一个 = 那个主题下回落成默认值）；
  3. 两块调色板的 token 名称必须一一对应（免得只加了一边）。

跑法：python3 tests/check_theme.py
"""
import glob
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CSS = os.path.join(ROOT, "ui", "style.css")

COLOR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b|rgba?\(\s*\d")

# 这些不是主题令牌，是 JS 按元素动态塞进去的运行时变量（如进度条百分比），
# 调色板里不该有它们，自检时放过。
RUNTIME_VARS = {"--fill"}


def split_css(text):
    """把 style.css 拆成 (深色块, 浅色块, 正文)。"""
    m_dark = re.search(r":root\{(.*?)\n\}", text, re.S)
    m_light = re.search(r'html\[data-theme="light"\]\{(.*?)\n\}', text, re.S)
    if not m_dark or not m_light:
        sys.exit("❌ 找不到 :root 或 html[data-theme=light] 调色板")
    body = text[m_light.end():]
    return m_dark.group(1), m_light.group(1), body


def tokens(block):
    return set(re.findall(r"(--[a-z0-9-]+)\s*:", block))


def main():
    fails = []
    text = open(CSS, encoding="utf-8").read()
    dark, light, body = split_css(text)

    # 1. 正文 / 脚本里不许有字面量
    for label, src in [("ui/style.css 正文", body)]:
        for i, line in enumerate(src.splitlines(), 1):
            if COLOR_RE.search(line):
                fails.append(f"{label} 第 {i} 行直接写了颜色：{line.strip()[:80]}")
    for path in [os.path.join(ROOT, "ui", "index.html")] + sorted(glob.glob(os.path.join(ROOT, "ui", "js", "*.js"))):
        rel = os.path.relpath(path, ROOT)
        for i, line in enumerate(open(path, encoding="utf-8"), 1):
            if COLOR_RE.search(line):
                fails.append(f"{rel} 第 {i} 行直接写了颜色：{line.strip()[:80]}")

    # 2. 用到的 token 必须两边都有
    used = set(re.findall(r"var\((--[a-z0-9-]+)", body)) - RUNTIME_VARS
    d, l = tokens(dark), tokens(light)
    for name in sorted(used - d - l):
        fails.append(f"用了 {name} 但没定义")
    for name in sorted(used - d):
        fails.append(f"{name} 只有浅色有，深色缺")
    for name in sorted(used - l):
        fails.append(f"{name} 只有深色有，浅色缺")

    # 3. 两块调色板一一对应
    for name in sorted(d - l):
        fails.append(f"{name} 只在深色调色板里")
    for name in sorted(l - d):
        fails.append(f"{name} 只在浅色调色板里")

    if fails:
        print("❌ 主题自检没过（%d 条）：" % len(fails))
        for f in fails:
            print("   -", f)
        return 1
    print("✅ 主题自检通过：%d 个 token，深浅两套齐全，正文无颜色字面量" % len(d))
    return 0


if __name__ == "__main__":
    sys.exit(main())
