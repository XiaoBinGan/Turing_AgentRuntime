"""`scripts/check_env_docs.py` 的自测：环境变量必须"代码读的都有文档"。

这条门禁是 README/DEPLOY 完善度的下限：`serve.py` 读 79 个变量，其中
`SANDBOX_ALLOW` / `SANDBOX_TIER`（沙箱白名单与风险档）、`WORKFLOW_*`（容量）
曾经只存在于代码里 —— 运维看不到名字，只能读源码或猜。
"""
from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from scripts.check_env_docs import EXEMPT, _documented, _used, check  # noqa: E402


class TestEnvDocsCoverage(unittest.TestCase):
    def test_repo_is_clean(self) -> None:
        """本仓当前必须过（README/DEPLOY 与代码同步）。"""
        self.assertEqual(check(), 0)

    def test_sensitive_switches_are_documented(self) -> None:
        """沙箱白名单/风险档这类"配错就出事"的开关，必须在部署手册里。"""
        doc = _documented()
        for name in ("AGENT_RUNTIME_SANDBOX_ALLOW", "AGENT_RUNTIME_SANDBOX_TIER",
                     "AGENT_RUNTIME_PARALLEL_TOOLS", "AGENT_RUNTIME_WORKFLOW_WORKERS",
                     "AGENT_RUNTIME_TOMBSTONE_TTL_S", "AGENT_RUNTIME_STORE_PATH"):
            self.assertIn(name, doc, f"{name} 没写进部署手册")

    def test_every_used_var_is_documented(self) -> None:
        missing = sorted((_used() - set(EXEMPT)) - _documented())
        self.assertEqual(missing, [], f"这些变量只有代码知道：{missing}")

    def test_exemptions_have_reasons(self) -> None:
        """白名单不是垃圾桶：每条都得写清楚为什么豁免。"""
        for name, reason in EXEMPT.items():
            self.assertTrue(str(reason).strip(), f"{name} 豁免但没写理由")


if __name__ == "__main__":
    unittest.main(verbosity=2)
