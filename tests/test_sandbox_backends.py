"""tests/test_sandbox_backends.py — W27 执行隔离后端 SPI 的单测。

约束（测试必须遵守）：
* 默认不依赖宿主 Docker / nsjail：可用性走 `probe=` / `which=` 注入，执行层走
  `backend._execute` monkeypatch（实例属性覆盖绑定方法）。
* 真实 Docker / nsjail 用例仅在 `TURING_DOCKER_E2E=1` / `TURING_NSJAIL_SECCOMP_E2E=1`
  时运行，其他环境默认跳过。
* 超时用例靠真实子进程（`python3` 脚本 + `sleep` 孙进程），验证「杀的是进程组」。
* 断言里不假设任何具体路径 / 用户名。

跑法：
    cd /Users/supre/Documents/tmp/agent-runtime && python3 -m unittest tests.test_sandbox_backends -v
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from contracts import SandboxPolicy  # noqa: E402
from plane.sandbox_backends import (  # noqa: E402
    DEFAULT_DOCKER_IMAGE,
    DEFAULT_PREFER,
    DOCKER_HARDENED_PIDS_LIMIT,
    DOCKER_HARDENED_TMPFS_SIZE,
    DOCKER_HARDENED_USER,
    DOCKER_ORPHAN_MAX_AGE_S,
    DOCKER_SANDBOX_CREATED_LABEL,
    DOCKER_SANDBOX_LABEL,
    DOCKER_SANDBOX_LABEL_KEY,
    DOCKER_SANDBOX_RUN_ID_LABEL,
    NSJAIL_SECCOMP_POLICY,
    NSJAIL_STRICT_SECCOMP_POLICY,
    SHELL_META,
    _nsjail_seccomp_policy,
    STRENGTH_RANK,
    BackendSelector,
    DockerBackend,
    NsjailBackend,
    NullBackend,
    SandboxStrengthUnmet,
    SandboxTimeout,
    SandboxUnavailable,
    SubprocessBackend,
    assert_strength,
    enforceable_rlimits,
    guard_argv,
    run_guarded,
    strength_rank,
)
from plane.sandbox_tool import DEFAULT_ALLOWED_COMMANDS, HandlerSandbox  # noqa: E402


# ══════════════════════════════════════════════════════════════
# 工具
# ══════════════════════════════════════════════════════════════
def _wait_gone(pid: int, timeout_s: float = 5.0) -> bool:
    """轮询直到 pid 消失（已回收/已死）。返回是否消失。"""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:          # pragma: no cover — 进程还在但换了属主
            return False
        time.sleep(0.02)
    return False


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:              # pragma: no cover
        return True
    return True


class _FakeExec:
    """假执行层：记录 argv，返回预设输出。永不启动真实进程。"""

    def __init__(self, exit_code: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.calls: list[list[str]] = []
        self.kwargs: list[dict] = []
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr

    def __call__(self, argv, **kwargs) -> dict:
        self.calls.append(list(argv))
        self.kwargs.append(dict(kwargs))
        return {"exit_code": self.exit_code, "stdout": self.stdout,
                "stderr": self.stderr}


class _TimeoutDockerExec:
    """模拟 `docker run` 超时；可按需写 cidfile / 让清理命令失败。"""

    def __init__(self, *, cid: str = "deadbeef", write_cidfile: bool = True,
                 fail_cleanup: bool = False) -> None:
        self.calls: list[list[str]] = []
        self.kwargs: list[dict] = []
        self.cid = cid
        self.write_cidfile = write_cidfile
        self.fail_cleanup = fail_cleanup

    def __call__(self, argv, **kwargs) -> dict:
        self.calls.append(list(argv))
        self.kwargs.append(dict(kwargs))
        if list(argv)[:2] == ["docker", "run"]:
            if self.write_cidfile:
                cidfile = Path(argv[argv.index("--cidfile") + 1])
                cidfile.write_text(self.cid, encoding="utf-8")
            raise SandboxTimeout("timeout after 1000ms", argv=argv,
                                 partial_stdout="partial-out",
                                 partial_stderr="partial-err")
        if self.fail_cleanup and list(argv)[1] == "kill":
            raise SandboxTimeout("cleanup kill timeout", argv=argv)
        if self.fail_cleanup and list(argv)[1] == "rm":
            return {"exit_code": 1, "stdout": "", "stderr": "No such container"}
        return {"exit_code": 0, "stdout": "", "stderr": ""}


class _StubBackend:
    """最小后端替身：只实现契约，用于强度闸门与 run_guarded 的旁路测试。"""

    name = "stub"
    strength = "none"

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def available(self) -> bool:
        return True

    def run(self, argv, *, cwd=None, timeout_ms=None, env=None) -> dict:
        self.calls.append(list(argv))
        return {"exit_code": 0, "stdout": "stub\n", "stderr": "",
                "duration_ms": 0.0, "argv": list(argv), "backend": self.name,
                "strength": self.strength, "truncated": False}


# ══════════════════════════════════════════════════════════════
# 1-7：SubprocessBackend
# ══════════════════════════════════════════════════════════════
@unittest.skipUnless(os.name == "posix",
                     "SubprocessBackend 用例依赖 POSIX 外部命令/进程组/rlimit")
class TestSubprocessBackend(unittest.TestCase):
    def test_01_runs_echo(self) -> None:
        """真实子进程执行 echo：exit_code 0、stdout 正确、结果字段齐全。"""
        box = SubprocessBackend(policy=SandboxPolicy())
        got = box.run(["echo", "hi"])
        self.assertEqual(got["exit_code"], 0)
        self.assertEqual(got["stdout"], "hi\n")
        self.assertEqual(got["stderr"], "")
        self.assertEqual(got["argv"], ["echo", "hi"])
        for key in ("exit_code", "stdout", "stderr", "duration_ms", "argv",
                    "backend", "strength", "truncated"):
            self.assertIn(key, got)
        self.assertGreaterEqual(got["duration_ms"], 0.0)

    def test_02_not_in_allowlist(self) -> None:
        """白名单外命令 → PermissionError（且根本没启动进程）。"""
        box = SubprocessBackend(policy=SandboxPolicy())   # 默认白名单无 rm
        with self.assertRaises(PermissionError):
            box.run(["rm", "-rf", "/"])

    def test_02b_bare_command_name_only(self) -> None:
        """白名单按 basename 比对，但不能用路径执行同名二进制。"""
        box = SubprocessBackend(policy=SandboxPolicy())
        with self.assertRaises(PermissionError):
            box.run(["/bin/echo", "x"])

    def test_03_shell_meta_rejected(self) -> None:
        """元字符注入 → PermissionError（逐字符覆盖 SHELL_META）。"""
        box = SubprocessBackend(policy=SandboxPolicy())
        for ch in sorted(SHELL_META):
            with self.subTest(meta=ch):
                with self.assertRaises(PermissionError):
                    box.run(["echo", f"a{ch}id"])
        # 经典注入串
        for payload in ("; id", "`id`", "$(id)", "a|b", "a&&b", "a>b", "x\nid"):
            with self.subTest(payload=payload):
                with self.assertRaises(PermissionError):
                    box.run(["echo", payload])

    def test_04_shape_errors(self) -> None:
        """空 argv / 非 list / 非 str 元素 → ValueError。"""
        box = SubprocessBackend(policy=SandboxPolicy())
        with self.assertRaises(ValueError):
            box.run([])
        with self.assertRaises(ValueError):
            box.run("echo hi")                        # str 不是 list
        with self.assertRaises(ValueError):
            box.run(("echo", "hi"))                   # tuple 也不是 list
        with self.assertRaises(ValueError):
            box.run(None)
        with self.assertRaises(ValueError):
            box.run(["echo", b"bytes"])               # 字节串逃逸

    def test_05_timeout_kills_process_group(self) -> None:
        """超时抛 SandboxTimeout，且**孙进程**一起死（不是只杀直接子进程）。"""
        script = Path(tempfile.mkdtemp(prefix="w27-")) / "spawn.py"
        self.addCleanup(shutil.rmtree, script.parent, True)   # 清理临时脚本，不留垃圾
        pidfile = script.parent / "child.pid"
        script.write_text(textwrap.dedent(
            """
            import subprocess, sys, time
            child = subprocess.Popen(["sleep", "30"])
            open(sys.argv[1], "w").write(str(child.pid))
            time.sleep(30)
            """
        ), encoding="utf-8")

        policy = SandboxPolicy(allowed_commands=("python3",), timeout_ms=400,
                               max_cpu_seconds=30)
        box = SubprocessBackend(policy=policy)
        started = time.monotonic()
        with self.assertRaises(SandboxTimeout) as ctx:
            box.run(["python3", str(script), str(pidfile)], timeout_ms=400)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 10.0, "超时后没有及时返回")
        self.assertIsInstance(ctx.exception, TimeoutError)   # 兼容内置类型
        self.assertIn("timeout", str(ctx.exception))

        grandchild = int(pidfile.read_text(encoding="utf-8").strip())
        self.assertTrue(_wait_gone(grandchild),
                        f"孙进程 {grandchild} 未随进程组被杀 —— 进程组逃逸")

    def test_06_stdout_truncated(self) -> None:
        """stdout 超过 max_output_bytes → 字节级截断 + truncated=True。"""
        box = SubprocessBackend(policy=SandboxPolicy(max_output_bytes=64))
        got = box.run(["echo", "x" * 500])
        self.assertTrue(got["truncated"])
        self.assertLessEqual(len(got["stdout"].encode("utf-8")), 64)

    def test_06b_no_truncation_flag_when_small(self) -> None:
        box = SubprocessBackend(policy=SandboxPolicy(max_output_bytes=4096))
        got = box.run(["echo", "ok"])
        self.assertFalse(got["truncated"])

    def test_07_strength_and_name(self) -> None:
        """strength 如实申报 "process"，结果里带 backend/strength 便于审计。"""
        box = SubprocessBackend(policy=SandboxPolicy())
        self.assertEqual(box.name, "subprocess")
        self.assertEqual(box.strength, "process")
        got = box.run(["echo", "x"])
        self.assertEqual(got["backend"], "subprocess")
        self.assertEqual(got["strength"], "process")
        self.assertTrue(box.available())
        self.assertTrue(box.reason)

    def test_07b_missing_binary_is_unavailable_not_crash(self) -> None:
        """白名单里放了一个本机没装的命令 → SandboxUnavailable（可归因）。"""
        box = SubprocessBackend(policy=SandboxPolicy(
            allowed_commands=("definitely-not-a-real-binary-w27",)))
        with self.assertRaises(SandboxUnavailable):
            box.run(["definitely-not-a-real-binary-w27"])

    def test_07c_rlimits_are_best_effort_but_reported(self) -> None:
        """rlimit 拒绝不能打死执行；真实生效项由 enforceable_rlimits 探测。

        Darwin 内核拒绝 RLIMIT_AS/DATA（`current limit exceeds maximum limit`），
        所以这里不能断言 AS=True；能断言的是：执行照常成功、CPU 限制可真设。
        """
        box = SubprocessBackend(policy=SandboxPolicy(max_memory_mb=512))
        got = box.run(["echo", "still-runs"])
        self.assertEqual(got["exit_code"], 0)
        limits = enforceable_rlimits(SandboxPolicy(max_memory_mb=512))
        self.assertIn("RLIMIT_CPU", limits)
        self.assertTrue(limits["RLIMIT_CPU"], "CPU 限制应当能设上")
        self.assertIsInstance(limits["RLIMIT_AS"], bool)   # 平台相关，但必须可查


# ══════════════════════════════════════════════════════════════
# 8-11：DockerBackend（全部注入，不碰真实 daemon）
# ══════════════════════════════════════════════════════════════
class TestDockerBackend(unittest.TestCase):
    def test_08_available_false_without_cli(self) -> None:
        """which 注入返回 None → available False，reason 说明 not found in PATH。"""
        box = DockerBackend(which=lambda _name: None, policy=SandboxPolicy())
        self.assertFalse(box.available())
        self.assertIn("not found in PATH", box.reason)

    def test_09_available_false_when_daemon_down(self) -> None:
        """CLI 在但 `docker info` 退出非 0 → available False（两段式探测）。"""
        box = DockerBackend(which=lambda _name: "/usr/local/bin/docker",
                            policy=SandboxPolicy())
        box._probe_daemon = lambda: (1, "Cannot connect to the Docker daemon")  # noqa: SLF001
        self.assertFalse(box.available())
        self.assertIn("docker info failed: exit 1", box.reason)

    def test_09b_available_true_when_daemon_ok(self) -> None:
        """daemon 活着 **且镜像就绪** 才可用。

        镜像那一半必须一起打桩：只桩 `_probe_daemon` 的版本会去问真实
        daemon 要镜像，于是"有没有 Docker"决定了用例红绿 —— 门禁在
        装了 CLI 的机器上恒红，在没装的机器上恒绿。
        """
        box = DockerBackend(which=lambda _name: "/usr/local/bin/docker",
                            policy=SandboxPolicy())
        box._probe_daemon = lambda: (0, "27.0.0")          # noqa: SLF001
        box._image_present = lambda: True                  # noqa: SLF001
        self.assertTrue(box.available())
        self.assertEqual(box.strength, "container")

    def test_09e_exit_zero_without_output_is_daemon_down(self) -> None:
        """`docker info --format` 在 daemon 不可达时**退出 0 且无 stdout**。

        只看退出码会把「daemon 没起」写成「daemon ok 但镜像不在」，
        排查方向直接跑偏。这里桩的是 `_execute`（原始输出），让**真的**
        `_probe_daemon` 跑一遍判定 —— 桩 `_probe_daemon` 会把它绕过去。
        """
        box = DockerBackend(which=lambda _name: "/usr/local/bin/docker",
                            policy=SandboxPolicy())
        box._execute = lambda argv, **kw: {                # noqa: SLF001
            "exit_code": 0, "stdout": "", "stderr": ""}
        self.assertFalse(box.available())
        self.assertIn("docker info failed: exit 1", box.reason)

    def test_09f_exit_zero_but_error_text_is_failure(self) -> None:
        """stdout 空、stderr 有「Cannot connect」→ 失败，理由带原文。"""
        box = DockerBackend(which=lambda _name: "/usr/local/bin/docker",
                            policy=SandboxPolicy())
        box._execute = lambda argv, **kw: {                # noqa: SLF001
            "exit_code": 0, "stdout": "",
            "stderr": "Cannot connect to the Docker daemon at unix:///x.sock"}
        self.assertFalse(box.available())
        self.assertIn("Cannot connect", box.reason)
        self.assertIn("exit 1", box.reason)

    def test_09g_real_output_still_counts_as_alive(self) -> None:
        """有 ServerVersion 输出才算活着 —— 别把正常路径也判死。"""
        box = DockerBackend(which=lambda _name: "/usr/local/bin/docker",
                            policy=SandboxPolicy())
        box._execute = lambda argv, **kw: {                # noqa: SLF001
            "exit_code": 0, "stdout": "27.5.1\n", "stderr": ""}
        box._image_present = lambda: True                  # noqa: SLF001
        self.assertTrue(box.available())
        self.assertIn("docker info ok", box.reason)

    def test_09c_probe_says_yes_without_touching_which(self) -> None:
        """probe 注入优先：不查 which、不跑 docker info（宿主无 docker 也能测）。"""
        def _boom(_name):
            raise AssertionError("probe 生效时不该调用 which")

        box = DockerBackend(probe=lambda name: True, which=_boom,
                            policy=SandboxPolicy())
        self.assertTrue(box.available())
        self.assertEqual(box.reason, "probe says yes")

    def test_09d_daemon_probe_timeout_is_reported(self) -> None:
        """`docker info` 卡死（SandboxTimeout）→ exit 124 + 明确理由，不静默可用。"""
        box = DockerBackend(which=lambda _name: "/usr/local/bin/docker",
                            policy=SandboxPolicy())

        def _hang(argv, **kwargs):
            raise SandboxTimeout("timeout", argv=argv)

        box._execute = _hang                                 # noqa: SLF001
        self.assertFalse(box.available())
        self.assertIn("124", box.reason)

    def test_10_run_argv_has_isolation_flags(self) -> None:
        """run 构造的 argv 必须含 --network=none / --memory / --cpus 与镜像。"""
        fake = _FakeExec(stdout="in-container\n")
        box = DockerBackend(probe=lambda _n: True, policy=SandboxPolicy(max_memory_mb=256))
        box._execute = fake                                  # noqa: SLF001

        got = box.run(["echo", "hi"])
        self.assertEqual(got["exit_code"], 0)
        self.assertEqual(got["stdout"], "in-container\n")
        self.assertEqual(got["backend"], "docker")
        self.assertEqual(got["strength"], "container")
        self.assertEqual(len(fake.calls), 1)
        host = fake.calls[0]
        self.assertEqual(host[:3], ["docker", "run", "--rm"])
        self.assertIn("--network=none", host)
        self.assertIn("--memory=256m", host)
        self.assertIn("--cpus=1", host)
        self.assertIn(DEFAULT_DOCKER_IMAGE, host)
        # 容器内命令必须原样在镜像之后、顺序不变
        idx = host.index(DEFAULT_DOCKER_IMAGE)
        self.assertEqual(host[idx + 1:], ["echo", "hi"])
        # 逻辑 argv 与宿主 argv 分离：返回给上层的是「命令」，不是 docker 参数
        self.assertEqual(got["argv"], ["echo", "hi"])
        self.assertEqual(box.last_host_argv, host)

    def test_11_cwd_mapped_to_work_volume(self) -> None:
        """cwd → `-v CWD:/work -w /work`（绝对化，防相对路径歧义）。"""
        fake = _FakeExec()
        box = DockerBackend(probe=lambda _n: True, policy=SandboxPolicy())
        box._execute = fake                                  # noqa: SLF001

        box.run(["echo", "hi"], cwd="/tmp")
        host = fake.calls[0]
        self.assertIn("-v", host)
        self.assertIn(f"{os.path.abspath('/tmp')}:/work", host)
        self.assertEqual(host[host.index("-w") + 1], "/work")

    def test_11b_cwd_defaults_to_process_cwd(self) -> None:
        box = DockerBackend(policy=SandboxPolicy())
        host = box.build_argv(["echo", "hi"])
        self.assertIn(f"{os.path.abspath(os.getcwd())}:/work", host)

    def test_11c_allow_network_switches_network_mode(self) -> None:
        """`allow_network=True` 才放开网络（默认 none，不静默放行）。"""
        off = DockerBackend(policy=SandboxPolicy()).build_argv(["echo", "x"])
        on = DockerBackend(policy=SandboxPolicy(allow_network=True)).build_argv(["echo", "x"])
        self.assertIn("--network=none", off)
        self.assertIn("--network=bridge", on)

    def test_11d_docker_run_still_guards_argv(self) -> None:
        """容器里也不是法外之地：白名单与元字符照样拦（纵深）。"""
        box = DockerBackend(probe=lambda _n: True, policy=SandboxPolicy())
        box._execute = _FakeExec()                           # noqa: SLF001
        with self.assertRaises(PermissionError):
            box.run(["echo", "; id"])
        with self.assertRaises(PermissionError):
            box.run(["rm", "-rf", "/"])

    def test_11e_docker_run_uses_cidfile_and_unique_name(self) -> None:
        """每次 run 都带 --cidfile + 唯一 --name；成功后临时文件被清掉。"""
        fake = _FakeExec()
        box = DockerBackend(probe=lambda _n: True, policy=SandboxPolicy())
        box._execute = fake                                  # noqa: SLF001

        box.run(["echo", "hi"])
        host = fake.calls[0]
        self.assertEqual(host[:3], ["docker", "run", "--rm"])
        self.assertIn("--cidfile", host)
        self.assertIn("--name", host)
        cidfile = host[host.index("--cidfile") + 1]
        first_name = host[host.index("--name") + 1]
        self.assertTrue(first_name.startswith("turing-sbx-"))
        self.assertFalse(os.path.exists(cidfile), "临时 cidfile 未清理")

        box.run(["echo", "hi"])
        second = fake.calls[1]
        self.assertNotEqual(second[second.index("--cidfile") + 1], cidfile)
        self.assertNotEqual(second[second.index("--name") + 1], first_name)

    def test_11f_docker_timeout_kills_then_removes_container(self) -> None:
        """超时后按 cidfile 执行 `docker kill` 与 `docker rm -f`，再抛原超时。"""
        fake = _TimeoutDockerExec()
        box = DockerBackend(probe=lambda _n: True, policy=SandboxPolicy())
        box._execute = fake                                  # noqa: SLF001

        with self.assertRaises(SandboxTimeout) as ctx:
            box.run(["echo", "hi"], timeout_ms=1000)

        self.assertEqual(fake.calls[0][:2], ["docker", "run"])
        self.assertEqual(fake.calls[1], ["docker", "kill", "deadbeef"])
        self.assertEqual(fake.calls[2], ["docker", "rm", "-f", "deadbeef"])
        self.assertEqual([r["exit_code"] for r in box.last_cleanup], [0, 0])
        self.assertEqual(ctx.exception.partial_stdout, "partial-out")
        self.assertEqual(ctx.exception.partial_stderr, "partial-err")

    def test_11g_docker_cleanup_failures_never_mask_timeout(self) -> None:
        """kill 超时 / rm 失败都要记录，但原始 SandboxTimeout 必须原样上抛。"""
        fake = _TimeoutDockerExec(fail_cleanup=True)
        box = DockerBackend(probe=lambda _n: True, policy=SandboxPolicy())
        box._execute = fake                                  # noqa: SLF001

        with self.assertRaises(SandboxTimeout) as ctx:
            box.run(["echo", "hi"], timeout_ms=1000)

        self.assertEqual(len(fake.calls), 3, "kill 失败后仍必须尝试 rm -f")
        self.assertEqual(fake.calls[2], ["docker", "rm", "-f", "deadbeef"])
        self.assertEqual(len(box.last_cleanup), 2)
        self.assertTrue(box.last_cleanup[0]["error"])
        self.assertEqual(box.last_cleanup[1]["exit_code"], 1)
        self.assertEqual(ctx.exception.partial_stdout, "partial-out")
        self.assertIn("timeout after 1000ms", str(ctx.exception))

    def test_11h_docker_cidfile_missing_falls_back_to_name(self) -> None:
        """极早超时导致 cidfile 没落盘 → 用启动前生成的 --name 兜底清理。"""
        fake = _TimeoutDockerExec(write_cidfile=False)
        box = DockerBackend(probe=lambda _n: True, policy=SandboxPolicy())
        box.cidfile_wait_s = 0.0
        box._execute = fake                                  # noqa: SLF001

        with self.assertRaises(SandboxTimeout):
            box.run(["echo", "hi"], timeout_ms=1000)

        host = fake.calls[0]
        name = host[host.index("--name") + 1]
        self.assertEqual(fake.calls[1], ["docker", "kill", name])
        self.assertEqual(fake.calls[2], ["docker", "rm", "-f", name])

    @unittest.skipUnless(os.environ.get("TURING_DOCKER_E2E") == "1",
                         "设置 TURING_DOCKER_E2E=1 才跑真实 Docker 生命周期")
    def test_11i_real_docker_timeout_leaves_no_container(self) -> None:
        """真实 Docker：超时后宿主 docker CLI 被杀，容器也必须被 kill/rm。"""
        policy = SandboxPolicy(allowed_commands=("python3",), timeout_ms=1500)
        box = DockerBackend(policy=policy)
        if not box.available():
            self.skipTest(f"Docker 不可用：{box.reason}")

        with self.assertRaises(SandboxTimeout):
            box.run(["python3", "-c", "__import__('time').sleep(30)"],
                    timeout_ms=1500)

        host = box.last_host_argv
        name = host[host.index("--name") + 1]
        check = subprocess.run(
            ["docker", "ps", "-aq", "--filter", f"name=^{name}$"],
            capture_output=True, text=True, timeout=10)
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertEqual(check.stdout.strip(), "", f"超时后留下孤儿容器 {name}")

    def test_11j_docker_run_adds_gc_labels(self) -> None:
        """每次 run 的容器带 sandbox label、run_id 与 created_at。"""
        fake = _FakeExec()
        box = DockerBackend(probe=lambda _n: True, policy=SandboxPolicy())
        box._execute = fake                                  # noqa: SLF001

        box.run(["echo", "hi"])
        host = fake.calls[0]
        labels = [host[i + 1] for i, tok in enumerate(host[:-1]) if tok == "--label"]
        label_map = dict(item.split("=", 1) for item in labels)
        self.assertEqual(label_map.get(DOCKER_SANDBOX_LABEL_KEY), "1")
        self.assertEqual(label_map.get(DOCKER_SANDBOX_RUN_ID_LABEL),
                         box.last_run_id)
        self.assertIn(DOCKER_SANDBOX_CREATED_LABEL, label_map)
        self.assertGreater(int(label_map[DOCKER_SANDBOX_CREATED_LABEL]), 0)
        name = host[host.index("--name") + 1]
        self.assertTrue(name.endswith(box.last_run_id))

    def test_11k_prune_orphans_only_removes_old_exited(self) -> None:
        """GC 只删带 label 的已退出且超龄容器；运行中/太新/缺时间戳都跳过。"""
        now = int(time.time())
        lines = [
            f"cid-old|Exited (0) 2 hours ago|{DOCKER_SANDBOX_LABEL},"
            f"{DOCKER_SANDBOX_CREATED_LABEL}={now - 7200}",
            f"cid-run|Up 2 hours|{DOCKER_SANDBOX_LABEL},"
            f"{DOCKER_SANDBOX_CREATED_LABEL}={now - 7200}",
            f"cid-young|Exited (0) 1 second ago|{DOCKER_SANDBOX_LABEL},"
            f"{DOCKER_SANDBOX_CREATED_LABEL}={now - 10}",
            f"cid-noage|Exited (1) 3 hours ago|{DOCKER_SANDBOX_LABEL}",
            "cid-unlabeled|Exited (0) 3 hours ago|foo=bar",
        ]
        calls: list[list[str]] = []

        def _exec(argv, **kwargs):
            calls.append(list(argv))
            if argv[:2] == ["docker", "ps"]:
                return {"exit_code": 0, "stdout": "\n".join(lines),
                        "stderr": ""}
            if argv[:2] == ["docker", "rm"]:
                return {"exit_code": 0, "stdout": "", "stderr": ""}
            raise AssertionError(f"unexpected docker command: {argv!r}")

        box = DockerBackend(probe=lambda _n: True, policy=SandboxPolicy())
        box._execute = _exec                                  # noqa: SLF001
        res = box.prune_orphans(older_than_s=3600)
        self.assertTrue(res["ok"], res)
        self.assertEqual([r["id"] for r in res["candidates"]], ["cid-old"])
        self.assertEqual(res["removed"], ["cid-old"])
        reasons = {r["id"]: r["reason"] for r in res["skipped"]}
        self.assertEqual(reasons["cid-run"], "running")
        self.assertEqual(reasons["cid-young"], "too young")
        self.assertEqual(reasons["cid-noage"], "missing/invalid created_at")
        self.assertEqual(calls[0][:3], ["docker", "ps", "-a"])
        self.assertEqual(calls[1], ["docker", "rm", "cid-old"])
        self.assertNotIn("-f", calls[1], "GC 不得用 rm -f 碰运行中的容器")
        self.assertEqual(DOCKER_ORPHAN_MAX_AGE_S, 3600)

        calls.clear()
        dry = box.prune_orphans(older_than_s=3600, dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertEqual([r["id"] for r in dry["candidates"]], ["cid-old"])
        self.assertEqual(len(calls), 1, "dry-run 不应执行 rm")
        self.assertEqual(calls[0][:2], ["docker", "ps"])

    def test_11l_prune_orphans_reports_daemon_failure(self) -> None:
        box = DockerBackend(probe=lambda _n: True, policy=SandboxPolicy())
        box._execute = lambda argv, **kwargs: {          # noqa: SLF001
            "exit_code": 1, "stdout": "",
            "stderr": "Cannot connect to the Docker daemon"}
        res = box.prune_orphans()
        self.assertFalse(res["ok"])
        self.assertTrue(res["errors"])
        self.assertIn("Cannot connect", " ".join(res["errors"]))

    @unittest.skipUnless(os.environ.get("TURING_DOCKER_GC_E2E") == "1",
                         "设置 TURING_DOCKER_GC_E2E=1 才跑真实 Docker GC 用例")
    def test_11m_real_docker_orphan_gc_keeps_running(self) -> None:
        """真实 Docker：旧 exited 标签订容器被删，带同一标签的 running 容器保留。"""
        box = DockerBackend(policy=SandboxPolicy())
        if not box.available():
            self.skipTest(f"Docker 不可用：{box.reason}")
        token = os.urandom(4).hex()
        exited_name = f"turing-gc-exit-{token}"
        running_name = f"turing-gc-run-{token}"
        now = int(time.time())
        base_labels = [
            "--label", DOCKER_SANDBOX_LABEL,
            "--label", f"{DOCKER_SANDBOX_CREATED_LABEL}={now - 7200}",
        ]
        try:
            made = subprocess.run(
                ["docker", "run", "--name", exited_name, *base_labels,
                 box.image, "python3", "-c", "pass"],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(made.returncode, 0, made.stderr)
            up = subprocess.run(
                ["docker", "run", "-d", "--name", running_name, *base_labels,
                 box.image, "python3", "-c", "__import__('time').sleep(60)"],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(up.returncode, 0, up.stderr)

            res = box.prune_orphans(older_than_s=0)
            self.assertTrue(res["ok"], res)
            gone = subprocess.run(
                ["docker", "inspect", exited_name],
                capture_output=True, text=True, timeout=10)
            self.assertNotEqual(gone.returncode, 0, "旧 exited 容器仍在")
            alive = subprocess.run(
                ["docker", "inspect", "-f", "{{.State.Running}}", running_name],
                capture_output=True, text=True, timeout=10)
            self.assertEqual(alive.returncode, 0, alive.stderr)
            self.assertEqual(alive.stdout.strip(), "true")
        finally:
            subprocess.run(
                ["docker", "rm", "-f", exited_name, running_name],
                capture_output=True, text=True, timeout=30)

    def test_11n_docker_hardening_flags_and_switches(self) -> None:
        """默认启用 cap-drop/no-new-privs/ro root/pids/user/tmpfs；可显式放宽。"""
        fake = _FakeExec()
        box = DockerBackend(probe=lambda _n: True, policy=SandboxPolicy())
        box._execute = fake                                  # noqa: SLF001
        box.run(["echo", "hi"])
        host = fake.calls[0]
        self.assertIn("--cap-drop=ALL", host)
        self.assertEqual(host[host.index("--security-opt") + 1],
                         "no-new-privileges")
        self.assertIn("--read-only", host)
        self.assertIn(f"--pids-limit={DOCKER_HARDENED_PIDS_LIMIT}", host)
        self.assertEqual(host[host.index("--user") + 1], DOCKER_HARDENED_USER)
        self.assertIn(f"/tmp:rw,noexec,nosuid,size={DOCKER_HARDENED_TMPFS_SIZE}",
                      host)
        self.assertIn(f"{os.path.abspath(os.getcwd())}:/work", host)

        ro = DockerBackend(probe=lambda _n: True, policy=SandboxPolicy(),
                           cwd_read_only=True).build_argv(["echo", "hi"])
        self.assertIn(f"{os.path.abspath(os.getcwd())}:/work:ro", ro)

        legacy = DockerBackend(probe=lambda _n: True, policy=SandboxPolicy(),
                               hardened=False).build_argv(["echo", "hi"])
        for flag in ("--cap-drop=ALL", "--read-only", "--user", "--tmpfs"):
            self.assertNotIn(flag, legacy)
        self.assertFalse(any(x.startswith("--pids-limit=") for x in legacy))
        self.assertIn(f"{os.path.abspath(os.getcwd())}:/work", legacy)

    @unittest.skipUnless(os.environ.get("TURING_DOCKER_HARDENING_E2E") == "1",
                         "设置 TURING_DOCKER_HARDENING_E2E=1 才跑真实硬化容器")
    def test_11o_real_docker_hardening_e2e(self) -> None:
        """真实 Docker：uid/cap/NNP/pids/只读根/写边界/普通命令都按预期。"""
        allowed = ("echo", "python3", "ls", "cat", "grep")
        box = DockerBackend(policy=SandboxPolicy(
            allowed_commands=allowed, timeout_ms=10000, max_output_bytes=8192))
        if not box.available():
            self.skipTest(f"Docker 不可用：{box.reason}")
        work = tempfile.mkdtemp(prefix="turing-harden-e2e-")
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        Path(work, "probe.txt").write_text("hello-from-host\n", encoding="utf-8")
        Path(work, "probe.py").write_text(textwrap.dedent('''
            import json, os, shutil

            def can_write(path):
                try:
                    with open(path, "w", encoding="utf-8") as fh:
                        fh.write("x")
                    return True
                except OSError as exc:
                    return f"{exc.errno}:{exc.strerror}"

            status = {}
            with open("/proc/self/status", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith(("CapEff:", "NoNewPrivs:")):
                        key, value = line.split(":", 1)
                        status[key] = value.strip()
            print(json.dumps({
                "uid": os.getuid(),
                "cap_eff": status.get("CapEff"),
                "no_new_privs": status.get("NoNewPrivs"),
                "pids_max": open("/sys/fs/cgroup/pids.max").read().strip(),
                "root_write": can_write("/readonly-probe"),
                "tmp_write": can_write("/tmp/tmp-probe"),
                "work_write": can_write("/work/work-probe"),
                "grep": shutil.which("grep"),
                "git": shutil.which("git"),
            }))
        '''), encoding="utf-8")

        got = box.run(["python3", "probe.py"], cwd=work)
        self.assertEqual(got["exit_code"], 0, got)
        data = json.loads(got["stdout"])
        self.assertEqual(data["uid"], 1000)
        self.assertEqual(data["cap_eff"], "0000000000000000")
        self.assertEqual(data["no_new_privs"], "1")
        self.assertEqual(data["pids_max"], str(DOCKER_HARDENED_PIDS_LIMIT))
        self.assertNotEqual(data["root_write"], True)
        self.assertIn("Read-only", str(data["root_write"]))
        self.assertTrue(data["tmp_write"])
        self.assertTrue(data["work_write"])
        self.assertTrue(data["grep"])

        for argv, want in (
            (["echo", "ok"], "ok\n"),
            (["python3", "-c", "print(1)"], "1\n"),
            (["cat", "probe.txt"], "hello-from-host\n"),
            (["grep", "hello", "probe.txt"], "hello-from-host\n"),
        ):
            with self.subTest(argv=argv):
                got = box.run(argv, cwd=work)
                self.assertEqual(got["exit_code"], 0, got)
                self.assertEqual(got["stdout"], want)
        got = box.run(["ls", "-1", "/usr/bin"], cwd=work)
        self.assertEqual(got["exit_code"], 0, got)


# ══════════════════════════════════════════════════════════════
# 12-13：NsjailBackend
# ══════════════════════════════════════════════════════════════
class TestNsjailBackend(unittest.TestCase):
    def test_12_available_false_without_binary(self) -> None:
        box = NsjailBackend(which=lambda _name: None, policy=SandboxPolicy(),
                            search_path="")     # 关掉 BASE_ENV 那一层：宿主机
                                                # 上装了 nsjail 也不能影响结论
        self.assertFalse(box.available())
        self.assertIn("not found in PATH", box.reason)
        self.assertEqual(box.strength, "kernel")

    def test_12b_available_true_when_path_and_probe_ok(self) -> None:
        """PATH 有 nsjail 且最小真实探针成功 → available True。"""
        fake = _FakeExec(stdout="ok\n")
        box = NsjailBackend(which=lambda _name: "/usr/local/bin/nsjail",
                            policy=SandboxPolicy(), search_path="")
        box._execute = fake                                  # noqa: SLF001
        self.assertTrue(box.available())
        self.assertIn("found in PATH + probe ok", box.reason)
        self.assertEqual(len(fake.calls), 1)
        probe = fake.calls[0]
        self.assertEqual(probe[0], "/usr/local/bin/nsjail")
        self.assertIn("--disable_proc", probe)
        self.assertIn("--iface_no_lo", probe)
        self.assertIn("--time_limit", probe)
        self.assertEqual(probe[-1], "ok")
        self.assertEqual(probe[-3], "--")
        self.assertTrue(probe[-2].endswith("/echo"))

    def test_12c_available_false_when_probe_fails(self) -> None:
        """PATH 有 nsjail 但权限探针非 0 → false，reason 带退出码与 stderr 首行。"""
        fake = _FakeExec(exit_code=255, stderr="userns disabled\nstack\n")
        box = NsjailBackend(which=lambda _name: "/usr/local/bin/nsjail",
                            policy=SandboxPolicy(), search_path="")
        box._execute = fake                                  # noqa: SLF001
        self.assertFalse(box.available())
        self.assertIn("probe failed: exit 255", box.reason)
        self.assertIn("userns disabled", box.reason)
        self.assertNotIn("stack", box.reason)

    def test_12d_available_false_when_probe_stdout_missing_ok(self) -> None:
        """探针 exit 0 但 stdout 没有 ok → false，不把空输出当成功。"""
        fake = _FakeExec(exit_code=0, stdout="")
        box = NsjailBackend(which=lambda _name: "/usr/local/bin/nsjail",
                            policy=SandboxPolicy(), search_path="")
        box._execute = fake                                  # noqa: SLF001
        self.assertFalse(box.available())
        self.assertIn("probe failed", box.reason)
        self.assertIn("stdout missing 'ok'", box.reason)

    def test_12e_available_false_when_probe_times_out(self) -> None:
        """探针卡住 → false，reason 写明 3s 超时，不冒充可用。"""
        def _hang(argv, **kwargs):
            raise SandboxTimeout("timeout", argv=argv)

        box = NsjailBackend(which=lambda _name: "/usr/local/bin/nsjail",
                            policy=SandboxPolicy(), search_path="")
        box._execute = _hang                                 # noqa: SLF001
        self.assertFalse(box.available())
        self.assertIn("probe failed: timeout after 3000ms", box.reason)

    def test_12f_probe_is_cached(self) -> None:
        """同一个实例只探一次；reset() 后才允许重探。"""
        fake = _FakeExec(stdout="ok\n")
        box = NsjailBackend(which=lambda _name: "/usr/local/bin/nsjail",
                            policy=SandboxPolicy(), search_path="")
        box._execute = fake                                  # noqa: SLF001
        self.assertTrue(box.available())
        self.assertTrue(box.available())
        self.assertEqual(len(fake.calls), 1)
        box.reset()
        self.assertTrue(box.available())
        self.assertEqual(len(fake.calls), 2)

    def test_12g_probe_override_takes_precedence(self) -> None:
        """self.probe 显式覆盖仍然优先，不触碰 PATH / 真实探针。"""
        def _boom(*args, **kwargs):
            raise AssertionError("probe= 覆盖时不该执行真实探针")

        box = NsjailBackend(probe=lambda _name: True,
                            which=_boom, policy=SandboxPolicy(),
                            search_path="")
        box._execute = _boom                                 # noqa: SLF001
        self.assertTrue(box.available())
        self.assertEqual(box.reason, "probe says yes")

    @unittest.skipUnless(os.name == "posix",
                         "nsjail 最小挂载集合在 Windows 上不存在")
    def test_13_run_argv_has_kernel_flags(self) -> None:
        """run 的 argv 含 --time_limit 与 --disable_proc，命令在 `--` 之后。"""
        fake = _FakeExec(stdout="jailed\n")
        box = NsjailBackend(probe=lambda _n: True,
                            policy=SandboxPolicy(timeout_ms=2000, max_memory_mb=128,
                                                 max_cpu_seconds=3))
        box._execute = fake                                  # noqa: SLF001

        got = box.run(["echo", "hi"])
        self.assertEqual(got["stdout"], "jailed\n")
        self.assertEqual(got["backend"], "nsjail")
        self.assertEqual(got["strength"], "kernel")
        host = fake.calls[0]
        self.assertEqual(host[0], "nsjail")
        self.assertIn("--disable_proc", host)
        self.assertIn("--iface_no_lo", host)
        self.assertIn("--time_limit", host)
        self.assertEqual(host[host.index("--time_limit") + 1], "2")   # 2000ms → 2s
        self.assertEqual(host[host.index("--rlimit_as") + 1], "128")
        self.assertEqual(host[host.index("--rlimit_cpu") + 1], "3")
        # **`--` 之后必须是绝对路径**：nsjail 走 `execve`，不做 PATH 查找；
        # 而 `guard_argv()` 白名单比对的是裸名。两条约束叠加后，裸名跑一次
        # 就是 `execve('echo') failed`。早先这里断言的是裸名 —— 只在装了
        # nsjail 的机器上才会发现它其实跑不起来。
        # **不挂宿主根 `/`**：绑 `/` 会把 /proc 与 /sys 一起带回来，
        # `--disable_proc` / `--iface_no_lo` 的承诺当场作废（243 实测：
        # `ls /sys/class/net` 能看到宿主全部网卡）。只挂可执行文件所在目录。
        binds = [host[i + 1] for i, tok in enumerate(host) if tok == "-R"]
        self.assertTrue(binds, "必须挂载可执行文件所在目录，否则 execve 找不到命令")
        self.assertNotIn("/", binds, "不能整根挂载：会把 /proc、/sys 一起带回来")
        self.assertIn("/usr", binds)
        self.assertEqual(host[-3], "--")
        self.assertTrue(host[-2].endswith("/echo"), f"应为绝对路径：{host[-2]!r}")
        self.assertEqual(host[-1], "hi")
        self.assertEqual(got["argv"], ["echo", "hi"])

    def test_13b_time_limit_rounds_up(self) -> None:
        """1.2s 不能被砍成 1s（可能把正常执行提前杀死）。"""
        box = NsjailBackend(policy=SandboxPolicy(timeout_ms=1200))
        host = box.build_argv(["echo", "x"])
        self.assertEqual(host[host.index("--time_limit") + 1], "2")

    def test_13c_seccomp_policy_in_probe_and_run_argv(self) -> None:
        """默认 seccomp 策略必须同时进入 available() 探针与 run argv。"""
        fake = _FakeExec(stdout="ok\n")
        box = NsjailBackend(which=lambda _name: "/usr/local/bin/nsjail",
                            policy=SandboxPolicy(), search_path="")
        box._execute = fake                                  # noqa: SLF001
        self.assertTrue(box.available())
        probe = fake.calls[0]
        self.assertIn("--seccomp_string", probe)
        self.assertEqual(probe[probe.index("--seccomp_string") + 1],
                         NSJAIL_SECCOMP_POLICY)
        self.assertIn("ptrace", NSJAIL_SECCOMP_POLICY)
        self.assertIn("DEFAULT ALLOW", NSJAIL_SECCOMP_POLICY)

        run_fake = _FakeExec(stdout="hi\n")
        box._execute = run_fake                              # noqa: SLF001
        box.run(["echo", "hi"])
        host = run_fake.calls[0]
        self.assertIn("--seccomp_string", host)
        self.assertEqual(host[host.index("--seccomp_string") + 1],
                         NSJAIL_SECCOMP_POLICY)

    def test_13d_seccomp_policy_can_be_disabled(self) -> None:
        box = NsjailBackend(policy=SandboxPolicy(), seccomp_policy=None)
        host = box.build_argv(["echo", "x"])
        self.assertNotIn("--seccomp_string", host)

    def test_13e_seccomp_policy_rejected_makes_unavailable(self) -> None:
        """Kafel 编译拒绝策略 → available false，reason 保留原始错误首行。"""
        fake = _FakeExec(
            exit_code=255,
            stderr="Could not compile policy: 1:9: syntax error, unexpected IDENTIFIER\n",
        )
        box = NsjailBackend(which=lambda _name: "/usr/local/bin/nsjail",
                            policy=SandboxPolicy(), search_path="",
                            seccomp_policy="DEFAULT BOGUS")
        box._execute = fake                                  # noqa: SLF001
        self.assertFalse(box.available())
        self.assertIn("probe failed: exit 255", box.reason)
        self.assertIn("Could not compile policy", box.reason)
        probe = fake.calls[0]
        self.assertEqual(probe[probe.index("--seccomp_string") + 1],
                         "DEFAULT BOGUS")

    @unittest.skipUnless(os.environ.get("TURING_NSJAIL_SECCOMP_E2E") == "1",
                         "设置 TURING_NSJAIL_SECCOMP_E2E=1 才跑真实 nsjail seccomp")
    def test_13f_real_nsjail_seccomp_e2e(self) -> None:
        """WSL2 真跑：默认命令不误杀、PR_GET_SECCOMP=2、ptrace 被 ERRNO(1) 拦。"""
        allowed = ("echo", "ls", "cat", "python3", "grep", "git")
        box = NsjailBackend(policy=SandboxPolicy(
            allowed_commands=allowed, timeout_ms=10000, max_output_bytes=4096))
        if not box.available():
            self.skipTest(f"nsjail 不可用：{box.reason}")

        for argv, want_out in (
            (["echo", "ok"], "ok\n"),
            (["python3", "-c", "print(1)"], "1\n"),
        ):
            with self.subTest(argv=argv):
                got = box.run(argv)
                self.assertEqual(got["exit_code"], 0, got)
                self.assertEqual(got["stdout"], want_out)

        for argv in (
            ["ls", "-1", "/usr/bin"],
            ["cat", "/usr/lib/os-release"],
            ["grep", "--version"],
            ["git", "--version"],
        ):
            with self.subTest(argv=argv):
                got = box.run(argv)
                self.assertEqual(got["exit_code"], 0, got)

        code = ("exec('import ctypes\\n"
                "libc = ctypes.CDLL(None, use_errno=True)\\n"
                "print(libc.prctl(21, 0, 0, 0, 0), libc.prctl(39, 0, 0, 0, 0))')")
        got = box.run(["python3", "-c", code])
        self.assertEqual(got["exit_code"], 0, got)
        self.assertEqual(got["stdout"].strip(), "2 1")

        code = ("exec('import ctypes\\n"
                "libc = ctypes.CDLL(None, use_errno=True)\\n"
                "ctypes.set_errno(0)\\n"
                "print(libc.ptrace(0, 0, 0, 0), ctypes.get_errno())')")
        got = box.run(["python3", "-c", code])
        self.assertEqual(got["exit_code"], 0, got)
        self.assertEqual(got["stdout"].strip(), "-1 1")

        bad = NsjailBackend(policy=SandboxPolicy(allowed_commands=("echo",)),
                            seccomp_policy="DEFAULT BOGUS")
        self.assertFalse(bad.available())
        self.assertIn("probe failed", bad.reason)
        self.assertIn("Could not compile policy", bad.reason)

    def test_13g_strict_seccomp_profile_is_opt_in(self) -> None:
        """严格 allowlist 是显式选项；默认策略保持不变，探针/run 同用所选策略。"""
        self.assertEqual(NsjailBackend(policy=SandboxPolicy()).seccomp_policy,
                         NSJAIL_SECCOMP_POLICY)
        self.assertNotEqual(NSJAIL_SECCOMP_POLICY, NSJAIL_STRICT_SECCOMP_POLICY)
        self.assertNotIn("DEFAULT ALLOW", NSJAIL_STRICT_SECCOMP_POLICY)
        self.assertIn("DEFAULT ERRNO(1)", NSJAIL_STRICT_SECCOMP_POLICY)
        self.assertIn("clone3", NSJAIL_STRICT_SECCOMP_POLICY)

        fake = _FakeExec(stdout="ok\n")
        box = NsjailBackend(which=lambda _name: "/usr/local/bin/nsjail",
                            policy=SandboxPolicy(), search_path="",
                            seccomp_policy=NSJAIL_STRICT_SECCOMP_POLICY)
        box._execute = fake                                  # noqa: SLF001
        self.assertTrue(box.available())
        probe = fake.calls[0]
        self.assertEqual(probe[probe.index("--seccomp_string") + 1],
                         NSJAIL_STRICT_SECCOMP_POLICY)

        run_fake = _FakeExec(stdout="ok\n")
        box._execute = run_fake                              # noqa: SLF001
        box.run(["echo", "ok"])
        host = run_fake.calls[0]
        self.assertEqual(host[host.index("--seccomp_string") + 1],
                         NSJAIL_STRICT_SECCOMP_POLICY)

    @unittest.skipUnless(os.environ.get("TURING_NSJAIL_STRICT_SECCOMP_E2E") == "1",
                         "设置 TURING_NSJAIL_STRICT_SECCOMP_E2E=1 才跑严格 allowlist")
    def test_13h_real_nsjail_strict_seccomp_e2e(self) -> None:
        """WSL2 真跑：strict allowlist 覆盖六条命令，dangerous syscalls 仍被拦。"""
        allowed = ("echo", "ls", "cat", "python3", "grep", "git")
        box = NsjailBackend(
            policy=SandboxPolicy(allowed_commands=allowed, timeout_ms=10000,
                                 max_output_bytes=4096),
            seccomp_policy=NSJAIL_STRICT_SECCOMP_POLICY)
        if not box.available():
            self.skipTest(f"strict nsjail 不可用：{box.reason}")

        for argv, want_out in (
            (["echo", "ok"], "ok\n"),
            (["python3", "-c", "print(1)"], "1\n"),
        ):
            with self.subTest(argv=argv):
                got = box.run(argv)
                self.assertEqual(got["exit_code"], 0, got)
                self.assertEqual(got["stdout"], want_out)

        for argv in (
            ["ls", "-1", "/usr/bin"],
            ["cat", "/usr/lib/os-release"],
            ["grep", "--version"],
            ["git", "--version"],
        ):
            with self.subTest(argv=argv):
                got = box.run(argv)
                self.assertEqual(got["exit_code"], 0, got)

        code = ("exec('import ctypes\\n"
                "libc = ctypes.CDLL(None, use_errno=True)\\n"
                "print(libc.prctl(21, 0, 0, 0, 0), libc.prctl(39, 0, 0, 0, 0))\\n"
                "ctypes.set_errno(0)\\n"
                "print(libc.ptrace(0, 0, 0, 0), ctypes.get_errno())\\n"
                "ctypes.set_errno(0)\\n"
                "print(libc.unshare(0x10000000), ctypes.get_errno())')")
        got = box.run(["python3", "-c", code])
        self.assertEqual(got["exit_code"], 0, got)
        self.assertEqual(got["stdout"].strip(), "2 1\n-1 1\n-1 1")

    def test_13i_default_policy_adds_x32_rules_only_on_x86_64(self) -> None:
        """默认 denylist 在 x86_64 上补 x32 对应编号；aarch64 不加 x32 规则。"""
        x86 = _nsjail_seccomp_policy("x86_64")
        arm = _nsjail_seccomp_policy("aarch64")
        for number in ("0x400000a5", "0x40000110", "0x40000209"):
            self.assertIn(f"SYSCALL[{number}]", x86)
        self.assertIn("SYSCALL[0x40000038](xflags)", x86)
        self.assertIn("SYSCALL[0x400001b3]", x86)
        self.assertNotIn("SYSCALL[", arm)
        self.assertIn("DEFAULT ALLOW", x86)
        self.assertIn("ptrace", arm)
        self.assertEqual(NSJAIL_SECCOMP_POLICY, _nsjail_seccomp_policy())

    @unittest.skipUnless(os.environ.get("TURING_NSJAIL_X32_E2E") == "1",
                         "设置 TURING_NSJAIL_X32_E2E=1 才跑真实 x32 ABI 用例")
    def test_13j_real_nsjail_x32_e2e(self) -> None:
        """WSL2 真跑：x32 getpid 可用；x32 unshare/ptrace 被默认策略拦住。"""
        box = NsjailBackend(policy=SandboxPolicy(
            allowed_commands=("python3",), timeout_ms=10000))
        if not box.available():
            self.skipTest(f"nsjail 不可用：{box.reason}")
        code = ("exec('import ctypes, os\\n"
                "libc = ctypes.CDLL(None, use_errno=True)\\n"
                "ctypes.set_errno(0)\\n"
                "r = libc.syscall(0x40000027)\\n"
                "print(\"getpid\", r, os.getpid(), ctypes.get_errno())\\n"
                "ctypes.set_errno(0)\\n"
                "r = libc.syscall(0x40000110, 0x10000000)\\n"
                "print(\"unshare\", r, ctypes.get_errno())\\n"
                "ctypes.set_errno(0)\\n"
                "r = libc.syscall(0x40000209, 0, 0, 0, 0)\\n"
                "print(\"ptrace\", r, ctypes.get_errno())')")
        got = box.run(["python3", "-c", code])
        self.assertEqual(got["exit_code"], 0, got)
        lines = got["stdout"].strip().splitlines()
        self.assertEqual(len(lines), 3, got["stdout"])
        parts = lines[0].split()
        if len(parts) >= 2 and parts[1] == "-1":
            self.skipTest(f"kernel 未启用 x32 ABI：{lines[0]}")
        self.assertEqual(parts[1], parts[2])
        self.assertEqual(parts[3], "0")
        self.assertEqual(lines[1].strip(), "unshare -1 1")
        self.assertEqual(lines[2].strip(), "ptrace -1 1")

    def test_13k_nsjail_cwd_bind_is_readonly_by_default(self) -> None:
        """cwd 必须显式 bind；默认 -R 只读，cwd_read_only=False 用 -B。"""
        work = tempfile.mkdtemp(prefix="turing-cwd-mock-")
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        target = os.path.abspath(work)

        ro = NsjailBackend(policy=SandboxPolicy()).build_argv(
            ["cat", "x"], cwd=work)
        binds = [(ro[i], ro[i + 1]) for i in range(len(ro) - 1)
                 if ro[i] in ("-R", "-B")]
        self.assertIn(("-R", target), binds)
        self.assertEqual(ro[ro.index("--cwd") + 1], target)

        rw = NsjailBackend(policy=SandboxPolicy(), cwd_read_only=False
                           ).build_argv(["cat", "x"], cwd=work)
        binds2 = [(rw[i], rw[i + 1]) for i in range(len(rw) - 1)
                  if rw[i] in ("-R", "-B")]
        self.assertIn(("-B", target), binds2)

    @unittest.skipUnless(os.environ.get("TURING_NSJAIL_CWD_E2E") == "1",
                         "设置 TURING_NSJAIL_CWD_E2E=1 才跑真实 nsjail cwd")
    def test_13l_real_nsjail_cwd_e2e(self) -> None:
        """WSL2 真跑：只读 cwd 可读不可写；cwd_read_only=False 可写。"""
        work = tempfile.mkdtemp(prefix="turing-nsjail-cwd-")
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        Path(work, "probe.txt").write_text("cwd-read-ok\n", encoding="utf-8")
        policy = SandboxPolicy(allowed_commands=("cat", "python3"),
                               timeout_ms=10000)
        ro = NsjailBackend(policy=policy)
        if not ro.available():
            self.skipTest(f"nsjail 不可用：{ro.reason}")

        got = ro.run(["cat", "probe.txt"], cwd=work)
        self.assertEqual(got["exit_code"], 0, got)
        self.assertEqual(got["stdout"], "cwd-read-ok\n")

        code = "open('cwd-out.txt','w').write('x')"
        got = ro.run(["python3", "-c", code], cwd=work)
        self.assertNotEqual(got["exit_code"], 0, got)
        self.assertIn("Read-only", got["stderr"])

        rw = NsjailBackend(policy=policy, cwd_read_only=False)
        if not rw.available():
            self.skipTest(f"nsjail 不可用：{rw.reason}")
        got = rw.run(["python3", "-c", code], cwd=work)
        self.assertEqual(got["exit_code"], 0, got)
        self.assertEqual(Path(work, "cwd-out.txt").read_text(encoding="utf-8"), "x")


# ══════════════════════════════════════════════════════════════
# 14：NullBackend
# ══════════════════════════════════════════════════════════════
class TestNullBackend(unittest.TestCase):
    def test_14_always_refuses(self) -> None:
        box = NullBackend(policy=SandboxPolicy())
        self.assertFalse(box.available())
        self.assertEqual(box.strength, "none")
        self.assertTrue(box.reason)
        with self.assertRaises(SandboxUnavailable):
            box.run(["echo", "hi"])
        # 连形状错误也优先给「不可用」，不冒充成执行错误
        with self.assertRaises(SandboxUnavailable):
            box.run([])


# ══════════════════════════════════════════════════════════════
# 15-17 / 21：BackendSelector
# ══════════════════════════════════════════════════════════════
class TestBackendSelector(unittest.TestCase):
    def test_15_picks_first_available_in_prefer_order(self) -> None:
        """只有 docker 可用 → 选 docker（即使 subprocess 也可用）。"""
        sel = BackendSelector(prefer=("nsjail", "docker", "subprocess"),
                              probe=lambda name: name == "docker")
        self.assertEqual(sel.pick().name, "docker")
        self.assertEqual(sel.pick().strength, "container")

        sel2 = BackendSelector(prefer=("nsjail", "docker", "subprocess"),
                               probe=lambda name: name in ("nsjail", "docker"))
        self.assertEqual(sel2.pick().name, "nsjail")

    def test_15b_falls_through_to_subprocess(self) -> None:
        """强隔离都缺失 → 降级到 subprocess（strength 如实是 process）。"""
        sel = BackendSelector(prefer=("nsjail", "docker", "subprocess"),
                              probe=lambda name: name == "subprocess")
        picked = sel.pick()
        self.assertEqual(picked.name, "subprocess")
        self.assertEqual(picked.strength, "process")

    def test_16_all_unavailable_returns_null(self) -> None:
        sel = BackendSelector(probe=lambda _name: False)
        picked = sel.pick()
        self.assertIsInstance(picked, NullBackend)
        self.assertEqual(picked.name, "null")
        with self.assertRaises(SandboxUnavailable):
            picked.run(["echo", "hi"])

    def test_16b_unknown_backend_name_ignored_but_reported(self) -> None:
        """配置里写错的后端名（如 gvisor）不能静默消失。"""
        sel = BackendSelector(prefer=("gvisor", "subprocess"),
                              probe=lambda name: name == "subprocess")
        self.assertEqual(sel.pick().name, "subprocess")
        rows = sel.report()
        self.assertEqual(rows[0]["name"], "gvisor")
        self.assertFalse(rows[0]["available"])
        self.assertEqual(rows[0]["strength"], "unknown")
        self.assertIn("unknown backend name", rows[0]["reason"])

    def test_17_report_explains_every_backend(self) -> None:
        """report 每个后端都要有可读 reason（不能只给 False）。"""
        sel = BackendSelector(prefer=("nsjail", "docker", "subprocess"),
                              probe=lambda name: name == "subprocess")
        rows = sel.report()
        self.assertEqual([r["name"] for r in rows], ["nsjail", "docker", "subprocess"])
        for row in rows:
            self.assertIn("name", row)
            self.assertIn("strength", row)
            self.assertIn("available", row)
            self.assertTrue(row["reason"], f"{row['name']} 缺少 reason")
        self.assertEqual(rows[0]["reason"], "probe says no")
        self.assertFalse(rows[0]["available"])
        self.assertEqual(rows[2]["strength"], "process")
        self.assertTrue(rows[2]["available"])

    def test_17b_report_reasons_without_probe(self) -> None:
        """无 probe 时理由来自真实探测：which 失败 / docker info 失败。"""
        sel = BackendSelector(prefer=("nsjail", "docker"))
        rows = sel.report(refresh=True)
        # 装了 nsjail 的机器上它应当是 available=True —— 断言只在"没装"时成立，
        # 否则这条用例会变成"宿主机装了什么"的镜像（243 上装了 nsjail 就红）。
        if not rows[0]["available"]:
            self.assertTrue(
                rows[0]["reason"] == "not found in PATH"
                or rows[0]["reason"].startswith("probe failed"),
                f"未预期的理由：{rows[0]['reason']!r}")
        else:
            self.assertIn("found in PATH + probe ok", rows[0]["reason"])
        docker_row = rows[1]
        if not docker_row["available"]:      # 三种真实分支都要有可读理由
            self.assertTrue(
                docker_row["reason"].startswith("docker info failed")
                or docker_row["reason"] == "not found in PATH"
                or docker_row["reason"].startswith("daemon ok but image"),
                f"未预期的理由：{docker_row['reason']!r}")

    def test_17c_strength_rank_is_monotonic(self) -> None:
        self.assertLess(strength_rank("none"), strength_rank("process"))
        self.assertLess(strength_rank("process"), strength_rank("container"))
        self.assertLess(strength_rank("container"), strength_rank("kernel"))
        self.assertEqual(strength_rank("garbage"), 0)     # 拼错按最弱处理
        self.assertEqual(list(STRENGTH_RANK), ["none", "process", "container", "kernel"])
        self.assertEqual(DEFAULT_PREFER, ("nsjail", "docker", "subprocess"))

    def test_21_pick_is_deterministic(self) -> None:
        """同 prefer 两次构造 + 多次 pick，结果与 report 完全一致。"""
        sel = BackendSelector(prefer=("nsjail", "docker", "subprocess"),
                              probe=lambda name: name == "docker")
        first, second = sel.pick(), sel.pick()
        self.assertEqual((first.name, first.strength), (second.name, second.strength))
        self.assertIs(first, second)          # 缓存实例：不会两次之间改主意

        other = BackendSelector(prefer=("nsjail", "docker", "subprocess"),
                                probe=lambda name: name == "docker")
        self.assertEqual(sel.pick().name, other.pick().name)
        self.assertEqual(sel.report(), sel.report())
        self.assertEqual(sel.report(), other.report())


# ══════════════════════════════════════════════════════════════
# 18-20：require_backend 的 fail-closed
# ══════════════════════════════════════════════════════════════
class TestRequireBackend(unittest.TestCase):
    def test_18_container_required_but_only_subprocess_refuses(self) -> None:
        """require_backend="container" + 只有 subprocess → 拒绝执行（不是降级）。"""
        fake = _FakeExec()
        box = SubprocessBackend(policy=SandboxPolicy())
        box._execute = fake                                  # noqa: SLF001
        policy = SandboxPolicy(require_backend="container")

        with self.assertRaises(SandboxStrengthUnmet) as ctx:
            run_guarded(box, ["echo", "hi"], policy=policy)
        message = str(ctx.exception)
        self.assertIn("container", message)
        self.assertIn("process", message)
        self.assertIn("fail-closed", message)
        # 关键：命令**一次都没执行**（fail-closed 而不是 fail-then-warn）
        self.assertEqual(fake.calls, [])

    def test_18b_kernel_required_message_names_both_levels(self) -> None:
        """「要求 kernel 级，实际 subprocess 级」必须出现在错误信息里。"""
        box = SubprocessBackend(policy=SandboxPolicy())
        box._execute = _FakeExec()                           # noqa: SLF001
        with self.assertRaises(SandboxStrengthUnmet) as ctx:
            run_guarded(box, ["echo", "hi"],
                        policy=SandboxPolicy(require_backend="kernel"))
        message = str(ctx.exception)
        self.assertIn("kernel", message)
        self.assertIn("subprocess", message)
        self.assertIn("process 级", message)

    def test_18c_selector_pick_or_refuse(self) -> None:
        """选择器侧入口：pick_or_refuse 在强度不足时同样拒绝。"""
        sel = BackendSelector(prefer=("nsjail", "docker", "subprocess"),
                              probe=lambda name: name == "subprocess")
        with self.assertRaises(SandboxStrengthUnmet):
            sel.pick_or_refuse(SandboxPolicy(require_backend="container"))
        picked = sel.pick_or_refuse(SandboxPolicy(require_backend="process"))
        self.assertEqual(picked.name, "subprocess")

    def test_18d_unavailable_backend_refused_before_strength(self) -> None:
        """不可用后端在强度校验之前就被拒（理由更准确）。"""
        box = NullBackend(policy=SandboxPolicy())
        with self.assertRaises(SandboxUnavailable) as ctx:
            run_guarded(box, ["echo", "hi"], policy=SandboxPolicy())
        self.assertNotIsInstance(ctx.exception, SandboxStrengthUnmet)
        self.assertIn("null", str(ctx.exception))

    @unittest.skipUnless(os.name == "posix",
                         "require_backend 用例使用 POSIX echo 命令")
    def test_19_process_required_passes(self) -> None:
        """require_backend="process" 且 subprocess 可用 → 正常执行。"""
        got = run_guarded(SubprocessBackend(policy=SandboxPolicy()), ["echo", "go"],
                          policy=SandboxPolicy(require_backend="process"))
        self.assertEqual(got["exit_code"], 0)
        self.assertEqual(got["stdout"], "go\n")
        self.assertEqual(got["strength"], "process")

    def test_19b_none_required_passes_on_null_strength_backend(self) -> None:
        self.assertIsNone(assert_strength(_StubBackend(), SandboxPolicy(require_backend="none")))

    def test_20_empty_require_backend_skips_strength_check(self) -> None:
        """require_backend="" → 完全不检查强度（弱后端也能放行）。"""
        stub = _StubBackend()
        self.assertIsNone(assert_strength(stub, SandboxPolicy()))
        got = run_guarded(stub, ["echo", "hi"], policy=SandboxPolicy())
        self.assertEqual(got["backend"], "stub")
        self.assertEqual(stub.calls, [["echo", "hi"]])
        # 同一后端一旦要求 process 级就被拒，说明差别只来自策略
        with self.assertRaises(SandboxStrengthUnmet):
            assert_strength(stub, SandboxPolicy(require_backend="process"))

    def test_20b_unknown_requirement_is_value_error(self) -> None:
        with self.assertRaises(ValueError):
            assert_strength(SubprocessBackend(policy=SandboxPolicy()),
                            SandboxPolicy(require_backend="gvisor"))

    def test_20c_run_guarded_gates_argv_before_execution(self) -> None:
        """闸门顺序：形状/白名单先于执行，一条非法命令不产生任何进程。"""
        fake = _FakeExec()
        box = SubprocessBackend(policy=SandboxPolicy())
        box._execute = fake                                  # noqa: SLF001
        with self.assertRaises(PermissionError):
            run_guarded(box, ["echo", "; id"], policy=SandboxPolicy())
        with self.assertRaises(ValueError):
            run_guarded(box, [], policy=SandboxPolicy())
        self.assertEqual(fake.calls, [])

    def test_20d_run_guarded_applies_policy_at_execution_time(self) -> None:
        """执行时用的策略 = 闸门用的策略（不留「按 A 放行、按 B 执行」的双标）。"""
        box = SubprocessBackend(policy=SandboxPolicy(max_output_bytes=8192))
        box._execute = _FakeExec(stdout="y" * 400)           # noqa: SLF001
        got = run_guarded(box, ["echo", "hi"],
                          policy=SandboxPolicy(max_output_bytes=32))
        self.assertTrue(got["truncated"])
        self.assertLessEqual(len(got["stdout"].encode("utf-8")), 32)
        # 结束后恢复原策略，不污染后端实例
        self.assertEqual(box.policy.max_output_bytes, 8192)


# ══════════════════════════════════════════════════════════════
# 22：guard_argv 与 plane/sandbox_tool.py 口径一致（16 条对照语料）
# ══════════════════════════════════════════════════════════════
class TestGuardParity(unittest.TestCase):
    #: 16 条对照语料（形状均为 list[str]，类型错误另由 test_04 锁定）
    CORPUS: tuple[list[str], ...] = (
        ["echo", "hi"],
        ["ls", "-1", "."],
        ["python3", "-c", "print(1)"],
        [],
        ["rm", "-rf", "/"],
        ["whoami"],
        ["/bin/echo", "x"],
        ["echo", "; id"],
        ["echo", "a|b"],
        ["echo", "a&b"],
        ["echo", "$HOME"],
        ["echo", "`id`"],
        ["echo", "a>b"],
        ["echo", "a<b"],
        ["echo", "a\nb"],
        ["echo", "a\rb"],
    )

    def test_22_guard_argv_parity(self) -> None:
        """16 条语料逐条断言：guard_argv 与 HandlerSandbox.gate 结论相同。"""
        self.assertEqual(len(self.CORPUS), 16, "对照语料必须是 16 条")

        allow = list(DEFAULT_ALLOWED_COMMANDS)
        policy = SandboxPolicy(allowed_commands=tuple(allow))
        mine_box = HandlerSandbox(allowlist=allow, timeout_ms=2000)

        def verdict(call) -> str | None:
            try:
                call()
            except Exception as exc:          # noqa: BLE001 — 比对的就是异常类型
                return type(exc).__name__
            return None

        for argv in self.CORPUS:
            with self.subTest(argv=argv):
                theirs = verdict(lambda a=argv: mine_box.gate(a))
                ours = verdict(lambda a=argv: guard_argv(a, policy))
                self.assertEqual(ours, theirs,
                                 f"{argv!r}: ours={ours} theirs={theirs}")

    def test_22b_metachar_set_matches_w3_definition(self) -> None:
        """元字符集合必须与 plane/tool.py 的定义完全一致（防止悄悄放宽）。"""
        from plane.tool import SubprocessSandbox
        self.assertEqual(SHELL_META, SubprocessSandbox.SHELL_META)


if __name__ == "__main__":
    unittest.main(verbosity=2)
