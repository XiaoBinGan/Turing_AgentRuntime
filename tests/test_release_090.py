"""0.9.0 新增契约的回归：

  * 审批覆盖：`AGENT_RUNTIME_SCRIPTED_TOOL` 夹具会走真实 dispatcher（T2 挂起 → 审批）；
  * 挂起快照 TTL：`AGENT_RUNTIME_PENDING_TTL_S` 清掉无人续跑的 WAITING_USER 快照；
  * 安全强制：`DYNAMIC_TOOLS=1` 且未启鉴权 → 拒绝启动；
  * `tool_state` 跨轮契约（方案 a）：响应回传 handler 修改后的 state。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import serve  # noqa: E402
from core.store import (  # noqa: E402
    MemoryStore, TombstoneSweeper, prune_pending, save_checkpoint, save_tombstone,
)
from contracts import Budget  # noqa: E402
from core.context import ContextHandle  # noqa: E402

P = {"user_id": "u", "tenant": "acme", "roles": ["sre"],
     "scopes": ["runtime:run", "tool.read", "tool.write", "sandbox.run"]}


class ScriptedToolFixture(unittest.TestCase):
    ENV = {"AGENT_RUNTIME_AUTH": "off", "AGENT_RUNTIME_SANDBOX_TOOL": "1",
           "AGENT_RUNTIME_SANDBOX_TIER": "2",
           "AGENT_RUNTIME_SCRIPTED_TOOL": "sandbox_run",
           "AGENT_RUNTIME_SCRIPTED_TOOL_ARGS": '{"argv": ["git", "--version"]}'}

    def _client(self, env=None):
        return TestClient(serve.create_app())

    def test_goal_with_tool_name_suspends_then_resumes(self):
        with mock.patch.dict(os.environ, self.ENV, clear=False):
            c = self._client()
            r = c.post("/v1/turns", json={"goal": "sandbox_run 写一下", "principal": P})
            body = r.json()
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(body["phase"], "WAITING_USER", body.get("error"))
            self.assertEqual(body["vertex"]["tool_calls"], [], "挂起前不应有已执行调用")
            ctx = body["vertex"]["ctx_id"]
            r2 = c.post(f"/v1/turns/{ctx}/resume", json={"decision": True, "principal": P})
            b2 = r2.json()
            self.assertEqual(r2.status_code, 200, r2.text)
            self.assertEqual(b2["phase"], "DONE")
            calls = [t["tool"] for t in b2["vertex"]["tool_calls"]]
            self.assertEqual(calls, ["sandbox_run"])
            self.assertTrue(b2["vertex"]["tool_calls"][0]["ok"])

    def test_goal_without_tool_name_does_not_call(self):
        with mock.patch.dict(os.environ, self.ENV, clear=False):
            c = self._client()
            body = c.post("/v1/turns", json={"goal": "只是普通问题", "principal": P}).json()
            self.assertEqual(body["phase"], "DONE")
            self.assertEqual(body["vertex"]["tool_calls"], [])

    def test_fixture_off_by_default(self):
        env = {k: v for k, v in self.ENV.items()
               if not k.startswith("AGENT_RUNTIME_SCRIPTED_TOOL")}
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("AGENT_RUNTIME_SCRIPTED_TOOL", None)
            os.environ.pop("AGENT_RUNTIME_SCRIPTED_TOOL_ARGS", None)
            c = self._client()
            body = c.post("/v1/turns",
                          json={"goal": "sandbox_run 写一下", "principal": P}).json()
            self.assertEqual(body["phase"], "DONE")
            self.assertEqual(body["vertex"]["tool_calls"], [])


class PendingSnapshotsTTL(unittest.TestCase):
    def _store_with_pending(self) -> MemoryStore:
        st = MemoryStore()
        ctx = ContextHandle(initial={"goal": "挂着", "phase": "WAITING_USER",
                                     "principal": {"tenant": "acme"}}, budget=Budget())
        save_checkpoint(ctx, st, "ctx_wait00000001", reason="等审批")
        return st

    def test_prune_pending_removes_expired_only(self):
        st = self._store_with_pending()
        now = 0.0
        # 还没过期：不删
        self.assertEqual(prune_pending(st, older_than_s=3600, now_ms=now), 0)
        # 过期后：删
        saved = st.saved_at("ctx_wait00000001")
        self.assertEqual(
            prune_pending(st, older_than_s=3600, now_ms=saved + 7200 * 1000), 1)
        self.assertIsNone(st.load("ctx_wait00000001"))

    def test_prune_pending_leaves_tombstones(self):
        st = MemoryStore()
        save_tombstone(st, "ctx_done00000001", phase="DONE")
        self.assertEqual(prune_pending(st, older_than_s=0.1, now_ms=1e18), 0)
        self.assertIsNotNone(st.load("ctx_done00000001"))

    def test_sweeper_handles_pending_ttl(self):
        st = self._store_with_pending()
        sweeper = TombstoneSweeper(st, ttl_s=0.0, pending_ttl_s=1,
                                   interval_s=3600,
                                   clock=lambda: 1e18)
        self.assertEqual(sweeper.sweep_once(), 1)
        self.assertIsNone(st.load("ctx_wait00000001"))


class DynamicToolsRequiresAuth(unittest.TestCase):
    def test_refuses_without_auth(self):
        with mock.patch.dict(os.environ, {"AGENT_RUNTIME_DYNAMIC_TOOLS": "1",
                                          "AGENT_RUNTIME_AUTH": "off"}, clear=False):
            with self.assertRaises(serve.StartupRefused) as cm:
                serve.app_factory()
            self.assertIn("DYNAMIC_TOOLS", str(cm.exception))

    def test_allows_with_api_keys(self):
        env = {"AGENT_RUNTIME_DYNAMIC_TOOLS": "1",
               "AGENT_RUNTIME_API_KEYS": "sk-t:acme:runtime:run tool.read"}
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("AGENT_RUNTIME_AUTH", None)
            app = serve.create_app_from_env(env=dict(os.environ), serve_entry=True)
            self.assertIsNotNone(getattr(app.state, "authenticator", None))


MODULE = '''
def make_counter(state):
    def bump(args, ctx):
        state["n"] = int(state.get("n", 0)) + 1
        return {"n": state["n"]}
    return bump
'''


class ToolStateCrossTurn(unittest.TestCase):
    """方案 (a)：请求带 tool_state → 响应 `vertex.tool_state` 回传改后的 state。"""

    ADD = [{"name": "bump", "description": "加一", "factory": "bumpmod:make_counter",
            "side_effect": "read_only", "risk_tier": 0,
            "input_schema": {"type": "object", "properties": {}}}]

    def test_state_roundtrip(self):
        tmp = tempfile.mkdtemp()
        with open(os.path.join(tmp, "bumpmod.py"), "w", encoding="utf-8") as fh:
            fh.write(MODULE)
        sys.path.insert(0, tmp)
        sys.modules.pop("bumpmod", None)
        try:
            env = {"AGENT_RUNTIME_AUTH": "off",
                   "AGENT_RUNTIME_DYNAMIC_TOOLS": "1",
                   "AGENT_RUNTIME_SCRIPTED_TOOL": "bump",
                   "AGENT_RUNTIME_SCRIPTED_TOOL_ARGS": "{}"}
            with mock.patch.dict(os.environ, env, clear=False):
                c = TestClient(serve.create_app())
                r1 = c.post("/v1/turns", json={
                    "goal": "bump 一次", "principal": P, "tools": self.ADD,
                    "tool_state": {"n": 0}}).json()
                self.assertEqual(r1["phase"], "DONE", r1.get("error"))
                self.assertEqual(r1["vertex"]["tool_state"], {"n": 1})
                r2 = c.post("/v1/turns", json={
                    "goal": "bump 两次", "principal": P, "tools": self.ADD,
                    "tool_state": r1["vertex"]["tool_state"]}).json()
                self.assertEqual(r2["vertex"]["tool_state"], {"n": 2})
        finally:
            sys.path.remove(tmp)


if __name__ == "__main__":
    unittest.main(verbosity=2)
