#!/usr/bin/env python3
"""每个运行时读的环境变量，部署手册里都得有。

**为什么需要它**：`serve.py` 读了 80 个 `AGENT_RUNTIME_*`，而 DEPLOY 只写了 66 个 ——
漏掉的里面包括 `AGENT_RUNTIME_SANDBOX_ALLOW` / `SANDBOX_TIER`（沙箱白名单与风险档）、
`AGENT_RUNTIME_PARALLEL_TOOLS`（并行工具）、`WORKFLOW_*`（工作流容量）。
运维看不到这些名字，就只能读源码或者猜。

反向也有意义：文档里写了、代码里不读 = 死配置，删掉或标注"(未实现)"。

用法：
    .venv/bin/python scripts/check_env_docs.py            # 门禁模式
    .venv/bin/python scripts/check_env_docs.py -v         # 打印完整对照
"""
from __future__ import annotations

import argparse
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SERVE = ROOT / "serve.py"
DEPLOY = ROOT / "docs" / "design" / "DEPLOY.md"

#: 只在 serve.py 内部用、不属于"部署配置"的（如测试注入用的开关）。
#: 加白名单必须写理由 —— 否则这个清单会变成"懒得写文档"的垃圾桶。
EXEMPT: dict[str, str] = {
    "AGENT_RUNTIME_STREAMING": "已有段落说明；不是运维要调的开关（排查用）",
    # 不是环境变量：`adapters/mcp_transport.py` 的线程名前缀常量，被
    # `tests/test_mcp_client.py` 引用。正则把它当成变量名了。
    "MCP_BRIDGE_THREAD_PREFIX": "常量（线程名前缀），不是环境变量",
}

_PATTERN = re.compile(
    r"[\"']((?:AGENT_RUNTIME_|VECTOR_|OPENAI_|MCP_)[A-Z0-9_]+)[\"']")

#: `adapters/openai_compat.py` 按前缀拼名字（`read("MODEL")` → `OPENAI_MODEL`），
#: 字面量只出现在 `BASE_URL` / `API_KEY`。这些后缀视为"代码在读"。
_PREFIX_SUFFIXES = ("API_KEY", "BASE_URL", "MODEL", "TIMEOUT_MS", "TEMPERATURE",
                    "FALLBACK_MODELS", "PRICE_IN_PER_M", "PRICE_OUT_PER_M")
_PREFIXES = ("OPENAI", "BABEL", "DEEPSEEK", "AZURE", "VLCHAT")


def _used() -> set[str]:
    """代码里读的变量。**不只 serve.py** —— `adapters/openai_compat.py` 会按
    前缀拼出 `OPENAI_MODEL` / `OPENAI_PRICE_IN_PER_M` 这类名字，只看 serve.py
    会把它们误判成"文档里的死配置"。"""
    out: set[str] = set()
    for path in [SERVE, *sorted((ROOT / "adapters").glob("*.py")),
                 *sorted((ROOT / "core").glob("*.py")),
                 *sorted((ROOT / "plane").glob("*.py")), ROOT / "auth.py"]:
        if path.exists():
            out |= set(_PATTERN.findall(path.read_text(encoding="utf-8")))
    return out


def _documented() -> set[str]:
    """部署手册里的变量名出现在**反引号或表格里**，不是 Python 字符串 ——
    所以这里按词边界抓，不能用 serve.py 那套引号模式（否则全都算"没写"）。"""
    text = DEPLOY.read_text(encoding="utf-8")
    return set(re.findall(r"\b((?:AGENT_RUNTIME_|VECTOR_|OPENAI_|MCP_)[A-Z0-9_]+)\b", text))


def check(*, verbose: bool = False) -> int:
    used = _used() - set(EXEMPT)
    # 前缀拼出来的名字（适配器里 read("MODEL") → OPENAI_MODEL）：**只用于豁免
    # "死配置"判定**，不作为"必须写进文档"的要求 —— 换个前缀（BABEL_/VLCHAT_）
    # 就有新名字，全列出来会让手册变成一张无意义的组合表。
    composed = {f"{p}_{suffix}" for p in _PREFIXES for suffix in _PREFIX_SUFFIXES}
    doc = _documented()
    missing = sorted(used - doc)
    # 豁免掉的变量（EXEMPT）仍然算"代码在读"，不能被判成死配置
    ghost = sorted(doc - _used() - composed)

    if verbose:
        print(f"  serve.py 读取 {len(used)} 个（另有 {len(EXEMPT)} 个豁免）")
        print(f"  DEPLOY 提到 {len(doc)} 个")
        print(f"  已覆盖 {len(used & doc)} 个")

    failed = 0
    if missing:
        failed += 1
        print("❌ 代码在读、部署手册没写（运维只能读源码）：", file=sys.stderr)
        for name in missing:
            print(f"   - {name}", file=sys.stderr)
    if ghost:
        failed += 1
        print("❌ 部署手册写了、代码不读（死配置）：", file=sys.stderr)
        for name in ghost:
            print(f"   - {name}", file=sys.stderr)
    if failed:
        print("\n修法：把缺的补进 `docs/design/DEPLOY.md` 的环境变量表；"
              "死配置要么标注「未实现」，要么删掉。", file=sys.stderr)
        return 1
    if verbose:
        print(f"  {len(used)} 个环境变量全部有文档，且没有死配置")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="环境变量文档覆盖检查")
    ap.add_argument("-v", "--verbose", action="store_true")
    return check(verbose=ap.parse_args().verbose)


if __name__ == "__main__":
    raise SystemExit(main())
