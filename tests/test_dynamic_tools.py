"""按回合下发工具集（benchmark 接入）：

  * 默认**关**：没开 `AGENT_RUNTIME_DYNAMIC_TOOLS` 时带 `tools` 必须报错，
    而不是"看起来接受了但一个工具都没装上"；
  * 按回合隔离：A 回合的工具不出现在 B 回合，也不进进程注册表；
  * `factory` 拿到的 `tool_state` 只活在这一轮（benchmark 的订单/用户/商品）；
  * 流式 `completed` 带账本（usage/budget/tool_calls），与同步同源。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core.loop as loop_mod  # noqa: E402
import serve  # noqa: E402
from contracts import LLMResponse, NormalizedToolCall, Usage  # noqa: E402

P = {"user_id": "u", "tenant": "acme", "scopes": ["runtime:run", "tool.read"]}

#: 动态工具的两种写法都在这里：`factory` 返回的是**标准 ToolFn**
#: `(args: dict, ctx) -> payload`（与进程级工具同一契约）；
#: benchmark 的 `**kwargs` 函数由 factory 自己适配成这个形状。
TOOL_MODULE = '''
def make(state):
    base = (state or {}).get("base", 0)
    def add(args, ctx):
        return {"sum": base + args["a"] + args["b"]}
    return add

def echo(args, ctx):
    return {"echo": args.get("text", "")}
'''


class _Scripted:
    """第 1 步发给定调用，之后终局。"""

    def __init__(self, calls):
        self.i = 0
        self.calls = calls

    def complete(self, prompt, tools, e):        # noqa: ANN001
        self.i += 1
        if self.i == 1:
            return LLMResponse(text="", usage=Usage(10, 5, 0, "m"),
                               tool_calls=tuple(
                                   NormalizedToolCall(id=f"c{k}", name=n, args=a)
                                   for k, (n, a) in enumerate(self.calls)),
                               finish_reason="tool_calls")
        return LLMResponse(text="好了", usage=Usage(10, 5, 0, "m"),
                           finish_reason="stop")

    last_cost_usd = 0.0


class _Base(unittest.TestCase):
    env_patch = {"AGENT_RUNTIME_AUTH": "off"}

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        with open(os.path.join(self.tmp, "benchmod.py"), "w", encoding="utf-8") as fh:
            fh.write(TOOL_MODULE)
        sys.path.insert(0, self.tmp)
        self.addCleanup(sys.path.remove, self.tmp)
        sys.modules.pop("benchmod", None)
        self._env = mock.patch.dict(os.environ, self.env_patch, clear=False)
        self._env.start()
        self._saved = loop_mod.Loop

    def tearDown(self) -> None:
        self._env.stop()
        loop_mod.Loop = self._saved

    def _client(self, calls) -> TestClient:
        llm = _Scripted(calls)
        saved = self._saved

        class L2(saved):
            def __init__(self, b, _l, d, **kw): super().__init__(b, llm, d, **kw)
        loop_mod.Loop = L2
        return TestClient(serve.create_app())

    ADD = [{"name": "add", "description": "加", "factory": "benchmod:make",
            "side_effect": "read_only", "risk_tier": 0, "timeout_ms": 2000,
            "input_schema": {"type": "object",
                             "properties": {"a": {"type": "integer"},
                                            "b": {"type": "integer"}},
                             "required": ["a", "b"]}}]


class DynamicToolsOff(_Base):
    env_patch = {"AGENT_RUNTIME_AUTH": "off"}

    def test_rejected_when_switch_off(self) -> None:
        """默认关：带了 tools 必须**明确失败**，不能静默忽略。"""
        c = self._client([("add", {"a": 1, "b": 2})])
        r = c.post("/v1/turns", json={"goal": "算", "principal": P, "tools": self.ADD})
        # 422 而不是 500：这是"请求不合法（该开开关）"，不是"服务端炸了"
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(r.json()["error"], "validation_error")
        self.assertIn("DYNAMIC_TOOLS", r.json()["detail"])


class DynamicToolsOn(_Base):
    env_patch = {"AGENT_RUNTIME_AUTH": "off", "AGENT_RUNTIME_DYNAMIC_TOOLS": "1"}

    def test_stateful_factory_runs(self) -> None:
        c = self._client([("add", {"a": 1, "b": 2})])
        r = c.post("/v1/turns", json={"goal": "算", "principal": P,
                                      "tools": self.ADD,
                                      "tool_state": {"base": 10}})
        self.assertEqual(r.status_code, 200, r.text)
        rows = r.json()["vertex"]["tool_calls"]
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["ok"], rows[0])
        self.assertEqual(rows[0]["tool"], "add")

    def test_toolset_does_not_leak_into_process_registry(self) -> None:
        c = self._client([("add", {"a": 1, "b": 2})])
        c.post("/v1/turns", json={"goal": "算", "principal": P, "tools": self.ADD})
        names = getattr(c.app.state.tools, "names", lambda: [])()
        self.assertEqual(list(names), [], "按回合的工具泄漏进了进程注册表")

    def test_second_turn_without_tools_sees_nothing(self) -> None:
        """A 回合带 `add`，B 回合不带 —— B 不该能用 A 的工具。"""
        c = self._client([("add", {"a": 1, "b": 2})])
        c.post("/v1/turns", json={"goal": "算", "principal": P, "tools": self.ADD,
                                  "tool_state": {"base": 0}})
        rows = c.post("/v1/turns", json={"goal": "算", "principal": P}).json()
        self.assertEqual(rows["vertex"]["tool_calls"], [])

    def test_parallel_batch_counts_each_call_once(self) -> None:
        c = self._client([("add", {"a": k, "b": k}) for k in range(3)])
        r = c.post("/v1/turns", json={"goal": "三个", "principal": P,
                                      "tools": self.ADD, "tool_state": {}})
        body = r.json()
        self.assertEqual(len(body["vertex"]["tool_calls"]), 3)
        self.assertEqual(body["vertex"]["budget"]["tool_calls"]["used"], 3,
                         "并行批次里每次调用必须各记一次")


class StreamLedger(_Base):
    env_patch = {"AGENT_RUNTIME_AUTH": "off", "AGENT_RUNTIME_DYNAMIC_TOOLS": "1"}

    def test_completed_carries_usage_and_budget(self) -> None:
        c = self._client([("add", {"a": 1, "b": 2})])
        events = []
        with c.stream("POST", "/v1/turns/stream",
                      json={"goal": "算", "principal": P, "tools": self.ADD,
                            "tool_state": {}}) as r:
            name = None
            for line in r.iter_lines():
                if not line:
                    continue
                if line.startswith("event: "):
                    name = line[7:].strip()
                elif line.startswith("data: ") and name:
                    events.append({"type": name, "data": json.loads(line[6:])})
        done = [e for e in events if e["type"] == "completed"][-1]["data"]
        for key in ("usage", "budget", "tool_calls"):
            self.assertIn(key, done, f"流式 completed 缺账本字段 {key}")
        self.assertEqual(done["budget"]["tool_calls"]["used"], 1)
        self.assertEqual(len(done["tool_calls"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class LedgerParity(_Base):
    """R2：sync 与 stream 的账本必须**同源**（不是两套拼装）。"""

    env_patch = {"AGENT_RUNTIME_AUTH": "off", "AGENT_RUNTIME_DYNAMIC_TOOLS": "1"}

    def _sync(self) -> dict:
        c = self._client([("add", {"a": 1, "b": 2})])
        return c.post("/v1/turns", json={"goal": "算", "principal": P,
                                         "tools": self.ADD, "tool_state": {}}).json()

    def _stream(self) -> dict:
        c = self._client([("add", {"a": 1, "b": 2})])
        events = []
        with c.stream("POST", "/v1/turns/stream",
                      json={"goal": "算", "principal": P, "tools": self.ADD,
                            "tool_state": {}}) as r:
            name = None
            for line in r.iter_lines():
                if not line:
                    continue
                if line.startswith("event: "):
                    name = line[7:].strip()
                elif line.startswith("data: ") and name:
                    events.append({"type": name, "data": json.loads(line[6:])})
        return [e for e in events if e["type"] == "completed"][-1]["data"]

    def test_usage_matches(self) -> None:
        sync, stream = self._sync(), self._stream()
        su, tu = sync["vertex"]["usage"], stream["usage"]
        for key in ("input_tokens", "output_tokens", "total_tokens", "model"):
            self.assertEqual(su.get(key), tu.get(key), f"{key} 不一致：{su} vs {tu}")

    def test_budget_and_tool_calls_match(self) -> None:
        sync, stream = self._sync(), self._stream()
        self.assertEqual(sync["vertex"]["budget"]["tool_calls"]["used"],
                         stream["budget"]["tool_calls"]["used"])
        self.assertEqual(len(sync["vertex"]["tool_calls"]), len(stream["tool_calls"]))
        self.assertEqual([r["tool"] for r in sync["vertex"]["tool_calls"]],
                         [r["tool"] for r in stream["tool_calls"]])

    def test_ledger_survives_cancel(self) -> None:
        """取消的回合，`completed` 里仍要有账本 —— 否则"能取消"和"能计费"二选一。"""
        import threading

        c = self._client([("add", {"a": 1, "b": 2})])
        events: list[dict] = []

        def consume() -> None:
            with c.stream("POST", "/v1/turns/stream",
                          json={"goal": "算", "principal": P, "tools": self.ADD,
                                "tool_state": {}}) as r:
                name = None
                for line in r.iter_lines():
                    if not line:
                        continue
                    if line.startswith("event: "):
                        name = line[7:].strip()
                    elif line.startswith("data: ") and name:
                        events.append({"type": name, "data": json.loads(line[6:])})

        t = threading.Thread(target=consume)
        t.start()
        deadline = time.time() + 5
        while not getattr(c.app.state, "inflight", {}) and time.time() < deadline:
            time.sleep(0.01)
        ctx = next(iter(getattr(c.app.state, "inflight", {})), None)
        if ctx:
            c.post(f"/v1/turns/{ctx}/cancel", json={"principal": P})
        t.join(15)
        done = [e for e in events if e["type"] == "completed"]
        self.assertTrue(done, "没有 completed 事件")
        data = done[-1]["data"]
        self.assertIn("usage", data, "取消后的账本丢了 usage")
        self.assertIn("budget", data)
