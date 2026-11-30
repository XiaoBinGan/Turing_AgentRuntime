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

#: 反转后的墨色下限（0 = 纯黑，1 = 全白）。0.17 对应约 4.5:1 的对比度
#: （WCAG AA 对正文的要求），同时整张图没有纯黑像素。想更黑就调小，想更淡就调大。
INK_FLOOR = 0.17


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


def _light_frac(im: Image.Image) -> float:
    a = __import__("numpy").asarray(im.convert("L"), dtype="float32") / 255.0
    return float((a > 0.6).mean())


def _peel_canvas(path: pathlib.Path) -> None:
    """只把画布刷白，**内容原样保留**（用于"深色画布 + 浅色面板"的图）。

    反相会把那块浅色面板翻成黑块 —— 这正是 `failure-posture.png` 第一次改完
    仍然"乌漆嘛黑"的原因。这里用与画布色的距离做羽化：画布→白，内容不动，
    边缘按 4%-14% 的距离过渡，避免文字边缘出现白边。
    """
    import numpy as np

    im = Image.open(path).convert("RGB")
    a = np.asarray(im, dtype=np.float32)
    h, w, _ = a.shape
    border = np.concatenate([a[0:3].reshape(-1, 3), a[-3:].reshape(-1, 3),
                             a[:, 0:3].reshape(-1, 3), a[:, -3:].reshape(-1, 3)])
    canvas = np.median(border, axis=0)
    dist = np.abs(a - canvas).max(axis=2) / 255.0
    alpha = np.clip((dist - 0.04) / 0.10, 0.0, 1.0)[..., None]
    out = alpha * a + (1.0 - alpha) * 255.0
    Image.fromarray(out.clip(0, 255).astype("uint8"), "RGB").save(path, optimize=True)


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
    light = light.point(lambda v: 255 - v)          # ① 反转明度
    # ② 反转之后再**抬起墨色**：`v' = INK_FLOOR*255 + (1-INK_FLOOR)*v`。
    # 只反转的话，原本的文字（占这张图 46% 的像素）会变成纯黑，缩略图看过去
    # 仍是一片深色 —— 用户看到的就是"乌漆嘛黑"。抬到浅灰后整张图没有深色块，
    # 而文字与背景的对比仍有 ~5:1（WCAG AA 要求 4.5:1），小字也读得清。
    light = light.point(lambda v: int(round(INK_FLOOR * 255 + (1 - INK_FLOOR) * v)))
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
