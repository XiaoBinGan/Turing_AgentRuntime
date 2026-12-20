"""Dispatcher 长跑资源边界回归（48h soak 事故）。

覆盖三件事：

  * `trace_log` / `denied_log` 有界，但 `stats()` 的累计 calls/kinds 不因截断丢语义；
  * `release_turn()` 按 turn 清 `_turn_calls`，其它 turn 不受影响（Loop 回合结束调用）；
  * Loop.run / Loop.resume 在成功和异常路径都通过 finally 释放 turn 计数。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from contracts import (  # noqa: E402
    Budget,
    ExecCtx,
    Principal,
    RiskTier,
    SideEffect,
    ToolManifest,
    ToolOutcome,
    ToolResult,
)
from core.loop import Loop  # noqa: E402
from plane.tool import Dispatcher, Normalizer, Policy, ToolRegistry  # noqa: E402
from tests.test_loop import FakeBuilder, FakeContext, ScriptedLLM, resp  # noqa: E402


def _exec(turn_id: str = "turn_test") -> ExecCtx:
    return ExecCtx(
        principal=Principal(user_id="u_test", tenant="acme",
                            scopes=frozenset({"tool.read", "tool.write"})),
        budget=Budget(), deadline=0, turn_id=turn_id)


def _dispatcher(manifest: ToolManifest, fn) -> Dispatcher:
    reg = ToolRegistry()
    reg.register(manifest, fn)
    return Dispatcher(
        reg,
        policy=Policy(),
        normalizer=Normalizer(artifact_dir=tempfile.mkdtemp(prefix="disp-bounds-")),
    )


class DispatcherLogBounds(unittest.TestCase):
    def test_trace_and_denied_logs_are_bounded_but_stats_keep_totals(self):
        calls = {"n": 0}

        def fn(_args, _e):
            calls["n"] += 1
            return {"ok": True}

        man = ToolManifest(
            name="danger", side_effect=SideEffect.READ_ONLY, risk_tier=RiskTier.T2_HIGH,
            description="需要审批", input_schema=None)
        d = _dispatcher(man, fn)
        total = Dispatcher.TRACE_LOG_LIMIT + 500
        for i in range(total):
            out = d.invoke("danger", {"i": i}, _exec(f"t{i}"))
            self.assertEqual(out.kind, "needs_confirmation")

        self.assertEqual(calls["n"], 0, "未审批的 T2 不应执行")
        self.assertEqual(len(d.trace_log), Dispatcher.TRACE_LOG_LIMIT)
        self.assertEqual(len(d.denied_log), Dispatcher.DENIED_LOG_LIMIT)
        self.assertEqual(d.trace_log[-1]["kind"], "needs_confirmation")
        self.assertEqual(d.denied_log[-1]["kind"], "needs_confirmation")

        st = d.stats()
        self.assertEqual(st["calls"], total, "stats.calls 仍是累计值，不是窗口大小")
        self.assertEqual(st["kinds"], {"needs_confirmation": total})
        self.assertEqual(st["cache_entries"], 0)


class DispatcherTurnCalls(unittest.TestCase):
    def _make(self):
        def echo(args, _e):
            return {"echo": args.get("text", "")}

        man = ToolManifest(
            name="echo", side_effect=SideEffect.READ_ONLY, risk_tier=RiskTier.T0_SAFE,
            description="回显", input_schema=None)
        return _dispatcher(man, echo)

    def test_release_turn_only_clears_that_turn(self):
        d = self._make()
        d.invoke("echo", {"text": "a"}, _exec("turn_a"))
        d.invoke("echo", {"text": "b"}, _exec("turn_b"))
        self.assertEqual(set(d._turn_calls), {"turn_a", "turn_b"})

        d.release_turn("turn_a")
        self.assertEqual(set(d._turn_calls), {"turn_b"})
        self.assertEqual(d._turn_calls["turn_b"]["echo"], 1)
        d.release_turn("turn_b")
        self.assertEqual(d._turn_calls, {})
        d.release_turn("turn_b")            # 幂等
        d.release_turn("")

    def test_many_turns_do_not_accumulate_when_released(self):
        d = self._make()
        for i in range(300):
            e = _exec(f"turn_{i}")
            d.invoke("echo", {"text": str(i)}, e)
            d.release_turn(e.turn_id)
        self.assertEqual(d._turn_calls, {})
        self.assertEqual(d.stats()["calls"], 300)
        self.assertLessEqual(len(d.trace_log), Dispatcher.TRACE_LOG_LIMIT)


class LoopReleasesTurnState(unittest.TestCase):
    def test_run_releases_turn_on_success(self):
        def echo(args, _e):
            return {"echo": args.get("text", "")}

        man = ToolManifest(
            name="echo", side_effect=SideEffect.READ_ONLY, risk_tier=RiskTier.T0_SAFE,
            description="回显", input_schema=None)
        d = _dispatcher(man, echo)
        llm = ScriptedLLM([
            resp(calls=[("c1", "echo", {"text": "hi"})]),
            resp(text="done"),
        ])
        loop = Loop(FakeBuilder(), llm, d)
        e = _exec("turn_ok")
        result = loop.run("say hi", FakeContext(), e)
        self.assertEqual(result.term_reason.value if hasattr(result.term_reason, "value")
                         else str(result.term_reason), "DONE")
        self.assertEqual(d._turn_calls, {}, "Loop 结束后应释放 per-turn 计数")
        self.assertEqual(d.stats()["calls"], 1)

    def test_run_and_resume_release_on_exception(self):
        class Spy:
            manifests: list = []

            def __init__(self):
                self.released: list[str] = []

            def invoke(self, name, args, e):
                return ToolOutcome.ok(ToolResult(tool=name, payload={}))

            def release_turn(self, turn_id):
                self.released.append(turn_id)

        spy = Spy()
        loop = Loop(FakeBuilder(), ScriptedLLM([]), spy, tools=[])
        loop._drive = lambda ctx, e: (_ for _ in ()).throw(RuntimeError("boom"))

        with self.assertRaises(RuntimeError):
            loop.run("x", FakeContext(), _exec("turn_run_boom"))
        with self.assertRaises(RuntimeError):
            loop.resume(FakeContext(), _exec("turn_resume_boom"), True)
        self.assertEqual(spy.released, ["turn_run_boom", "turn_resume_boom"])


if __name__ == "__main__":
    unittest.main()
