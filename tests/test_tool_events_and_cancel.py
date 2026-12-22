"""跨仓契约：逐次工具事件 + 取消端点。

Turing 的执行面接不上这两件事（UI 只能显示"共 N 次"；点"停止"只断开自己那一侧）。
两个职责都在 Runtime：工具在它里面执行，副作用由它产生 —— 只有它能报过程、能停。

这里钉住的是**契约形状**与**不撒谎**：
  * 工具事件必须带 name / args 摘要 / ok / duration_ms / error_code，且摘要里不能有密钥；
  * 取消是协作式的：停在边界、已发生的副作用不回滚、结束的回合不许回 `cancelled:true`。
"""
from __future__ import annotations

import importlib
import json
import os
import shutil
import tempfile
import sys
import threading
import time
import unittest
from unittest import mock

from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core.loop as loop_mod  # noqa: E402
import serve  # noqa: E402
from contracts import LLMResponse, NormalizedToolCall, Usage  # noqa: E402

P = {"user_id": "u", "tenant": "acme", "roles": ["sre"],
     "scopes": ["runtime:run", "tool.read", "tool.write", "sandbox.run"]}
OTHER = {"user_id": "v", "tenant": "other", "roles": ["sre"],
         "scopes": ["runtime:run", "tool.read", "tool.write", "sandbox.run"]}

ENV = {"AGENT_RUNTIME_AUTH": "off"}


class _Scripted:
    """第 1 步发 `calls` 个指定调用，之后给终局文本。"""

    def __init__(self, calls: list[tuple[str, dict]]) -> None:
        self.i = 0
        self.calls = calls
        self.requests = 0

    def complete(self, prompt, tools, e):          # noqa: ANN001
        self.i += 1
        if not self.calls:
            return LLMResponse(text="好了", usage=Usage(10, 5, 0, "m"),
                               finish_reason="stop")
        if self.i == 1:
            self.requests += len(self.calls)
            return LLMResponse(
                text="", usage=Usage(10, 5, 0, "m"),
                tool_calls=tuple(NormalizedToolCall(id=f"c{k}", name=name, args=args)
                                 for k, (name, args) in enumerate(self.calls)),
                finish_reason="tool_calls")
        return LLMResponse(text="好了", usage=Usage(10, 5, 0, "m"), finish_reason="stop")

    last_cost_usd = 0.0


class _Base(unittest.TestCase):
    """临时工具模块 + tools.yaml + **标准装配**。

    两个刻意的选择：

    * 不用 sandbox：它的 `argv` 校验会把参数压成字符串，测"慢工具"不可靠；
    * 不注入 gateway：`create_app(gateway=...)` 路径**不包** StreamingGateway
      （那是调用方的对象），于是流式根本没有 step 事件 —— 用标准装配才测得到。
    """

    calls: list[tuple[str, dict]] = [("slow_echo", {"path": "/tmp/x"})]

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # 工具模块：每次调用睡 1 秒（取消测试需要"在飞"的窗口）
        with open(os.path.join(self.tmp, "qaslow.py"), "w", encoding="utf-8") as fh:
            fh.write(
                "import threading\n"
                "CALLS = []\n"
                "ENTERED = threading.Event()\n"
                "RELEASE = threading.Event()\n"
                "def slow_echo(path):\n"
                "    CALLS.append(path)\n"
                "    ENTERED.set()\n"
                "    RELEASE.wait(10)\n"     # 测试不放行就一直挂着
                "    return {'echo': str(path)}\n"
            )
        with open(os.path.join(self.tmp, "tools.yaml"), "w", encoding="utf-8") as fh:
            fh.write(
                "version: 1\n"
                "tools:\n"
                "  - name: slow_echo\n"
                "    description: 慢回显（1s）\n"
                '    import: "qaslow:slow_echo"\n'
                "    side_effect: read_only\n"
                "    risk_tier: 0\n"
            )
        env = dict(ENV, AGENT_RUNTIME_TOOLS=os.path.join(self.tmp, "tools.yaml"))
        env.pop("AGENT_RUNTIME_SANDBOX_TOOL", None)
        self._env = mock.patch.dict(os.environ, env, clear=False)
        self._env.start()
        sys.path.insert(0, self.tmp)
        self.addCleanup(sys.path.remove, self.tmp)

        self.llm = _Scripted(self.calls)
        self._saved = loop_mod.Loop
        llm = self.llm

        class L2(self._saved):
            def __init__(self, b, _l, d, **kw): super().__init__(b, llm, d, **kw)
        loop_mod.Loop = L2
        self.app = serve.create_app_from_env()
        self.client = TestClient(self.app)
        self.gw = getattr(self.app.state, "gateway", None)

    def tearDown(self) -> None:
        self._env.stop()
        loop_mod.Loop = self._saved


class ToolEventsSync(_Base):
    calls = [("slow_echo", {"path": "/tmp/x", "api_key": "sk-should-not-leak"})]

    def test_vertex_lists_each_call(self) -> None:
        body = self.client.post("/v1/turns",
                                json={"goal": "回显", "principal": P}).json()
        rows = body["vertex"]["tool_calls"]
        self.assertEqual(len(rows), 1, rows)
        row = rows[0]
        for key in ("tool", "call_id", "ok", "kind", "args_preview",
                    "duration_ms", "error_code", "step"):
            self.assertIn(key, row, f"逐次事件缺字段 {key}")
        self.assertEqual(row["tool"], "slow_echo")
        self.assertIsInstance(row["duration_ms"], (int, float))

    def test_args_preview_redacts_secrets(self) -> None:
        body = self.client.post("/v1/turns",
                                json={"goal": "回显", "principal": P}).json()
        preview = body["vertex"]["tool_calls"][0]["args_preview"]
        self.assertNotIn("sk-should-not-leak", preview, "参数摘要泄露了密钥")
        self.assertIn("***", preview)

    def test_backward_compatible_when_no_tools(self) -> None:
        """没有工具调用的回合：`tool_calls` 是空列表，老字段一个不少。"""
        self.llm.calls = []          # 这一条不要工具调用
        body = self.client.post("/v1/turns",
                                json={"goal": "纯文本", "principal": P}).json()
        self.assertEqual(body["vertex"]["tool_calls"], [])
        self.assertIn("budget", body["vertex"])
        self.assertIn("usage", body["vertex"])


class ToolEventsStream(_Base):
    calls = [("slow_echo", {"path": "/tmp/x"})]

    def _events(self) -> list[dict]:
        out: list[dict] = []
        with self.client.stream("POST", "/v1/turns/stream",
                                json={"goal": "回显", "principal": P}) as r:
            name = None
            for line in r.iter_lines():
                if not line:
                    continue
                if line.startswith("event: "):
                    name = line[7:].strip()
                elif line.startswith("data: ") and name:
                    out.append({"type": name, "data": json.loads(line[6:])})
        return out

    def test_stream_tool_event_has_details(self) -> None:
        tool_events = [e for e in self._events()
                       if e["type"] == "step" and e["data"].get("kind") == "tool"]
        self.assertTrue(tool_events, "流式里没有 tool 事件")
        data = tool_events[0]["data"]
        for key in ("tool", "ok", "args_preview", "duration_ms", "error_code"):
            self.assertIn(key, data, f"流式 tool 事件缺字段 {key}")
        # 字段存在还不够 —— **必须有内容**。只断言 key 存在的话，把字段改成
        # 空串/None 也照样绿（负向对照就是这样漏过去的）。
        self.assertTrue(data["args_preview"], "参数摘要是空的，UI 仍然看不到参数")
        self.assertIsInstance(data["duration_ms"], (int, float))

    def test_accepted_carries_ctx_id(self) -> None:
        """流式客户端要在**跑完之前**知道 ctx_id，否则无法调用取消端点。"""
        first = self._events()[0]
        self.assertEqual(first["type"], "accepted")
        self.assertTrue(str(first["data"].get("ctx_id") or "").startswith("ctx_"))


class CancelRunning(_Base):
    """取消在两个调度点上生效：下一次 LLM 调用前、同一批的**下一个**工具调用前。

    并行批次一旦提交就已经在飞 —— `abort()` 挡不住已经调度的线程。所以这里关掉
    并行，测的是**串行边界**这条确定性路径。

    这些用例用**握手**而不是 `sleep` 抢时间：工具进入后阻塞，直到测试放行；
    于是"取消一定发生在第一个工具返回之前"，不再依赖机器快慢。
    """

    calls = [("slow_echo", {"path": f"/tmp/x{k}"}) for k in range(3)]

    def setUp(self) -> None:
        os.environ["AGENT_RUNTIME_PARALLEL_TOOLS"] = "0"
        # **先清模块缓存，再装配**：装配时 toolconfig 才会 `import qaslow`，
        # 必须让它拿到"这一轮临时目录里的那份"。清晚了就会拿到上一个用例
        # 那个 `ENTERED` 已经置位的旧模块 —— 握手立刻通过，测试假绿。
        sys.modules.pop("qaslow", None)
        super().setUp()
        self.addCleanup(os.environ.pop, "AGENT_RUNTIME_PARALLEL_TOOLS", None)
        self.mod = sys.modules.get("qaslow")
        self.assertIsNotNone(self.mod, "工具模块没被装配加载（AGENT_RUNTIME_TOOLS 没生效）")

    def _start_turn(self) -> tuple[threading.Thread, dict]:
        box: dict = {}
        t = threading.Thread(target=lambda: box.update(
            r=self.client.post("/v1/turns", json={"goal": "跑三条", "principal": P})))
        t.start()
        self.assertTrue(self.mod.ENTERED.wait(10), "工具从未进入（装配或调度有问题）")
        return t, box

    def _ctx(self) -> str:
        deadline = time.time() + 5
        while not self.app.state.inflight and time.time() < deadline:
            time.sleep(0.01)
        ctx = next(iter(self.app.state.inflight), None)
        self.assertTrue(ctx, "在途登记为空 —— 取消端点无从下手")
        return ctx

    def test_cancel_stops_at_boundary(self) -> None:
        t, box = self._start_turn()
        ctx = self._ctx()
        r = self.client.post(f"/v1/turns/{ctx}/cancel", json={"principal": P})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["cancelled"])
        self.mod.RELEASE.set()          # 放行第一个工具（它在取消之前就已经在跑）
        t.join(20)

        body = box["r"].json()
        self.assertEqual(body["phase"], "ABORTED", body)
        self.assertEqual(body["term_reason"], "ABORTED")
        self.assertFalse(body["ok"], "取消的回合不能报成功")

    def test_remaining_calls_are_not_executed(self) -> None:
        """3 个调用，第 1 个已经在飞时取消 → 第 2、3 个不该被调度。

        这是"已发生的副作用不回滚、没发生的不会再发生"的下半句。
        """
        t, box = self._start_turn()
        self.client.post(f"/v1/turns/{self._ctx()}/cancel", json={"principal": P})
        self.mod.RELEASE.set()
        t.join(20)
        self.assertEqual(len(self.mod.CALLS), 1,
                         f"取消后仍执行了多个调用：{self.mod.CALLS}")


class StreamCancel(_Base):
    """**流式**回合的取消（复测报告 P1：流式 cancel 仍 404）。

    根因：`/v1/turns/stream` 处理器没有登记在途回合 —— 同步端点等回合结束才回
    ctx_id，客户端在运行中拿不到；流式能拿到 ctx_id，但 Runtime 说"没这个回合"。
    于是 UI 显示已中断，作业照跑、文件照写。
    """

    calls = [("slow_echo", {"path": f"/tmp/s{k}"}) for k in range(3)]

    def setUp(self) -> None:
        os.environ["AGENT_RUNTIME_PARALLEL_TOOLS"] = "0"
        sys.modules.pop("qaslow", None)
        super().setUp()
        self.addCleanup(os.environ.pop, "AGENT_RUNTIME_PARALLEL_TOOLS", None)
        self.mod = sys.modules.get("qaslow")
        self.assertIsNotNone(self.mod, "工具模块没被装配加载")

    def _consume(self, box: dict) -> None:
        with self.client.stream("POST", "/v1/turns/stream",
                                json={"goal": "跑三条", "principal": P}) as r:
            name = None
            for line in r.iter_lines():
                if not line:
                    continue
                if line.startswith("event: "):
                    name = line[7:].strip()
                elif line.startswith("data: ") and name:
                    box.setdefault("events", []).append(
                        {"type": name, "data": json.loads(line[6:])})

    def test_stream_turn_is_cancellable(self) -> None:
        box: dict = {}
        t = threading.Thread(target=self._consume, args=(box,))
        t.start()
        self.assertTrue(self.mod.ENTERED.wait(10), "工具从未进入")

        ctx = next(iter(self.app.state.inflight), None)
        self.assertTrue(ctx, "流式回合没有登记在途 —— /cancel 只会 404")

        r = self.client.post(f"/v1/turns/{ctx}/cancel", json={"principal": P})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["cancelled"])

        self.mod.RELEASE.set()
        t.join(20)

        # ① 后续调用没有被调度（3 个里只执行 1 个）
        self.assertEqual(len(self.mod.CALLS), 1,
                         f"取消后仍执行了多个调用：{self.mod.CALLS}")
        # ② 流里的 completed 必须如实报 ABORTED
        completed = [e for e in box.get("events", []) if e["type"] == "completed"]
        self.assertTrue(completed, "流没有收口事件")
        self.assertEqual(completed[-1]["data"].get("phase"), "ABORTED",
                         completed[-1])
        # ③ 注销：结束后不许留在登记表里
        self.assertEqual(list(self.app.state.inflight), [])

    def test_accepted_ctx_matches_registry(self) -> None:
        """`accepted` 里的 ctx_id 必须就是登记表里那个 —— 否则客户端拿到的是死地址。"""
        box: dict = {}
        t = threading.Thread(target=self._consume, args=(box,))
        t.start()
        self.assertTrue(self.mod.ENTERED.wait(10))
        ctx = next(iter(self.app.state.inflight), None)
        accepted = [e for e in box.get("events", []) if e["type"] == "accepted"]
        if not accepted:                     # 主线程可能还没解析到，稍等
            deadline = time.time() + 2
            while not accepted and time.time() < deadline:
                time.sleep(0.01)
                accepted = [e for e in box.get("events", []) if e["type"] == "accepted"]
        self.assertTrue(accepted, "没有 accepted 事件")
        self.assertEqual(accepted[0]["data"].get("ctx_id"), ctx)
        self.client.post(f"/v1/turns/{ctx}/cancel", json={"principal": P})
        self.mod.RELEASE.set()
        t.join(20)


class CancelStates(_Base):
    calls: list[tuple[str, dict]] = []

    def _finished_ctx(self) -> str:
        body = self.client.post("/v1/turns",
                                json={"goal": "纯文本", "principal": P}).json()
        return body["vertex"]["ctx_id"]

    def test_finished_turn_is_409_not_cancelled(self) -> None:
        ctx = self._finished_ctx()
        r = self.client.post(f"/v1/turns/{ctx}/cancel", json={"principal": P})
        self.assertEqual(r.status_code, 409, r.text)
        body = r.json()
        self.assertFalse(body["cancelled"], "已结束的回合不许回 cancelled:true")
        self.assertEqual(body["phase"], "DONE")

    def test_unknown_ctx_is_404(self) -> None:
        r = self.client.post("/v1/turns/ctx_doesnotexist/cancel", json={"principal": P})
        self.assertEqual(r.status_code, 404)

    def test_other_tenant_is_404(self) -> None:
        """跨租户与 resume 同规则：不泄露"存在但不是你的"。"""
        box: dict = {}
        self.llm.calls = [("slow_echo", {"path": "/tmp/x"})]
        t = threading.Thread(target=lambda: box.update(
            r=self.client.post("/v1/turns", json={"goal": "跑", "principal": P})))
        t.start()
        deadline = time.time() + 5
        while not self.app.state.inflight and time.time() < deadline:
            time.sleep(0.02)
        ctx = next(iter(self.app.state.inflight), None)
        r = self.client.post(f"/v1/turns/{ctx}/cancel", json={"principal": OTHER})
        self.assertEqual(r.status_code, 404, r.text)
        self.assertNotIn("acme", r.text)
        # 收尾：让原回合正常跑完，别把线程留在后台
        self.client.post(f"/v1/turns/{ctx}/cancel", json={"principal": P})
        t.join(20)

    def test_missing_identity_is_422(self) -> None:
        ctx = self._finished_ctx()
        r = self.client.post(f"/v1/turns/{ctx}/cancel")
        self.assertEqual(r.status_code, 422)

    def test_bad_ctx_id_is_422(self) -> None:
        r = self.client.post("/v1/turns/..%2Fetc%2Fpasswd/cancel", json={"principal": P})
        self.assertIn(r.status_code, (404, 422))


if __name__ == "__main__":
    unittest.main(verbosity=2)


class CrossTenantCancelIsNotFoundEverywhere(_Base):
    """跨租户取消：**在途**与**已结束**两种状态都必须 404。

    早先只挡了在途那支。对已结束的回合做跨租户取消会拿到 409 + 真实 phase ——
    而 409 本身就等于承认"这个 ctx 存在"，拿 id 批量试就能探测别人的任务
    （soak 驱动就是靠这个撞出来的：`cancel_cross:409`）。
    """

    calls: list[tuple[str, dict]] = []

    def test_finished_turn_other_tenant_is_404(self) -> None:
        body = self.client.post("/v1/turns",
                                json={"goal": "纯文本", "principal": P}).json()
        ctx = body["vertex"]["ctx_id"]
        r = self.client.post(f"/v1/turns/{ctx}/cancel", json={"principal": OTHER})
        self.assertEqual(r.status_code, 404, r.text)
        self.assertEqual(r.json()["error"], "ctx_not_found")
        self.assertNotIn("acme", r.text, "响应对其他租户泄露了归属租户")

    def test_owner_still_gets_409(self) -> None:
        """同一回合，**归属租户**自己取消仍应拿到 409 + 真实 phase。"""
        body = self.client.post("/v1/turns",
                                json={"goal": "纯文本", "principal": P}).json()
        ctx = body["vertex"]["ctx_id"]
        r = self.client.post(f"/v1/turns/{ctx}/cancel", json={"principal": P})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["phase"], "DONE")
