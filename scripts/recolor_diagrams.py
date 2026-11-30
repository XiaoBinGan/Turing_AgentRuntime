#!/usr/bin/env python3
"""把深色底的架构图改成白底 —— **只翻转明度，保留色相与饱和度**。

为什么不用简单反相（255-x）：那会把绿色翻成紫、蓝色翻成橙，图的语义色全丢。
为什么不用"换背景"：图里没有图层，文字与底色是同一张位图，只换底色文字就没了。

做法：逐像素转到 HLS，令 `L' = 1 - L`，H/S 原样写回。
  * 深底（L≈0.07）→ 近白（0.93）
  * 浅字（L≈0.92）→ 近黑（0.08）
  * 彩色框（L≈0.3）→ 浅色调（0.7），色相不变
纯灰阶（S=0）就是干净的反相，等价于常见的"白底深字"。

用法：
    .venv/bin/python scripts/recolor_diagrams.py            # 就地覆盖
    .venv/bin/python scripts/recolor_diagrams.py --check     # 只报告当前底色
"""
from __future__ import annotations

import argparse
import pathlib
import sys

try:
    from PIL import Image
except ImportError:
    sys.exit("需要 Pillow：pip install pillow")

ROOT = pathlib.Path(__file__).resolve().parent.parent
IMAGES = ROOT / "docs" / "design" / "images"

#: 深色底的判定阈值（L 低于它算背景）
DARK_BG_L = 0.12


def _bg_l(im: Image.Image) -> float:
    """取四角平均明度，判断当前是深底还是白底。"""
    px = im.convert("RGB")
    w, h = px.size
    corners = [(1, 1), (w - 2, 1), (1, h - 2), (w - 2, h - 2)]
    total = 0.0
    for x, y in corners:
        r, g, b = px.getpixel((x, y))
        total += (max(r, g, b) + min(r, g, b)) / 2 / 255.0
    return total / len(corners)


def recolor(path: pathlib.Path) -> bool:
    """返回是否改动（已经是白底就跳过，避免重复反相）。"""
    im = Image.open(path)
    if _bg_l(im) > 0.5:
        return False
    # 在 **LAB** 空间翻转 L 通道：a*/b*（色相与彩度）原样保留，
    # 只有感知明度反过来 —— 深底变白、浅字变黑，彩色元素仍是同一色系。
    # 比手写 HLS 稳：PIL 的 LAB 是有标定的 8 位空间，不用自己处理
    # 分段函数与 gamma（那种实现最容易在中间调上翻车）。
    lab = im.convert("LAB")
    light, a_chan, b_chan = lab.split()
    light = light.point(lambda v: 255 - v)
    from PIL import Image as _Image
    _Image.merge("LAB", (light, a_chan, b_chan)).convert("RGB").save(
        path, optimize=True)
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description="深色底架构图 → 白底（保色相）")
    ap.add_argument("--check", action="store_true", help="只报告底色，不改文件")
    a = ap.parse_args()

    targets = sorted(IMAGES.glob("*.png"))
    if not targets:
        print(f"没找到图：{IMAGES}", file=sys.stderr)
        return 1
    for path in targets:
        im = Image.open(path)
        l = _bg_l(im)
        kind = "深底" if l <= 0.5 else "白底"
        if a.check:
            print(f"  {path.name:26} {im.size[0]}x{im.size[1]:<5} 底色 L={l:.2f} ({kind})")
            continue
        changed = recolor(path)
        print(f"  {path.name:26} {kind} → {'已改白底' if changed else '跳过（已是白底）'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
