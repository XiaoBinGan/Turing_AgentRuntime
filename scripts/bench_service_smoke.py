#!/usr/bin/env python3
"""执行面 HTTP 冒烟：把 `docs/design/EXEC-API.md` 里承诺的状态逐个打一遍。

只验**接口与隔离**，不产生任何分数：这里没有模型，回合由 `serve.py` 的
scripted LLM 跑完。要拿真分数，把 `AGENT_RUNTIME_LLM` 指向真实端点后用同一套
请求即可（契约不变）。

用法：
    .venv/bin/python scripts/bench_service_smoke.py --port 18430
退出码：0 = 全部符合契约；1 = 有不符合项（逐条打印）。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
P = {"user_id": "bench", "tenant": "bench", "scopes": ["runtime:run", "tool.read"]}
API_KEY = "sk-smoke-key-0001"
AUTH_HEADER = {"X-API-Key": API_KEY}
TOOL = {"name": "echo_tool", "description": "回显",
        "input_schema": {"type": "object",
                         "properties": {"text": {"type": "string"}},
                         "required": ["text"]},
        "handler": "benchtools:echo", "side_effect": "read_only", "risk_tier": 0}


def _post(port: int, path: str, body: dict, headers: dict | None = None):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(), method="POST",
        headers={"content-type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw or b"{}")
        except ValueError:
            return exc.code, {"raw": raw[:120].decode("utf-8", "replace")}


def _start(port: int, dynamic: bool) -> subprocess.Popen:
    # DYNAMIC_TOOLS=1 必须有鉴权（运行时强制）—— 开了它等于让请求方决定本进程
    # 执行什么代码。所以动态工具那一段用 API key 启动，请求带 X-API-Key。
    env = dict(os.environ, AGENT_RUNTIME_AUTH="off",
               AGENT_RUNTIME_PORT=str(port),
               AGENT_RUNTIME_DYNAMIC_TOOLS="1" if dynamic else "0")
    if dynamic:
        env.update({"AGENT_RUNTIME_AUTH": "on",
                    # 带上 `#bench` 固定 user_id：请求体里的 principal 是 bench，
                    # 不固定的话会比出"身份冲突"→ 403。
                    "AGENT_RUNTIME_API_KEYS": f"{API_KEY}:bench:runtime:run tool.read#bench",
                    "AGENT_RUNTIME_ALLOW_ANONYMOUS": "0"})
    # 工具模块在 scripts/ 下，必须让子进程能 import 到
    mod_dir = os.path.join(ROOT, "scripts")
    env["PYTHONPATH"] = os.pathsep.join(
        [mod_dir, ROOT, env.get("PYTHONPATH", "")])
    proc = subprocess.Popen([sys.executable, "serve.py"], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1) as r:
                if json.loads(r.read()).get("status") == "alive":
                    return proc
        except Exception:                                    # noqa: BLE001
            time.sleep(0.2)
    proc.kill()
    raise SystemExit(f"服务没起来（端口 {port}）")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18430)
    a = ap.parse_args()

    # 工具实现模块（冒烟用）
    mod_dir = os.path.join(ROOT, "scripts")
    with open(os.path.join(mod_dir, "benchtools.py"), "w", encoding="utf-8") as fh:
        fh.write("def echo(args, ctx):\n    return {'echo': args.get('text', '')}\n")

    results: list[tuple[str, bool, str]] = []

    # ① 开关关：带 tools → 必须明确失败
    proc = _start(a.port, dynamic=False)
    try:
        status, body = _post(a.port, "/v1/turns",
                             {"goal": "x", "principal": P, "tools": [TOOL]})
        results.append(("DYNAMIC_TOOLS=0 时带 tools 被拒", status >= 400, f"HTTP {status}"))
    finally:
        proc.terminate(); proc.wait(timeout=20)

    # ② 开关开：接口形状
    proc = _start(a.port, dynamic=True)
    try:
        status, body = _post(a.port, "/v1/turns",
                             {"goal": "回显 hello", "principal": P,
                              "tools": [TOOL], "tool_state": {}}, headers=AUTH_HEADER)
        ok = (status == 200 and "tool_calls" in (body.get("vertex") or {})
              and "usage" in (body.get("vertex") or {}))
        results.append(("带 tools 的回合返回 tool_calls 与 usage", ok,
                        f"HTTP {status}"))
        ctx = (body.get("vertex") or {}).get("ctx_id", "")

        # ③ 取消一个已结束的回合 → 409
        status2, body2 = _post(a.port, f"/v1/turns/{ctx}/cancel", {"principal": P},
                               headers=AUTH_HEADER)
        results.append(("已结束回合 cancel → 409 且 cancelled=false",
                        status2 == 409 and body2.get("cancelled") is False,
                        f"HTTP {status2} {body2.get('error')}"))

        # ④ 不存在的 ctx → 404
        status3, _ = _post(a.port, "/v1/turns/ctx_nope000000/cancel", {"principal": P},
                           headers=AUTH_HEADER)
        results.append(("未知 ctx cancel → 404", status3 == 404, f"HTTP {status3}"))

        # ⑤ 无凭据 → 401（鉴权已启用时）
        status4, _ = _post(a.port, f"/v1/turns/{ctx}/cancel", {})
        results.append(("无凭据 cancel → 401", status4 == 401, f"HTTP {status4}"))

        # ⑥ 坏 JSON → 400
        req = urllib.request.Request(f"http://127.0.0.1:{a.port}/v1/turns",
                                     data=b"{oops", method="POST",
                                     headers={"content-type": "application/json",
                                              **AUTH_HEADER})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                st = r.status
        except urllib.error.HTTPError as exc:
            st = exc.code
        results.append(("坏 JSON → 400", st == 400, f"HTTP {st}"))

        # ⑦ 非法 tools 字段 → 422（白名单）
        bad = dict(TOOL, secrets=["x"])
        status5, _ = _post(a.port, "/v1/turns",
                           {"goal": "x", "principal": P, "tools": [bad]},
                           headers=AUTH_HEADER)
        results.append(("tools 里的未知字段被拒（白名单）", status5 >= 400, f"HTTP {status5}"))
    finally:
        proc.terminate(); proc.wait(timeout=20)
        try:
            os.remove(os.path.join(mod_dir, "benchtools.py"))
        except OSError:
            pass

    bad = 0
    for name, ok, detail in results:
        print(f"  {'PASS' if ok else 'FAIL'}  {name}  ({detail})")
        bad += 0 if ok else 1
    print(f"\n{len(results)} 项 · PASS {len(results) - bad} / FAIL {bad}")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
