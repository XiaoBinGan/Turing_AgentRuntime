"""告警规则必须"查得到数据"，且每个告警名都有阈值。

RUNBOOK 过去按告警名索引，但**不给阈值** —— 拿到 `TurnLatencyP95High` 这个名字
也写不出规则。更糟的是末尾写着"Workflow 堆积没有指标"，而
`agent_runtime_workflow_running` 早就导出了：照着旧笔记做会以为缺能力。

这里锁三件事：每个告警名都在阈值表里、PromQL 里的指标名真实存在、缺指标的能力
被明确标成"不能写"而不是悄悄留空。
"""
from __future__ import annotations

import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
RUNBOOK = ROOT / "docs" / "design" / "RUNBOOK.md"
OBS = ROOT / "core" / "observability.py"
SERVE = ROOT / "serve.py"


def _text() -> str:
    return RUNBOOK.read_text(encoding="utf-8")


class TestRunbookAlerts(unittest.TestCase):
    def test_threshold_chapter_exists(self) -> None:
        self.assertIn("## 告警阈值", _text())

    def test_every_named_alert_has_a_row(self) -> None:
        """正文提到的告警名（`InstanceDown` 这种）必须在阈值表里能查到。"""
        text = _text()
        named = set(re.findall(r"`([A-Z][A-Za-z0-9]+(?:High|Critical|Spike|Failing|Down|Backlog|Active|Exceeded))`", text))
        self.assertTrue(named, "没扫到任何告警名，测试本身失效了")
        missing = sorted(n for n in named if f"| `{n}` |" not in text)
        self.assertEqual(missing, [], f"这些告警名没有阈值行：{missing}")

    def test_promql_metrics_exist_in_code(self) -> None:
        """阈值表里用的指标名，必须真能在导出侧找到（防止写了个不存在的 series）。

        只查「现在就能写的规则」那一节：「不能写」「待补」两节里的名字是**提议**，
        本来就还不存在 —— 把它们也要求存在，等于逼文档别写缺口。
        """
        text = _text()
        live = text.split("### 现在就能写的规则", 1)[1].split("### 不能写", 1)[0]
        cited = set(re.findall(r"\b(agent_runtime_[a-z_]+)", live))
        self.assertTrue(cited, "阈值表里没引用任何指标名")
        # 指标名由 prefix + 后缀拼成，因此按后缀在代码里核对
        code = OBS.read_text(encoding="utf-8") + SERVE.read_text(encoding="utf-8")
        suffixes = set(re.findall(r'"([a-z_]+)"', code))
        unknown = []
        for name in cited:
            suffix = name[len("agent_runtime_"):].replace("_bucket", "")
            if suffix not in suffixes and f'"{suffix}"' not in code:
                unknown.append(name)
        self.assertEqual(sorted(unknown), [], f"这些指标名代码里没有：{sorted(unknown)}")

    def test_unavailable_metrics_are_named(self) -> None:
        """缺指标的能力要显式列出来 —— 否则会被当成"已经有覆盖"。"""
        text = _text()
        for gap in ("配额拒绝率", "副作用落盘失败"):
            self.assertIn(gap, text, f"{gap} 没有在「不能写」里说明")

    def test_stale_claim_removed(self) -> None:
        """旧笔记说 workflow_running 没指标，这条已经被证伪。"""
        text = _text()
        self.assertIn("agent_runtime_workflow_running", text)
        self.assertNotIn("| Workflow 堆积 | `agent_runtime_workflow_running` |", text,
                         "待补表里还留着已经有了的指标")


if __name__ == "__main__":
    unittest.main(verbosity=2)
