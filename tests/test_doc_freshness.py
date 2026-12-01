"""文档可移植性与版本号新鲜度的自测。

两种失败都在真文档里发生过：

  * `QUICKSTART.md` 第一条命令是 `cd /Users/supre/Documents/tmp/agent-runtime` ——
    别人 clone 后照抄必然 `No such file or directory`；
  * `DEPLOY.md` 的示例输出写 `version=0.1.0`，而 `serve.py` 早就是 0.8.0，
    照着示例对日志的人会以为装错了版本。
"""
from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import scripts.check_doc_freshness as fresh  # noqa: E402


class TestDocFreshness(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_root = fresh.ROOT
        self.tmp = pathlib.Path(tempfile.mkdtemp())

    def tearDown(self) -> None:
        fresh.ROOT = self._saved_root

    def _write(self, rel: str, body: str) -> None:
        p = self.tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")

    def _run(self) -> int:
        fresh.ROOT = self.tmp
        self._write("serve.py", 'VERSION = "0.8.0"\n')
        return fresh.check()

    def test_clean_docs_pass(self) -> None:
        self._write("README.md", "Turing 0.8.0\n```\ncd ~/Turing_AgentRuntime\n```\n")
        self.assertEqual(self._run(), 0)

    def test_absolute_home_fails(self) -> None:
        self._write("README.md", "```\ncd /Users/supre/Documents/tmp/agent-runtime\n```\n")
        self.assertEqual(self._run(), 1)

    def test_placeholder_home_passes(self) -> None:
        """`/Users/you/...` 这种占位符不算（有人确实这样写文档）。"""
        self._write("README.md", "cd /Users/you/repo\ncd /home/user/x\n")
        self.assertEqual(self._run(), 0)

    def test_stale_version_fails(self) -> None:
        self._write("README.md", "示例输出 version=0.1.0\n")
        self.assertEqual(self._run(), 1)

    def test_registered_version_passes(self) -> None:
        """白名单里的版本要能解释（如 PyPI 上同名的 AutoGen 占位包 0.0.1）。"""
        self._write("README.md", "别装 0.0.1，那是别人的包\n")
        self.assertEqual(self._run(), 0)

    def test_ips_and_python_versions_are_not_versions(self) -> None:
        """`127.0.0.1` / `3.14.3` / `10.0.0.5` 都不能被当成项目版本号。

        最后那个是真踩过的：`\\b` 让 `10.0.0.5` 里的 `0.0.5` 也匹配上了，
        于是组合手册里每台内网 Redis 都被判成"过期版本号"。
        """
        self._write("README.md",
                    "curl 127.0.0.1:8000，py 3.14.3，wrk 4.2.0，"
                    "redis 10.0.0.5 与 172.16.0.10\n")
        self.assertEqual(self._run(), 0)

    def test_real_repo_is_clean(self) -> None:
        fresh.ROOT = self._saved_root
        self.assertEqual(fresh.check(), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
