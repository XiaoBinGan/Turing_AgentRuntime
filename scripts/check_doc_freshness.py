#!/usr/bin/env python3
"""文档里不许有"只能在作者机器上跑"的东西，也不许有过期版本号。

两个真实踩过的坑：

  * `QUICKSTART.md` 写着 `cd /Users/supre/Documents/tmp/agent-runtime` ——
    别人 clone 下来照抄，第一条命令就 `No such file or directory`。
  * `DEPLOY.md` 的示例输出写着 `version=0.1.0`，而 `serve.py` 早就是 0.8.0。
    照着示例对日志的人会以为部署装错了版本。

这类问题 `check_readme_facts.py` 查不到（它只核对 README 里的模块/用例数），
`check_env_docs.py` 也查不到（它只看变量名）。所以单独一道。

规则：
  1. `docs/`、README、CONTRIBUTING 里不许出现 `/Users/<别人>`、`/home/<别人>`
     这类**绝对家目录**（省略号/占位符不算）；
  2. 文档里出现的 `x.y.z` 版本号，要么等于 `serve.py` 的 VERSION，要么在
     `ALLOWED` 里（明确讨论旧版本、第三方库版本等）。
"""
from __future__ import annotations

import argparse
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent

#: 允许出现的非本项目版本号，附理由（否则这个白名单会变成"懒得改"的垃圾桶）
ALLOWED: dict[str, str] = {
    "0.18.1": "vLLM 的版本（CAPACITY §5.2b 引用源码）",
    "0.32.0": "vLLM 镜像 tag（部署纪实）",
    "0.0.1": "PyPI 上同名的无关 AutoGen 占位包，README/QUICKSTART 明确警告不要装",
    "0.0.0": "占位/示例",
    "0.2.0": "旧版本，出现在 DEVLOG 的复盘里",
    "0.9.0": "上一版本：0.9.0 行为变化、历史 soak/沙箱记录与旧 tag 引用",
}

_HOME_RE = re.compile(r"/(?:Users|home)/([A-Za-z0-9_.-]+)")
# 只抓**本项目形态**的版本号（0.x.y）。否则 127.0.0 / 3.14.3 / 4.2.0
# 这些 IP、Python、wrk 的版本全会被误报，门禁就成了噪音源。
# `\b` 不够：`10.0.0.5` 里的 `0.0.5` 也是单词边界。必须排除"前面还有
# 数字或点"的情况，否则每个内网 IP 都会被当成过期版本号。
_VER_RE = re.compile(r"(?<![\d.])(0\.\d+\.\d+)(?![\d.])")

DOCS = ("README.md", "CONTRIBUTING.md")


def _files() -> list[pathlib.Path]:
    out = [ROOT / n for n in DOCS if (ROOT / n).exists()]
    out += sorted((ROOT / "docs").rglob("*.md"))
    return out


def _version() -> str:
    text = (ROOT / "serve.py").read_text(encoding="utf-8")
    m = re.search(r'^VERSION = "([0-9.]+)"', text, re.M)
    return m.group(1) if m else ""


def check(*, verbose: bool = False) -> int:
    version = _version()
    errors: list[str] = []
    for path in _files():
        rel = path.relative_to(ROOT)
        text = path.read_text(encoding="utf-8")
        for i, line in enumerate(text.splitlines(), 1):
            for user in _HOME_RE.findall(line):
                # 占位符（<you>、xxx）不算；只抓看起来像真人的
                if user.lower() in ("you", "user", "me", "name", "xxx", "yourname"):
                    continue
                errors.append(f"{rel}:{i} 出现绝对家目录 /Users|home/{user}/ —— "
                              f"别人照抄会找不到路径")
            for ver in _VER_RE.findall(line):
                if ver == version or ver in ALLOWED:
                    continue
                errors.append(f"{rel}:{i} 版本号 {ver} 既不是当前 VERSION={version} "
                              f"也不在 ALLOWED 里")
    if errors:
        print("❌ 文档有过期/不可移植的内容：", file=sys.stderr)
        for e in errors:
            print(f"   - {e}", file=sys.stderr)
        return 1
    if verbose:
        print(f"  {len(_files())} 份文档：无绝对家目录，版本号均为 {version} 或已登记")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="文档可移植性与版本号新鲜度")
    ap.add_argument("-v", "--verbose", action="store_true")
    return check(verbose=ap.parse_args().verbose)


if __name__ == "__main__":
    raise SystemExit(main())
