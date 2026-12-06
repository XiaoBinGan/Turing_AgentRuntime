"""独立测试报告（2026-12-07）里 6 条缺陷的回归测试。

每条都先复现过再修，所以这里的断言写成"修好之后必须为真"，并在失败信息里
写明**修之前的现象** —— 将来有人把这行改回去，报错会直接告诉他后果。
"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from unittest import mock

from fastapi.testclient import TestClient

import core.loop as loop_mod
import serve
from contracts import (LLMResponse, NormalizedToolCall, Phase, Result, TermReason,
                       Usage)
from core.gateway import Gateway
from core.kv import DistributedInfo

PRINCIPAL = {"user_id": "u", "tenant": "acme", "roles": ["sre"],
             "scopes": ["runtime:run", "tool.read", "tool.write", "sandbox.run"]}
OTHER = {"user_id": "v", "tenant": "other", "roles": ["sre"],
         "scopes": ["runtime:run", "tool.read", "tool.write", "sandbox.run"]}


class _StuckLoop:
    """直接返回"有界收口但没达成目标"的 Result，绕开 LLM 细节。"""

    def __init__(self, reason: TermReason) -> None:
        self.reason = reason

    def run(self, goal, ctx, e):                      # noqa: ANN001
        return Result(phase=Phase.FAILED, term_reason=self.reason,
                      text="步数用尽", steps=4, partial=True)


class P01FailedTurnIsNotSuccess(unittest.TestCase):
    """P0-1：`ok:true` + HTTP 200 + `phase:FAILED`。"""

    def _gateway(self, reason: TermReason) -> Gateway:
        return Gateway(lambda goal, tc: _StuckLoop(reason))

    def test_failed_phase_sets_ok_false(self) -> None:
        for reason in (TermReason.NO_PROGRESS, TermReason.MAX_STEPS,
                       TermReason.BUDGET):
            with self.subTest(reason=reason):
                r = self._gateway(reason).handle({"goal": "x", "principal": PRINCIPAL})
                self.assertFalse(r.ok, f"{reason} 的回合不能报 ok=true")
                self.assertEqual(r.phase, "FAILED")
                self.assertTrue(r.error.startswith("turn_failed"),
                                f"失败必须带稳定错误码，实际 {r.error!r}")

    def test_bounded_failure_keeps_http_200(self) -> None:
        """有界收口是"请求被正确处理"，不该 5xx —— 否则客户端会重试风暴。"""
        r = self._gateway(TermReason.MAX_STEPS).handle(
            {"goal": "x", "principal": PRINCIPAL})
        self.assertEqual(serve.status_for_result(r), 200)
        self.assertEqual(serve.error_code(r.error), "turn_failed")

    def test_success_still_ok(self) -> None:
        class Done:
            def run(self, goal, ctx, e):              # noqa: ANN001
                return Result(phase=Phase.DONE, term_reason=TermReason.DONE,
                              text="好了", steps=1)
        r = Gateway(lambda goal, tc: Done()).handle(
            {"goal": "x", "principal": PRINCIPAL})
        self.assertTrue(r.ok)

    def test_workflow_node_sees_failure(self) -> None:
        """工作流节点不能只看 ok —— 失败收口必须判失败，否则流水线显示 done。"""
        ok, _steps, _err, term = serve._node_facts({
            "ok": True, "phase": "FAILED", "term_reason": "NO_PROGRESS",
            "partial": True, "steps": 4})
        self.assertFalse(ok, "失败节点被记成 done（P0-1 的连锁后果）")
        self.assertEqual(term, "NO_PROGRESS")

    def test_workflow_node_resumed_marker_is_success(self) -> None:
        """续跑回填的 `RESUMED` 不是失败 —— 不能用"必须等于 DONE"来判。"""
        ok, _s, _e, _t = serve._node_facts(
            {"ok": True, "term_reason": "RESUMED", "steps": 2})
        self.assertTrue(ok)


class P02FactoryHonoursAuthEnv(unittest.TestCase):
    """P0-2：`app_factory()` 静默关闭鉴权。"""

    ENV = {"AGENT_RUNTIME_API_KEYS": "k1:acme:runtime:run",
           "AGENT_RUNTIME_ALLOW_ANONYMOUS": "0",
           "AGENT_RUNTIME_ADMIN_TOKEN": "adm-secret",
           "AGENT_RUNTIME_AUTH": "on"}

    def test_factory_enforces_api_key(self) -> None:
        with mock.patch.dict(os.environ, self.ENV, clear=False):
            c = TestClient(serve.app_factory())
            # 修前：无凭据 200（principal 由请求体自报）
            self.assertEqual(c.get("/v1/info").status_code, 401)
            self.assertEqual(c.post("/v1/turns", json={
                "goal": "x", "principal": PRINCIPAL}).status_code, 401)
            auth = c.get("/v1/info", headers={"X-API-Key": "k1"}).json()["auth"]
            self.assertTrue(auth["enabled"])
            self.assertEqual(auth["api_keys"], 1)

    def test_factory_registers_admin_endpoint(self) -> None:
        with mock.patch.dict(os.environ, self.ENV, clear=False):
            c = TestClient(serve.app_factory())
            h = {"X-API-Key": "k1"}
            # 修前：404（端点根本没注册）
            self.assertEqual(c.post("/v1/admin/tools/reload", headers=h).status_code, 403)
            self.assertIn(c.post("/v1/admin/tools/reload",
                                 headers={**h, "X-Admin-Token": "adm-secret"}).status_code,
                          (200, 503))

    def test_probe_short_circuit_keeps_kind(self) -> None:
        """P3-6：走 `ping()` 的依赖也要自述后端名，否则 backends 里是空串。"""
        class PingOnly:
            def ping(self): return True
            def info(self):
                return DistributedInfo(backend="redis", atomic=True, shared=True,
                                       note="127.0.0.1:6390")
        detail = serve._probe_inner(serve.DepSpec(name="kv", obj=PingOnly()))
        self.assertTrue(detail["ok"])
        self.assertEqual(detail["kind"], "redis", "backends.kv 会是空串")


class P13ShutdownExits(unittest.TestCase):
    """P1-3：工厂模式 drain 完成后进程不退出。"""

    def test_self_exit_requires_server_entry(self) -> None:
        """测试/库用法下**绝不**自己退出（否则会打死宿主进程）。"""
        self.assertFalse(serve.create_app().state.serve_entry)

    def test_factory_marks_serve_entry(self) -> None:
        with mock.patch.dict(os.environ, {"AGENT_RUNTIME_AUTH": "off"}, clear=False):
            self.assertTrue(serve.create_app_from_env(serve_entry=True).state.serve_entry)


class P24CrossTenantResumeIs404(unittest.TestCase):
    """P2-4：跨租户 resume 返 403 并回显租户名。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self._saved = loop_mod.Loop
        self._env = mock.patch.dict(os.environ, {
            "AGENT_RUNTIME_SANDBOX_TOOL": "1",
            "AGENT_RUNTIME_SANDBOX_TIER": "2",
            "AGENT_RUNTIME_STORE": "file",
            "AGENT_RUNTIME_STORE_ROOT": self.tmp}, clear=False)
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        loop_mod.Loop = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_other_tenant_gets_404_not_403(self) -> None:
        def _resp(calls=(), finish="stop"):
            return LLMResponse(text="", tool_calls=tuple(
                NormalizedToolCall(id=c[0], name=c[1], args=c[2]) for c in calls),
                usage=Usage(10, 5, 0, "mock"), finish_reason=finish)

        class Scripted:
            def __init__(self): self.i = 0
            def complete(self, p, t, e):
                self.i += 1
                if self.i == 1:
                    return _resp([("c1", "sandbox_run", {"argv": ["echo", "hi"]})],
                                 "tool_calls")
                return LLMResponse(text="完成", usage=Usage(10, 5, 0, "mock"),
                                   finish_reason="stop")
            last_cost_usd = 0.0

        llm = Scripted()
        base = self._saved

        class L2(base):
            def __init__(self, b, _l, d, **kw): super().__init__(b, llm, d, **kw)
        loop_mod.Loop = L2
        gw = serve.build_gateway_from_env(logger=None)
        c = TestClient(serve.create_app(gateway=gw, logger=None, auth_required=False))
        r = c.post("/v1/turns", json={"goal": "跑一条命令", "principal": PRINCIPAL})
        ctx = r.json()["vertex"]["ctx_id"]
        r2 = c.post(f"/v1/turns/{ctx}/resume",
                    json={"decision": True, "principal": OTHER})
        # 修前：403 + "属于租户 'acme'"（泄露存在性）
        self.assertEqual(r2.status_code, 404, r2.text)
        self.assertEqual(r2.json()["error"], "ctx_not_found")
        self.assertNotIn("acme", r2.text)


class P3SmallFixes(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(serve.create_app())

    def test_workflow_response_has_both_id_keys(self) -> None:
        """P3-5：提交回 `workflow_id`、详情回 `id` —— 现在两边都有。"""
        r = self.client.post("/v1/workflows", json={
            "name": "s", "principal": PRINCIPAL,
            "nodes": [{"name": "a", "goal": "A"}]})
        body = r.json()
        self.assertEqual(r.status_code, 202, r.text)
        self.assertEqual(body.get("id"), body.get("workflow_id"))

    def test_malformed_json_is_400(self) -> None:
        """P3-8：语法错误 → 400 invalid_json，字段名是 body 而不是字符偏移。"""
        r = self.client.post("/v1/turns", content=b"{oops",
                             headers={"content-type": "application/json"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"], "invalid_json")
        self.assertEqual(r.json()["fields"][0]["field"], "body")

    def test_nul_byte_in_goal_is_rejected(self) -> None:
        r = self.client.post("/v1/turns", json={
            "goal": "a\u0000b", "principal": PRINCIPAL})
        self.assertEqual(r.status_code, 422, r.text)
        body = r.json()
        self.assertIn("goal", body["detail"])            # 人读摘要点名了字段
        self.assertIn("NUL", body["fields"][0]["message"])  # 精确原因在 fields 里


if __name__ == "__main__":
    unittest.main(verbosity=2)


class AdminTokenIsItsOwnCredential(unittest.TestCase):
    """复测报告 §2：鉴权 + admin token 同时开启时，admin token 单独进不了门。

    修前三种写法全挂：`Bearer <admin>` → 403「未启用 Bearer/JWT」；
    `X-API-Key` + `Bearer <admin>` → 403「同时提供了两种凭据」；
    `X-Admin-Token` → 中间件先一步 401。

    根因：admin token 被当成"第二个用户凭据"，`/v1/admin/*` 也要过用户鉴权
    中间件。它是**独立凭据轴** —— 配了它就从前缀豁免，端点自己定长比较。
    """

    ENV = {"AGENT_RUNTIME_API_KEYS": "sk-qa:acme:runtime:run",
           "AGENT_RUNTIME_ADMIN_TOKEN": "qa-admin",
           "AGENT_RUNTIME_AUTH": "on"}

    def setUp(self) -> None:
        self._env = mock.patch.dict(os.environ, self.ENV, clear=False)
        self._env.start()
        self.client = TestClient(serve.create_app_from_env(serve_entry=True))

    def tearDown(self) -> None:
        self._env.stop()

    def test_bearer_admin_token_alone(self) -> None:
        r = self.client.post("/v1/admin/tools/reload",
                             headers={"Authorization": "Bearer qa-admin"})
        self.assertEqual(r.status_code, 200, r.text)

    def test_x_admin_token_alone(self) -> None:
        r = self.client.post("/v1/admin/tools/reload",
                             headers={"X-Admin-Token": "qa-admin"})
        self.assertEqual(r.status_code, 200, r.text)

    def test_both_credentials_together(self) -> None:
        """用户凭据 + admin token 同时给也必须放行（它们是两条轴，不是二选一）。"""
        r = self.client.post("/v1/admin/tools/reload",
                             headers={"Authorization": "Bearer qa-admin",
                                      "X-API-Key": "sk-qa"})
        self.assertEqual(r.status_code, 200, r.text)

    def test_wrong_admin_token_still_blocked(self) -> None:
        r = self.client.post("/v1/admin/tools/reload",
                             headers={"X-Admin-Token": "wrong"})
        self.assertEqual(r.status_code, 403)
        r2 = self.client.post("/v1/admin/tools/reload")
        self.assertEqual(r2.status_code, 403, "没带 token 不能放行")

    def test_user_surface_still_requires_credentials(self) -> None:
        """豁免只对 admin 前缀生效，用户端点仍然 fail-closed。"""
        r = self.client.post("/v1/turns", json={"goal": "x", "principal": PRINCIPAL})
        self.assertEqual(r.status_code, 401)


    def test_factory_entry_with_both_credentials(self) -> None:
        """**走真正的工厂入口**（不是 helper）验一次 —— 复测方要求的那条回归。

        `app_factory()` 是 uvicorn 多 worker 的入口，它和 `main()` 曾经的差别
        正是这类 bug 的温床，所以这条用例直接调它，不经 `create_app_from_env`
        的便利参数。
        """
        with mock.patch.dict(os.environ, self.ENV, clear=False):
            c = TestClient(serve.app_factory())
            self.assertEqual(
                c.post("/v1/admin/tools/reload",
                       headers={"Authorization": "Bearer qa-admin"}).status_code, 200)
            self.assertEqual(
                c.post("/v1/admin/tools/reload").status_code, 403)
            self.assertEqual(
                c.post("/v1/turns", json={"goal": "x",
                                          "principal": PRINCIPAL}).status_code, 401)

    def test_no_admin_token_means_no_exemption(self) -> None:
        """不配 admin token 时不豁免 —— 否则用户鉴权被这条悄悄削弱。"""
        with mock.patch.dict(os.environ, {"AGENT_RUNTIME_ADMIN_TOKEN": ""}, clear=False):
            c = TestClient(serve.create_app_from_env(serve_entry=True))
            self.assertEqual(c.post("/v1/admin/tools/reload").status_code, 401)
