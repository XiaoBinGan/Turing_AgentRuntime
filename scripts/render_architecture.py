#!/usr/bin/env python3
"""画一张**素图**：白底、黑字、细线，没有填充色。

为什么重画而不是继续调色：原图是深色主题的截图，反相/降对比之后仍是"满屏色块"，
缩略图看不清层级。架构图要回答的是"谁调谁、哪一层是边界"，颜色越多越难读。
这里用 PIL 直接画确定性布局：改一个 `LAYOUT` 值就能重出，不再依赖外部画图工具。

约定：
  * 只有三种墨色 —— 黑（正文）、深灰（线）、浅灰（辅助说明）；
  * 线与文字不重叠，每个框内文字左对齐、留 14px 内边距；
  * 输出 1600x1200（README 里约 800 宽，等比例缩小后仍清晰）。

用法：
    .venv/bin/python scripts/render_architecture.py [--out PATH]
"""
from __future__ import annotations

import argparse
import pathlib

from PIL import Image, ImageDraw, ImageFont

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "docs" / "design" / "images" / "architecture.png"

BLACK, LINE, GREY, BG = (0, 0, 0), (60, 60, 60), (40, 40, 40), (255, 255, 255)
W, H = 1600, 1180

FONT_CANDIDATES = (
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
)


def _font(size: int) -> ImageFont.FreeTypeFont:
    for path in FONT_CANDIDATES:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    raise SystemExit("找不到中文字体（试过 STHeiti / Arial Unicode / Noto CJK）")


def _box(d: ImageDraw.ImageDraw, xy, title: str, lines=(), *, f=None, bold=True,
         dash=False) -> tuple[int, int, int, int]:
    x0, y0, x1, y1 = xy
    if dash:
        # 虚线边框：表示"可选装配的能力面"
        step = 14
        for x in range(x0, x1, step):
            d.line([(x, y0), (min(x + 8, x1), y0)], fill=LINE, width=2)
            d.line([(x, y1), (min(x + 8, x1), y1)], fill=LINE, width=2)
        for y in range(y0, y1, step):
            d.line([(x0, y), (x0, min(y + 8, y1))], fill=LINE, width=2)
            d.line([(x1, y), (x1, min(y + 8, y1))], fill=LINE, width=2)
    else:
        d.rectangle([x0, y0, x1, y1], outline=LINE, width=2)
    d.text((x0 + 16, y0 + 12), title, font=f or _font(28), fill=BLACK)
    yy = y0 + 12 + (f.size if f else 28) + 10
    for line in lines:
        d.text((x0 + 16, yy), line, font=_font(22), fill=GREY)
        yy += 32
    return xy


def _arrow(d: ImageDraw.ImageDraw, start, end) -> None:
    d.line([start, end], fill=LINE, width=2)
    (x, y), (px, py) = end, start
    if px == x:                    # 竖直
        s = 1 if y > py else -1
        d.polygon([(x, y), (x - 7, y - 12 * s), (x + 7, y - 12 * s)], fill=LINE)
    else:                          # 水平
        s = 1 if x > px else -1
        d.polygon([(x, y), (x - 12 * s, y - 7), (x - 12 * s, y + 7)], fill=LINE)


def render(out: pathlib.Path) -> None:
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)
    d.text((60, 40), "Turing Agent Runtime · 一条主线，四个资源面，两个保障面",
           font=_font(40), fill=BLACK)

    # ── 主线（竖向四层）──
    _box(d, (60, 140, 880, 250), "① 接入  serve.py",
         ["鉴权 · 限流 · 配额 · 请求体上限 · /v1/turns · SSE"])
    _box(d, (60, 300, 880, 430), "② 编排  Gateway",
         ["tenant 校验 · ctx_id 续跑判定 · 审计落盘",
          "判不出来就是拒绝（fail-closed）"])
    _box(d, (60, 480, 880, 640), "③ 状态  Context（补丁协议）",
         ["apply(Patch(op, path, by, value))，OWNER_TABLE 判权限",
          "patch log = 轨迹 = 重放源 = 预写日志"])
    _box(d, (60, 690, 880, 830), "④ 循环  Loop（有界）",
         ["预算 / 步数 / 截止 / 无进展：四类有界收口",
          "ExecCtx 携带 principal · budget · deadline · trace · approvals"])
    _box(d, (60, 880, 880, 990), "⑤ 执行  Dispatcher + LLM adapter",
         ["工具表 · scope · 审批 · 幂等缓存 · 脱敏 · 超时"])

    for y0, y1 in ((250, 300), (430, 480), (640, 690), (830, 880)):
        _arrow(d, (470, y0), (470, y1))

    # ── 四个资源面（右侧一列，虚线 = 可选装配）──
    planes = [
        (170, "Tool Plane", ["MCP 客户端 · 子进程沙箱"]),
        (350, "Memory Plane", ["Extractor 抽取 · 语义召回"]),
        (530, "Knowledge Plane", ["BM25 + 向量 · 切分 · 版本线"]),
        (710, "Workflow Plane", ["DAG · saga · 子 agent"]),
    ]
    for y, name, lines in planes:
        _box(d, (980, y, 1520, y + 150), name, lines, dash=True)
        _arrow(d, (880, y + 75), (980, y + 75))

    # ── 两个保障面（底部横贯）──
    _box(d, (60, 1030, 880, 1140), "治理面  Governance · fail-closed",
         ["RBAC · 输入/输出护栏 · 配额 · 不通过就拒绝"])
    _box(d, (940, 1030, 1520, 1140), "质量面  Quality · fail-open",
         ["评测 · 批判 · span 丢失降级为警告，不拦回合"])

    d.text((60, H - 30), "实线 = 必装主线　　虚线 = 按需装配的能力面",
           font=_font(20), fill=GREY)
    im.convert("L").save(out, optimize=True)   # 真灰度：白底黑字，没有色相可"配色不好"
    print(f"wrote {out} ({im.size[0]}x{im.size[1]})")


def main() -> int:
    ap = argparse.ArgumentParser(description="重画架构图（白底黑字，确定性布局）")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    render(pathlib.Path(ap.parse_args().out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
