# -*- coding: utf-8 -*-
"""两个独立页面的构建脚本（2026-11-09）

背景：用户要求「我要解套」和「我要做T赚钱」彻底拆成两个页面，不再同页切换。
做法：static/index.html 是唯一母版（解套页），本脚本把它转成 static/t.html（做T页）——
      只替换「页面身份常量 + title + body 初始 class」，其余 CSS/JS/接口逻辑完全共用。
好处：以后改逻辑只改 index.html，跑一次本脚本即可；不会出现两份代码各改一套、越改越不一致。

用法：
    python3 build_pages.py           # 重新生成 static/t.html
    python3 build_pages.py --check   # 只校验 t.html 是否与母版同步（不写文件）
"""
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(BASE, "static", "index.html")
DST = os.path.join(BASE, "static", "t.html")

# (原文, 替换为) —— 顺序敏感，先替换长的
RULES = [
    # 页面身份：一行常量决定这一页是解套还是做T
    ("const MODE='jietuo';                        // jietuo 解套 | profit 做T赚钱",
     "const MODE='profit';                        // jietuo 解套 | profit 做T赚钱"),
    # 浏览器标题 / 分享卡片
    ("<title>T杀解套系统 · 破五反五 · 多周期背离</title>",
     "<title>我要做T赚钱 · 量化盯盘</title>"),
    # body 初始 class：避免首屏闪现解套页文案
    ('<body class="m-jietuo"', '<body class="m-profit"'),
    # 文件头注释
    ("本文件是「我要解套」页：MODE 恒为 jietuo，页面上不存在模式开关。",
     "本文件是「我要做T赚钱」页（由 build_pages.py 从 index.html 生成，勿手改）。"),
]


def build():
    with open(SRC, encoding="utf-8") as f:
        html = f.read()
    missed = []
    for old, new in RULES:
        if old not in html:
            missed.append(old[:48])
            continue
        html = html.replace(old, new, 1)
    if missed:
        print("⚠️ 以下锚点未命中，母版可能被改过，请核对：")
        for m in missed:
            print("   -", m)
    return html


def main():
    out = build()
    if "--check" in sys.argv:
        if not os.path.exists(DST):
            print("t.html 不存在，需要生成")
            return 1
        with open(DST, encoding="utf-8") as f:
            cur = f.read()
        print("已同步" if cur == out else "t.html 与母版不一致，需要重新生成")
        return 0 if cur == out else 1
    with open(DST, "w", encoding="utf-8") as f:
        f.write(out)
    print(f"已生成 {DST}（{len(out)} 字节）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
