"""`list_pending()` 与 `list_all()`：名字即契约。

早先 `list_pending()` 返回**全部**落盘点（含终态墓碑），于是按名字使用它的
调用方会对已完成的回合白跑一遍 `resume`（墓碑一律 409）。墓碑需要被清理任务
扫到 —— 那用 `list_all()`。

三件套都要验：Memory / File / SQLite（Redis 走 meta 的 phase，逻辑同 SQLite）。
"""
from __future__ import annotations

import pathlib
import tempfile
import unittest

from contracts import Budget
from core.context import ContextHandle
from core.sqlite_store import SQLiteStore
from core.store import (
    FileStore, MemoryStore, is_tombstone, save_checkpoint, save_tombstone,
)


def _snapshot(store, ctx_id: str) -> None:
    ctx = ContextHandle(initial={"goal": "挂着", "phase": "WAITING_USER",
                                 "principal": {"tenant": "acme"}}, budget=Budget())
    save_checkpoint(ctx, store, ctx_id, reason="等审批")


class _Mixin:
    def make_store(self):                     # noqa: ANN201
        raise NotImplementedError

    def test_tombstone_excluded_from_pending(self) -> None:
        store = self.make_store()
        save_tombstone(store, "ctx_done0000001", phase="DONE")
        self.assertEqual(store.list_pending(), [],
                         "已完成的回合不该出现在待续跑里")
        self.assertEqual(store.list_all(), ["ctx_done0000001"],
                         "墓碑要能被清理任务扫到")

    def test_snapshot_still_pending(self) -> None:
        store = self.make_store()
        _snapshot(store, "ctx_wait0000001")
        self.assertEqual(store.list_pending(), ["ctx_wait0000001"])

    def test_both_together(self) -> None:
        store = self.make_store()
        _snapshot(store, "ctx_wait0000002")
        save_tombstone(store, "ctx_done0000002", phase="DONE")
        self.assertEqual(store.list_pending(), ["ctx_wait0000002"])
        self.assertEqual(set(store.list_all()),
                         {"ctx_wait0000002", "ctx_done0000002"})

    def test_aborted_also_excluded(self) -> None:
        store = self.make_store()
        save_tombstone(store, "ctx_abort000001", phase="ABORTED")
        self.assertEqual(store.list_pending(), [])


class TestMemoryStore(_Mixin, unittest.TestCase):
    def make_store(self):
        return MemoryStore()


class TestFileStore(_Mixin, unittest.TestCase):
    def make_store(self):
        return FileStore(tempfile.mkdtemp())


class TestSQLiteStore(_Mixin, unittest.TestCase):
    def make_store(self):
        return SQLiteStore(str(pathlib.Path(tempfile.mkdtemp(), "s.db3")))


class TestPruneUsesListAll(unittest.TestCase):
    def test_prune_finds_tombstones_that_pending_hides(self) -> None:
        """这条是本次改动的关键：`list_pending()` 现在**看不到**墓碑，
        所以清理必须走 `list_all()` —— 走错就永远清不掉。"""
        from core.store import prune_tombstones
        store = FileStore(tempfile.mkdtemp())
        save_tombstone(store, "ctx_done0000003", phase="DONE")
        self.assertEqual(store.list_pending(), [])
        self.assertEqual(prune_tombstones(store), 1)
        self.assertEqual(store.list_all(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
