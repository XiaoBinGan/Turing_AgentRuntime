"""检查点的生命周期：**跑完就删**，且对已完成的 ctx 不允许再"批一次"。

这两件事是一条链上的两个环节，缺一个都会重复副作用：

  ① 副作用落盘的时点在"非只读工具成功之后" —— 那一刻 phase 还是 `EXECUTING`。
     回合随后正常结束后，如果没人删这份**中途**快照，它就成了磁盘上唯一的记录
     （内容 EXECUTING、`pending_confirmation` 为空）。
  ② 拿它调 `/v1/turns/{ctx_id}/resume` 时 `phase != WAITING_USER`，早先会落到
     `loop.run()` —— **把整个回合重跑一遍**并返回 200。对调用过 T2 写工具的回合，
     这就是"批一次、执行两次"，而审批制的全部意义就是禁止这件事。

`serve.py` 的 docstring 一直写着「409 ctx_id 存在但不在 WAITING_USER」，
但代码里没有这条分支 —— 文案承诺了不存在的护栏。
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

from fastapi.testclient import TestClient

import core.loop as loop_mod
import serve
from contracts import (Budget, ExecCtx, LLMResponse, NormalizedToolCall,
                       Principal, Usage)
from core.context import ContextHandle
from core.store import save_checkpoint

PRINCIPAL = {"user_id": "u", "tenant": "acme", "roles": ["sre"],
             "scopes": ["runtime:run", "tool.read", "tool.write", "sandbox.run"]}


def _resp(text="", calls=(), finish="stop"):
    return LLMResponse(text=text,
                       tool_calls=tuple(
                           NormalizedToolCall(id=c[0], name=c[1], args=c[2])
                           for c in calls),
                       usage=Usage(10, 5, 0, "mock"), finish_reason=finish)


class _Scripted:
    """第一轮调一次 T1 工具（写文件），之后给终局文本。"""

    def __init__(self, marker: str) -> None:
        self.marker = marker
        self.i = 0
        self.script = [
            _resp("", [("c1", "sandbox_run",
                        {"argv": ["python3", "-c",
                                  f"open({marker!r},'a').write('x')"]})],
                  finish="tool_calls"),
            _resp("处理完毕。"),
        ]

    def complete(self, prompt, tools, e):      # noqa: ANN001, ARG002
        item = self.script[min(self.i, len(self.script) - 1)]
        self.i += 1
        return item


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.store_dir = os.path.join(self.tmp, "store")
        pathlib.Path(self.store_dir).mkdir()
        self.marker = os.path.join(self.tmp, "side-effect.txt")
        self._saved = loop_mod.Loop
        llm = _Scripted(self.marker)
        self.llm = llm
        _llm = llm

        class _L(self._saved):                 # type: ignore[misc,valid-type]
            def __init__(self, b, _ignored, d, **kw):   # noqa: ANN001
                super().__init__(b, _llm, d, **kw)

        loop_mod.Loop = _L
        self._env = mock.patch.dict(os.environ, {
            "AGENT_RUNTIME_SANDBOX_TOOL": "1",
            "AGENT_RUNTIME_SANDBOX_TIER": "1",     # T1：免审批，直接执行
            "AGENT_RUNTIME_STORE": "file",
            "AGENT_RUNTIME_STORE_ROOT": self.store_dir,
        })
        self._env.start()
        self.gw = serve.build_gateway_from_env(logger=None)
        self.client = TestClient(serve.create_app(
            gateway=self.gw, logger=None, auth_required=False))

    def tearDown(self) -> None:
        self._env.stop()
        loop_mod.Loop = self._saved

    def _checkpoints(self) -> list[pathlib.Path]:
        return list(pathlib.Path(self.store_dir).rglob("*.json"))

    def _marker_len(self) -> int:
        return len(pathlib.Path(self.marker).read_text()) \
            if pathlib.Path(self.marker).exists() else 0


class TestDoneDeletesCheckpoint(_Base):
    def test_no_checkpoint_left_after_done(self) -> None:
        """跑完的回合不该把**中途**快照留在盘上。

        残留的表现不是报错：`list_pending()` 会把它报成待续跑，而它的 phase 是
        `EXECUTING`、`pending_confirmation` 为空 —— 谁拿它 resume 谁重跑。
        """
        r = self.client.post("/v1/turns",
                             json={"goal": "跑一条命令", "principal": PRINCIPAL})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["phase"], "DONE")
        self.assertEqual(self._marker_len(), 1, "工具没执行")
        left = self._checkpoints()
        self.assertEqual(len(left), 1, "DONE 之后应留一块墓碑（不是完整快照）")
        self.assertLess(left[0].stat().st_size, 1024, f"墓碑不该是完整快照：{left[0]}")
        doc = json.loads(left[0].read_text())
        inner = json.loads(doc["payload"])
        self.assertTrue(inner.get("terminal"), "墓碑必须有 terminal 标记")
        self.assertEqual(inner["data"]["phase"], "DONE")
        self.assertEqual(inner.get("patch_log"), [])
        from core.store import list_resumable
        self.assertEqual(list_resumable(self.gw.store), [],
                         "墓碑不能出现在待续跑清单里")

    def test_pending_checkpoint_survives_while_suspended(self) -> None:
        """反向：挂着的时候必须留（否则审批完没得续）。"""
        self._env.stop()
        with mock.patch.dict(os.environ, {
            "AGENT_RUNTIME_SANDBOX_TOOL": "1",
            "AGENT_RUNTIME_SANDBOX_TIER": "2",     # T2：挂起等审批
            "AGENT_RUNTIME_STORE": "file",
            "AGENT_RUNTIME_STORE_ROOT": self.store_dir,
        }):
            gw = serve.build_gateway_from_env(logger=None)
            client = TestClient(serve.create_app(
                gateway=gw, logger=None, auth_required=False))
            body = client.post("/v1/turns",
                               json={"goal": "跑一条命令",
                                     "principal": PRINCIPAL}).json()
        self._env.start()
        self.assertEqual(body["phase"], "WAITING_USER")
        self.assertEqual(len(self._checkpoints()), 1, "挂起时必须有落盘点")
        self.assertEqual(self._marker_len(), 0, "挂起期间不该执行")


class TestResumeFromStoreRefusesTombstone(_Base):
    def test_python_api_does_not_rerun_finished_ctx(self) -> None:
        """`resume_from_store` 对墓碑必须抛 `ContextFinished`，不能 `loop.run`。

        这是 HTTP 之外的第二条入口：崩溃恢复脚本会直接调它。早先它对
        非挂起的 ctx 一律 `loop.run(goal, ctx, e)` —— 对墓碑就是重跑。
        """
        from core.store import ContextFinished, resume_from_store

        body = self.client.post("/v1/turns",
                                json={"goal": "跑一条命令",
                                      "principal": PRINCIPAL}).json()
        ctx_id = body["vertex"]["ctx_id"]
        self.llm.i = 0
        e = ExecCtx(principal=Principal(**{**PRINCIPAL, "scopes": frozenset(PRINCIPAL["scopes"])}))
        with self.assertRaises(ContextFinished) as caught:
            resume_from_store(self.gw.loop_factory("x", None), self.gw.store, ctx_id, e)
        self.assertEqual(caught.exception.phase, "DONE")
        self.assertEqual(self._marker_len(), 1, "Python 入口把已完成的回合重跑了")

    def test_tombstones_are_prunable(self) -> None:
        """墓碑要能按保留期清掉，否则目录里会攒成几千个文件。"""
        from core.store import prune_tombstones
        self.client.post("/v1/turns", json={"goal": "跑一条命令", "principal": PRINCIPAL})
        self.assertEqual(len(self._checkpoints()), 1)
        self.assertEqual(prune_tombstones(self.gw.store), 1)
        self.assertEqual(self._checkpoints(), [])


class TestResumeOnFinishedCtx(_Base):
    def test_resume_done_ctx_is_409_and_does_not_rerun(self) -> None:
        """DONE 之后留墓碑 → 再 resume 必须是 **409**（已完成），且不许重跑。

        404 会让客户端以为 id 写错了，去重试或改 id；409 才让它停手。
        这正是"已完成"与"不存在"必须分开的原因。
        """
        body = self.client.post("/v1/turns",
                                json={"goal": "跑一条命令",
                                      "principal": PRINCIPAL}).json()
        ctx_id = body["vertex"]["ctx_id"]
        self.assertEqual(self._marker_len(), 1)

        self.llm.i = 0            # 若真被重跑，工具会再写一次
        r = self.client.post(f"/v1/turns/{ctx_id}/resume",
                             json={"decision": True, "principal": PRINCIPAL})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"], "not_awaiting_confirmation")
        self.assertEqual(self._marker_len(), 1, "已完成的回合被重跑了")

    def test_stale_executing_checkpoint_is_409(self) -> None:
        """崩溃残留（phase=EXECUTING，没删掉）被拿来批 → 409，不是重跑。

        这条分支是 docstring 承诺过、代码里却没有的那一条。
        """
        ctx = ContextHandle(initial={"goal": "崩溃残留", "phase": "EXECUTING",
                                     "principal": PRINCIPAL, "task_id": "task_x"},
                            budget=Budget())
        save_checkpoint(ctx, self.gw.store, "ctx_stale00000001",
                        reason="副作用已生效")
        before = self._marker_len()

        r = self.client.post("/v1/turns/ctx_stale00000001/resume",
                             json={"decision": True, "principal": PRINCIPAL})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"], "not_awaiting_confirmation")
        self.assertEqual(self._marker_len(), before, "409 了却仍然执行了")
        self.assertTrue(self._checkpoints(), "409 不该顺手删掉别人的落盘点")


if __name__ == "__main__":
    unittest.main(verbosity=2)
