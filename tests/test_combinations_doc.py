"""组合手册必须覆盖每个可选能力面，且不许引用不存在的 env / 事件名。

`DEPLOY.md` §2 回答"每个旋钮干什么"，`COMBINATIONS.md` 回答"哪些旋钮一起拧"。
后者最容易腐坏：加了一个面、删了一个事件，组合手册还写着旧名字，读者照着配
会得到"启动失败 + 手册里没有的症状"。
"""
from __future__ import annotations

import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "design" / "COMBINATIONS.md"
DEPLOY = ROOT / "docs" / "design" / "DEPLOY.md"
SERVE = ROOT / "serve.py"

#: 每个可选能力面至少要被某条组合提到一次
PLANES = (
    "AGENT_RUNTIME_TOOLS", "AGENT_RUNTIME_SANDBOX_TOOL", "AGENT_RUNTIME_SANDBOX_ALLOW",
    "AGENT_RUNTIME_KNOWLEDGE", "AGENT_RUNTIME_RESOURCES", "AGENT_RUNTIME_SEMANTIC",
    "AGENT_RUNTIME_EXTRACTOR", "AGENT_RUNTIME_BLACKBOARD", "AGENT_RUNTIME_SESSION",
    "AGENT_RUNTIME_WORKERS", "AGENT_RUNTIME_RATE_LIMIT_DISTRIBUTED",
)


class TestCombinationsDoc(unittest.TestCase):
    def setUp(self) -> None:
        self.text = DOC.read_text(encoding="utf-8")

    def test_doc_exists_and_is_linked(self) -> None:
        self.assertTrue(DOC.exists())
        deploy = DEPLOY.read_text(encoding="utf-8")
        self.assertIn("COMBINATIONS.md", deploy, "部署手册没有指向组合手册")

    def test_covers_every_plane(self) -> None:
        missing = [p for p in PLANES if p not in self.text]
        self.assertEqual(missing, [], f"组合手册没覆盖这些面：{missing}")

    def test_env_names_are_real(self) -> None:
        """手册里写的 env 必须是代码真读的（防止改名后手册还在用旧名）。"""
        used = set(re.findall(r"[\"'](AGENT_RUNTIME_[A-Z0-9_]+)[\"']",
                              SERVE.read_text(encoding="utf-8")))
        claimed = set(re.findall(r"\b(AGENT_RUNTIME_[A-Z0-9_]+)\b", self.text))
        bogus = sorted(claimed - used - {"AGENT_RUNTIME_SANDBOX_ALLOW"})
        self.assertEqual(bogus, [], f"手册引用了代码不读的变量：{bogus}")

    def test_log_events_are_real(self) -> None:
        """手册让人 grep 的事件名必须真会在启动日志里出现。"""
        serve = SERVE.read_text(encoding="utf-8")
        events = set(re.findall(r'logger\.(?:info|warn)\(\s*"([a-z_.]+)"', serve))
        cited = set(re.findall(r"`([a-z]+(?:\.[a-z_]+)+)`\s*（", self.text))
        bogus = sorted(e for e in cited if e not in events)
        self.assertEqual(bogus, [], f"手册引用了不存在的事件：{bogus}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
