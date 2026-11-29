"""墓碑清理：函数 + 后台线程 + 开关。

`prune_tombstones()` 只是函数，**没人定时调就等于没有**。墓碑本身是免疫漏的
（264 字节、不可续跑），但没人删就会攒：每秒 20 回合的实例跑一周是 1200 万块，
`FileStore.list_pending()` 会从"扫目录"退化成"扫一小时"——而那正是
`/v1/contexts` 的底层调用。

这里锁三件事：只删墓碑不碰快照、按 TTL 判断、线程能干净停下。
"""
from __future__ import annotations

import os
import pathlib
import tempfile
import time
import unittest
from unittest import mock

import serve
from core.context import ContextHandle
from core.store import (
    MemoryStore, TombstoneSweeper, is_tombstone, load_tombstone_phase,
    prune_tombstones, save_checkpoint, save_tombstone,
)
from contracts import Budget


class _Log:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def info(self, ev, **kw): self.events.append((ev, kw))
    def warn(self, ev, **kw): self.events.append((ev, kw))
    def error(self, ev, **kw): self.events.append((ev, kw))
    def debug(self, *a, **k): pass


def _store_with_both() -> MemoryStore:
    """一个 store：一块墓碑 + 一个可续跑的快照。"""
    st = MemoryStore()
    save_tombstone(st, "ctx_done00000001", phase="DONE", task_id="t1", tenant="acme")
    ctx = ContextHandle(initial={"goal": "挂着", "phase": "WAITING_USER",
                                 "principal": {"tenant": "acme"}}, budget=Budget())
    save_checkpoint(ctx, st, "ctx_wait00000001", reason="等审批")
    return st


class TestTombstoneBasics(unittest.TestCase):
    def test_tombstone_is_small_and_marked(self) -> None:
        st = MemoryStore()
        save_tombstone(st, "ctx_done00000002", phase="DONE")
        raw = st.load("ctx_done00000002")
        self.assertTrue(is_tombstone(raw))
        self.assertLess(len(raw), 1024, "墓碑不该是完整快照")
        self.assertEqual(load_tombstone_phase(st, "ctx_done00000002"), "DONE")

    def test_prune_leaves_snapshots_alone(self) -> None:
        """**只删墓碑**。删掉可续跑的快照就是数据丢失。"""
        st = _store_with_both()
        self.assertEqual(prune_tombstones(st), 1)
        self.assertIsNone(st.load("ctx_done00000001"))
        self.assertIsNotNone(st.load("ctx_wait00000001"), "可续跑的快照被误删")

    def test_prune_respects_ttl(self) -> None:
        """保留期内的墓碑不动。"""
        st = MemoryStore()
        save_tombstone(st, "ctx_done00000003", phase="DONE")
        now = time.time() * 1000.0
        self.assertEqual(prune_tombstones(st, older_than_s=3600, now_ms=now), 0)
        self.assertEqual(
            prune_tombstones(st, older_than_s=3600, now_ms=now + 7200 * 1000), 1)


class TestSweeperThread(unittest.TestCase):
    def test_sweep_once_counts_and_logs(self) -> None:
        st = _store_with_both()
        log = _Log()
        # TTL=1s，但墓碑是刚写的 → 用"一小时后的时钟"触发过期，
        # 而不是 sleep（TTL 判断本身已经被 test_prune_respects_ttl 覆盖）
        sweeper = TombstoneSweeper(st, ttl_s=1, interval_s=3600, logger=log,
                                   clock=lambda: (time.time() + 3600) * 1000.0)
        self.assertEqual(sweeper.sweep_once(), 1)
        self.assertEqual(sweeper.removed, 1)
        self.assertTrue([e for e, _ in log.events if e == "tombstones.swept"])

    def test_start_stop_is_clean(self) -> None:
        """线程必须能停下并 join —— 关停时还在写盘的线程会让进程卡住。"""
        st = MemoryStore()
        # 间隔有下限（`max(1.0, interval)`）：不允许把清理线程开成忙轮询，
        # 那会在空 store 上把 CPU 打满。所以测试按真实下限等一轮。
        sweeper = TombstoneSweeper(st, ttl_s=1, interval_s=1.0)
        sweeper.start()
        self.assertTrue(sweeper.running)
        time.sleep(1.3)
        sweeper.stop(timeout_s=2.0)
        self.assertFalse(sweeper.running)
        self.assertGreaterEqual(sweeper.sweeps, 1, "线程没真正跑过")

    def test_rejects_non_positive_ttl(self) -> None:
        with self.assertRaises(ValueError):
            TombstoneSweeper(MemoryStore(), ttl_s=0)


class TestWiringInServe(unittest.TestCase):
    def setUp(self) -> None:
        self.root = pathlib.Path(tempfile.mkdtemp())

    def _app_with(self, env: dict):
        """注意：`/v1/info` 的 `config` 是**在读请求时**从 `os.environ` 取的，
        所以 patch 必须包住请求，不能只包住建 app。"""
        return mock.patch.dict(os.environ, env, clear=False)

    def test_disabled_by_default(self) -> None:
        """不配 TTL = 不清理（策略决定不该由运行时替部署方拍板）。"""
        with self._app_with({"AGENT_RUNTIME_STORE": "file",
                             "AGENT_RUNTIME_STORE_ROOT": str(self.root)}):
            app = serve.create_app(
                gateway=serve.build_gateway_from_env(logger=None),
                logger=None, auth_required=False)
            with TestClientCtx(app) as client:
                cfg = client.get("/v1/info").json()["config"]
        self.assertNotIn("AGENT_RUNTIME_TOMBSTONE_TTL_S", cfg)

    def test_negative_ttl_is_rejected(self) -> None:
        with self._app_with({"AGENT_RUNTIME_STORE": "file",
                             "AGENT_RUNTIME_STORE_ROOT": str(self.root),
                             "AGENT_RUNTIME_TOMBSTONE_TTL_S": "-5"}):
            with self.assertRaises(RuntimeError):
                serve.create_app(gateway=serve.build_gateway_from_env(logger=None),
                                 logger=None, auth_required=False)

    def test_ttl_visible_in_info(self) -> None:
        with self._app_with({"AGENT_RUNTIME_STORE": "file",
                             "AGENT_RUNTIME_STORE_ROOT": str(self.root),
                             "AGENT_RUNTIME_TOMBSTONE_TTL_S": "604800"}):
            app = serve.create_app(
                gateway=serve.build_gateway_from_env(logger=None),
                logger=None, auth_required=False)
            with TestClientCtx(app) as client:
                cfg = client.get("/v1/info").json()["config"]
        self.assertEqual(cfg["AGENT_RUNTIME_TOMBSTONE_TTL_S"], "604800")


class TestSweeperActuallyRuns(unittest.TestCase):
    """**行为验证**：装配之后，lifespan 里真的起了线程、真的把墓碑删了。

    只断言"环境变量出现在 /v1/info"是不够的 —— 那只能证明配置被读到了。
    这里让墓碑立刻过期（TTL≈0）+ 扫描间隔 1 秒，等一轮，看文件是否消失。
    """

    def test_lifespan_starts_sweeper_and_prunes(self) -> None:
        root = pathlib.Path(tempfile.mkdtemp())
        env = {
            "AGENT_RUNTIME_STORE": "file",
            "AGENT_RUNTIME_STORE_ROOT": str(root),
            "AGENT_RUNTIME_TOMBSTONE_TTL_S": "0.001",
            "AGENT_RUNTIME_TOMBSTONE_SWEEP_S": "1",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            gw = serve.build_gateway_from_env(logger=None)
            save_tombstone(gw.store, "ctx_sweep0000001", phase="DONE")
            app = serve.create_app(gateway=gw, logger=None, auth_required=False)
            with TestClientCtx(app) as client:
                self.assertEqual(client.get("/healthz").status_code, 200)
                deadline = time.time() + 3.0
                while time.time() < deadline and gw.store.load("ctx_sweep0000001"):
                    time.sleep(0.1)
                left = gw.store.load("ctx_sweep0000001")
        self.assertIsNone(left, "lifespan 没把清理线程跑起来（墓碑还在）")


class TestClientCtx:
    """with 语法包一层：lifespan 必须在进入时启动（sweeper 在 startup 里起）。"""

    def __init__(self, app) -> None:
        from fastapi.testclient import TestClient
        self._client = TestClient(app)

    def __enter__(self):
        self._client.__enter__()
        return self._client

    def __exit__(self, *exc):
        return self._client.__exit__(*exc)


if __name__ == "__main__":
    unittest.main(verbosity=2)
