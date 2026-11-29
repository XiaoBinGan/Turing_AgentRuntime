"""vertex 用量与成本：Loop 早就算好了，别在出口丢掉。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.gateway import Gateway  # noqa: E402
from tests.test_loop import FINAL, FakeContext, make_exec, make_loop  # noqa: E402


class _Ctx:
    def __init__(self, data):
        self.data = data
    def get(self, key):
        return self.data.get(key)


class VertexUsageTest(unittest.TestCase):
    def test_accounting_records_cost(self):
        loop, llm, _, _ = make_loop([FINAL])
        llm.last_cost_usd = 0.00125           # openai_compat 的单次调用成本
        ctx, e = FakeContext(), make_exec()
        loop.run("x", ctx, e)
        self.assertAlmostEqual(e.budget.cost_used_usd, 0.00125, places=9)
        self.assertEqual(ctx.data["usage"]["input_tokens"], 10)
        self.assertEqual(ctx.data["usage"]["output_tokens"], 5)

    def test_usage_of_shape(self):
        got = Gateway._usage_of(_Ctx({"usage": {
            "input_tokens": 10, "output_tokens": 5, "cache_hit_tokens": 2,
            "total_tokens": 15, "calls": 1, "model": "m"}}))
        self.assertEqual(got, {"input_tokens": 10, "output_tokens": 5,
                               "cache_hit_tokens": 2, "total_tokens": 15,
                               "calls": 1, "model": "m"})

    def test_usage_of_missing_is_empty_not_zeros(self):
        self.assertEqual(Gateway._usage_of(_Ctx({})), {})
        self.assertEqual(Gateway._usage_of(None), {})


if __name__ == "__main__":
    unittest.main()
