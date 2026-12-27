"""plane/sandbox_backends.py — 执行隔离后端 SPI（W27）。

问题
----
`plane/tool.py` 的 `SubprocessSandbox` 只有「subprocess + 命令白名单 + 元字符黑名单」。
它能挡手滑，**挡不住逃逸**：子进程和 agent 同 uid、同文件系统、同网络命名空间，
一个 `python3 -c "..."` 就能读 `~/.ssh`、打到内网、写任意文件。
企业环境要的是 docker / nsjail / gVisor，但原实现**没有任何后端抽象** ——
升级隔离只能改工具实现，等于没有升级路径。

本模块把「隔离强度」提升为**一等能力**：后端自报 `strength`，自报 `available()`，
上层据此选择或降级。核心反对的故障模式是 **「配置了却没生效」**：

    policy.require_backend = "kernel"   # 写了，但环境里没 nsjail
    → 旧行为：静默退回 subprocess，照样执行（最危险）
    → 本模块：`SandboxStrengthUnmet` 直接拒绝（fail-closed）

契约（`contracts.SandboxBackend`）
----------------------------------
    每个后端：`name` / `strength` / `available()` / `run(argv, *, cwd, timeout_ms, env)`
    run 返回：{"exit_code","stdout","stderr","duration_ms","argv","backend","strength","truncated"}

四个后端
--------
======================  ============  ==============================================
后端                     strength      一句话
======================  ============  ==============================================
`SubprocessBackend`     process       同机子进程；`shell=False` + 白名单 + 元字符 +
                                     rlimit（CPU/内存）。能挡手滑，挡不住逃逸。
`DockerBackend`         container     `docker run --rm --network=none --memory --cpus`；
                                     可用性 = which(docker) + `docker info` 退出 0。
`NsjailBackend`         kernel        `nsjail --disable_proc --iface_no_lo --time_limit`；
                                     可用性 = which(nsjail) + 最小真实探针（echo ok）。
`NullBackend`           none          永远不可用，run 必抛 `SandboxUnavailable`。
                                     用于「要求强隔离但环境不具备」时**明确失败**。
======================  ============  ==============================================

为什么 `NullBackend` 是一个后端而不是「None」
--------------------------------------------
让「拒绝执行」也走同一个接口：`selector.pick()` 永远返回一个后端对象，
调用方不需要写 `if backend is None` 分支，也就不会出现「忘了判空所以裸跑」。
拒绝是一个**可观测的决策**，不是一个空指针。

两道闸门
--------
1. `guard_argv(argv, policy)`：形状 + 白名单 + 元字符。判定口径与
   `plane/sandbox_tool.py::HandlerSandbox.gate` **逐条一致**（同一个 16 条语料对照，
   见 `tests/test_sandbox_backends.py::test_22_guard_argv_parity`）。
   两处实现是刻意的冗余：沙箱被绕过时，另一处仍然拦得住。
2. `assert_strength(backend, policy)`：`policy.require_backend` 非空时按强度等级
   单调比较，不够就抛 `SandboxStrengthUnmet`。

`run_guarded()` 把两道闸门 + 可用性检查 + 执行串起来，是给调用方的唯一入口。

诚实声明（本机 macOS 的事实）
-----------------------------
* `RLIMIT_AS` / `RLIMIT_DATA` 在 Darwin 上被内核拒绝
  （`ValueError: current limit exceeds maximum limit`）。实现里是 best-effort：
  设不上就跳过，不让一条尽力项打死整个执行。`enforceable_rlimits()` 可以在
  运行时查询**真实生效**的限制项 —— 别信配置，信探测。
* `DockerBackend` 超时后不再只杀宿主侧 `docker` CLI：`run()` 传
  `--cidfile` + 唯一 `--name`，超时路径用 `docker kill` + `docker rm -f`
  兜底（best-effort，记录在 `last_cleanup`），避免留下孤儿容器。
* `NsjailBackend.available()` 找到 PATH 后会跑一次最小真实探针
  （`nsjail --quiet --disable_proc --iface_no_lo ... -- echo ok`），覆盖
  userns/root 权限不足导致“PATH 有、run 必失败”的情况。

跑法：
    cd /Users/supre/Documents/tmp/agent-runtime && python3 -m unittest tests.test_sandbox_backends -v
"""
from __future__ import annotations

import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Sequence

# 允许在任意工作目录下 import（demo/run.py 可能从别处启动）
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from contracts import SandboxPolicy, now_ms  # noqa: E402

__all__ = [
    "BASE_ENV",
    "DEFAULT_DOCKER_IMAGE",
    "DEFAULT_PREFER",
    "NSJAIL_SECCOMP_POLICY",
    "NSJAIL_STRICT_SECCOMP_POLICY",
    "SHELL_META",
    "STRENGTH_RANK",
    "BackendSelector",
    "DockerBackend",
    "NsjailBackend",
    "NullBackend",
    "SandboxStrengthUnmet",
    "SandboxTimeout",
    "SandboxUnavailable",
    "SubprocessBackend",
    "assert_strength",
    "enforceable_rlimits",
    "guard_argv",
    "run_guarded",
    "strength_rank",
]

# ══════════════════════════════════════════════════════════════
# 常量（**自己实现一份**，不 import plane.tool 的私有常量：
# 沙箱闸门不能因为别人重命名一个属性就静默失效）
# ══════════════════════════════════════════════════════════════
#: shell 元字符黑名单。与 `plane/tool.py::SubprocessSandbox.SHELL_META`
#: 及 `plane/sandbox_tool.py::HandlerSandbox.gate` 完全同集合（对照测试锁定）。
SHELL_META = frozenset(";|&$><`\n\r")

#: 强度等级：单调序，比较用 `>=`；"none" 是最低（NullBackend）
STRENGTH_RANK: dict[str, int] = {
    "none": 0,
    "process": 1,
    "container": 2,
    "kernel": 3,
}

#: 默认优先级：强隔离在前。找不到就逐级降级，降级必须可见（report）。
DEFAULT_PREFER: tuple[str, ...] = ("nsjail", "docker", "subprocess")

#: docker 默认镜像：小、带 python3、无 curl/wget（攻击面收敛）
DEFAULT_DOCKER_IMAGE = "python:3.11-alpine"

#: 极简环境：不继承调用方的环境变量（key 泄漏面收敛）。
#: 与 `plane/tool.py` 的同名语义一致。
BASE_ENV: dict[str, str] = {
    "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
    "LANG": "C.UTF-8",
}

#: 探测 docker daemon 的超时上限（任务要求 3s）
DOCKER_INFO_TIMEOUT_MS = 3000

#: 超时后清理容器（docker kill / docker rm -f）的单条命令上限
DOCKER_CLEANUP_TIMEOUT_MS = 5000

#: 等 Docker CLI 把容器 ID 写进 --cidfile 的上限（超时瞬间可能还没落盘）
DOCKER_CIDFILE_WAIT_S = 1.0

#: 容器 GC：只清理带 label 的已退出/已创建且超龄容器，不碰运行中的容器。
DOCKER_SANDBOX_LABEL_KEY = "turing.sandbox"
DOCKER_SANDBOX_LABEL = f"{DOCKER_SANDBOX_LABEL_KEY}=1"
DOCKER_SANDBOX_RUN_ID_LABEL = "turing.sandbox.run_id"
DOCKER_SANDBOX_CREATED_LABEL = "turing.sandbox.created_at"
DOCKER_ORPHAN_MAX_AGE_S = 3600
DOCKER_GC_TIMEOUT_MS = 5000

#: Docker 默认硬化：非 root、丢全部 capability、no-new-privileges、只读根、
#: pids 上限与可写 tmpfs。`hardened=False` 是保留旧行为/排障的显式开关。
DOCKER_HARDENED_USER = "1000:1000"
DOCKER_HARDENED_PIDS_LIMIT = 256
DOCKER_HARDENED_TMPFS_SIZE = "64m"

#: nsjail.available() 的最小真实探针：3s 授权/命名空间探测
NSJAIL_PROBE_TIMEOUT_MS = 3000
NSJAIL_PROBE_TIME_LIMIT_S = 3

#: nsjail 的默认 seccomp 策略（Kafel）。
#:
#: 采用 DEFAULT ALLOW + 高危 syscall ERRNO(1) 的“最小拒绝”策略：默认白名单命令
#: （echo/ls/cat/python3/git/grep）需要的 syscall 全部放行，同时阻断沙箱逃逸/
#: 内核攻击面。Kafel 的 amd64 表里卸载 syscall 名为 `umount`（不是 umount2）。
#: x86_64 上额外补齐 x32 ABI 的对应编号，否则 `DEFAULT ALLOW` 会放行
#: x32 clone/unshare/ptrace/mount 等（x32 与 x86_64 共享 AUDIT_ARCH_X86_64，
#: syscall 号带 0x40000000 位）。需要更严格的 allowlist 时，调用方可通过
#: `seccomp_policy=` 传入自己的策略。
_NSJAIL_DENY_SYSCALLS = (
    "mount, umount, pivot_root, chroot, unshare, setns, ptrace, "
    "process_vm_readv, process_vm_writev, reboot, kexec_load, kexec_file_load, "
    "init_module, finit_module, delete_module, swapon, swapoff, bpf, "
    "perf_event_open, keyctl, add_key, request_key, open_by_handle_at, "
    "userfaultfd, io_uring_setup, io_uring_enter, io_uring_register, "
    "mount_setattr, move_mount, fsmount, open_tree, name_to_handle_at"
)

#: 上述 32 个原生拒绝项的 x32 编号（来自 asm/unistd_x32.h；注意不是所有编号
#: 都等于原生 nr | 0x40000000，例如 x32 ptrace=0x40000209）。
_NSJAIL_X32_DENY_SYSCALLS = (
    0x400000A5, 0x400000A6, 0x4000009B, 0x400000A1,
    0x40000110, 0x40000134, 0x40000209, 0x4000021B, 0x4000021C,
    0x400000A9, 0x40000210, 0x40000140, 0x400000AF, 0x40000139,
    0x400000B0, 0x400000A7, 0x400000A8, 0x40000141, 0x4000012A,
    0x400000FA, 0x400000F8, 0x400000F9, 0x40000130, 0x40000143,
    0x400001A9, 0x400001AA, 0x400001AB, 0x400001BA, 0x400001AD,
    0x400001B0, 0x400001AC, 0x4000012F,
)


def _nsjail_seccomp_policy(machine: str | None = None) -> str:
    """默认 denylist；x86_64 上补齐 x32 编号与 x32 clone/clone3 规则。"""
    arch = str(machine if machine is not None else platform.machine()).lower()
    rules = _NSJAIL_DENY_SYSCALLS
    if arch in ("x86_64", "amd64"):
        rules += ", " + ", ".join(
            f"SYSCALL[0x{number:x}]" for number in _NSJAIL_X32_DENY_SYSCALLS)
        return (
            f"ERRNO(1) {{ {rules} }}\n"
            "ERRNO(38) { SYSCALL[0x400001b3] }\n"   # x32 clone3 → ENOSYS
            "ERRNO(1) { SYSCALL[0x40000038](xflags) { "
            "(xflags & 0x7e020080) != 0 } }\n"     # x32 clone namespace flags
            "DEFAULT ALLOW"
        )
    return f"ERRNO(1) {{ {rules} }} DEFAULT ALLOW"


NSJAIL_SECCOMP_POLICY = _nsjail_seccomp_policy()

#: 可选的严格 allowlist profile：默认拒绝（EPERM），只放行按架构实测的最小 syscall 集
#:（x86_64: 41 个，aarch64: 44 个；GLIBC/syscall 表差异见函数注释与部署文档）。
#: 覆盖 echo/ls/cat/python3/grep/git 的简单非交互调用（WSL2 / glibc 2.35 与
#: Colima Ubuntu 24.04 / glibc 2.39 实测），
#: 以及 PR_GET_SECCOMP/NoNewPrivs 探针。不是通用 shell 策略；复杂命令需要扩展。
#: clone/unshare 的 namespace flags 用 Kafel 参数过滤阻断；clone3 统一 ENOSYS，
#: 让 glibc 回退到 clone(2)（pthread_create 实测仍可用）。默认策略不启用本 profile。
def _nsjail_strict_seccomp_policy(machine: str | None = None) -> str:
    """严格 allowlist 的按架构版本。

    Kafel 在 aarch64 的 syscall 表里没有 x86_64 的 `access` / `arch_prctl` /
    `readlink`（对应 `faccessat` / `readlinkat`，而 `arch_prctl` 是 x86 专属）。
    直接把 WSL2 的 x86_64 策略搬到 arm64 会在编译期失败：
    `Undefined identifier 'access'`。按运行架构选择 syscall 名，语义保持一致：
    默认拒绝、clone3 ENOSYS、namespace 创建参数过滤、41+ 个基础 syscall 放行。
    """
    arch = str(machine if machine is not None else platform.machine()).lower()
    if arch in ("aarch64", "arm64"):
        allow = (
            "faccessat, faccessat2, brk, clone, close, dup, execve, exit, exit_group, "
            "fadvise64, fcntl, newfstat, futex, getcwd, getdents64, getegid, geteuid, getgid, "
            "getrandom, getuid, ioctl, lseek, mmap, mprotect, munmap, newfstatat, "
            "openat, pread64, prctl, prlimit64, read, readlinkat, rseq, rt_sigaction, "
            "rt_sigprocmask, set_robust_list, set_tid_address, sigaltstack, statfs, "
            "statx, sysinfo, unshare, write, writev"
        )
    else:
        allow = (
            "access, arch_prctl, brk, clone, close, dup, execve, exit, exit_group, "
            "fadvise64, fcntl, futex, getcwd, getdents64, getegid, geteuid, getgid, "
            "getrandom, getuid, ioctl, lseek, mmap, mprotect, munmap, newfstatat, "
            "openat, pread64, prctl, prlimit64, read, readlink, rseq, rt_sigaction, "
            "set_robust_list, set_tid_address, sigaltstack, statfs, statx, sysinfo, "
            "unshare, write"
        )
    return (
        "DEFAULT ERRNO(1)\n"
        "ERRNO(38) { clone3 }\n"
        "ERRNO(1) { clone { (clone_flags & 0x7e020080) != 0 }, "
        "unshare { (unshare_flags & 0x7e020080) != 0 }, setns }\n"
        f"ALLOW {{ {allow} }}\n"
    )


NSJAIL_STRICT_SECCOMP_POLICY = _nsjail_strict_seccomp_policy()


# ══════════════════════════════════════════════════════════════
# 异常
# ══════════════════════════════════════════════════════════════
class SandboxUnavailable(RuntimeError):
    """后端不可用 / 拒绝执行。`NullBackend` 用它表达「明确失败」。"""


class SandboxTimeout(TimeoutError):
    """执行超时。继承 `TimeoutError`，让只捕获内置类型的调用方也能接住。

    超时的语义是「进程组已被 SIGKILL」——不是「返回 124 让上层猜」。
    `partial_stdout` / `partial_stderr` 保留超时前已读到的输出。
    """

    def __init__(self, message: str, *, argv: Sequence[str] | None = None,
                 partial_stdout: str = "", partial_stderr: str = "") -> None:
        super().__init__(message)
        self.argv = list(argv or [])
        self.partial_stdout = partial_stdout
        self.partial_stderr = partial_stderr


class SandboxStrengthUnmet(SandboxUnavailable):
    """策略要求的隔离强度达不到 → fail-closed 拒绝执行。

    继承 `SandboxUnavailable`：调用方 `except SandboxUnavailable` 一把兜住
    「没后端」和「后端太弱」两种拒绝，不用记两个类型。
    """


def strength_rank(name: str) -> int:
    """强度名 → 等级。未知名字按 0（最弱）处理，让拼写错误 fail-closed。"""
    return STRENGTH_RANK.get(str(name or "").strip().lower(), 0)


# ══════════════════════════════════════════════════════════════
# 闸门一：argv
# ══════════════════════════════════════════════════════════════
def guard_argv(argv: Sequence[str], policy: SandboxPolicy) -> None:
    """执行前闸门。判定顺序与 `HandlerSandbox.gate` 逐条相同。

    | 条件                                   | 异常            |
    |----------------------------------------|-----------------|
    | 不是 `list`（含 tuple / str / None）   | `ValueError`    |
    | 空列表                                 | `ValueError`    |
    | 元素不是 `str`                         | `ValueError`    |
    | `argv[0]` 不在白名单                   | `PermissionError` |
    | `argv[0]` 含路径分隔符（`/bin/echo`）  | `PermissionError` |
    | 任何参数含 `SHELL_META`                | `PermissionError` |

    类型错误归 `ValueError`、权限错误归 `PermissionError`：
    「传错了类型」是调用方的编程错误，「不许执行」是策略结论，混成一类会让
    上层没法分别处理（前者该重试，后者重试一万次也没用）。
    """
    if not isinstance(argv, list):
        raise ValueError(f"argv 必须是 list[str]，收到 {type(argv).__name__}")
    if not argv:
        raise ValueError("argv 不能为空")
    if not all(isinstance(a, str) for a in argv):
        raise ValueError("argv 元素必须是 str（收到非字符串元素）")
    if not isinstance(policy, SandboxPolicy):
        raise TypeError(f"policy 必须是 SandboxPolicy，收到 {type(policy).__name__}")

    allowed = {os.path.basename(a) for a in policy.allowed_commands}
    exe = argv[0]
    if exe not in allowed and os.path.basename(exe) not in allowed:
        raise PermissionError(f"executable 不在白名单: {exe!r}")
    if os.path.sep in exe:
        # 白名单按 basename 比对；不拦这条就能用 ./echo、/tmp/ls 执行任意同名二进制
        raise PermissionError(f"executable 必须是裸命令名: {exe!r}")

    for i, arg in enumerate(argv):
        bad = SHELL_META.intersection(arg)
        if bad:
            raise PermissionError(
                f"argv[{i}] 含 shell 元字符 {sorted(bad)}: {arg!r}")


# ══════════════════════════════════════════════════════════════
# 闸门二：隔离强度
# ══════════════════════════════════════════════════════════════
def assert_strength(backend: Any, policy: SandboxPolicy) -> None:
    """`policy.require_backend` 非空时校验强度，不够就 fail-closed。

    `require_backend=""`（默认）→ 不检查，任何后端都放行。
    `require_backend="kernel"` 而拿到 `subprocess` → `SandboxStrengthUnmet`，
    错误信息里写清「要求 X 级，实际 Y 级」，因为这条信息要进审计日志。
    """
    required = str(getattr(policy, "require_backend", "") or "").strip().lower()
    if not required:
        return
    if required not in STRENGTH_RANK:
        raise ValueError(
            f"未知的隔离强度要求: {required!r}（可选 {sorted(STRENGTH_RANK)}）")

    actual = str(getattr(backend, "strength", "none") or "none").strip().lower()
    if strength_rank(actual) < STRENGTH_RANK[required]:
        raise SandboxStrengthUnmet(
            f"策略要求 {required} 级隔离（require_backend={required!r}），"
            f"实际后端 {getattr(backend, 'name', '?')} 只有 {actual} 级 "
            f"→ 拒绝执行（fail-closed）")


# ══════════════════════════════════════════════════════════════
# 底层执行原语
# ══════════════════════════════════════════════════════════════
def _truncate(text: str, limit: int) -> tuple[str, bool]:
    """按 UTF-8 字节截断（不切断多字节字符）→ (文本, 是否截断)。"""
    data = text.encode("utf-8", errors="ignore")
    if limit <= 0 or len(data) <= limit:
        return text, False
    return data[:limit].decode("utf-8", errors="ignore"), True


def _kill_group(proc: subprocess.Popen) -> None:
    """杀**整个进程组**。

    只 `proc.kill()` 会漏掉孙进程：`python3 -c "subprocess.Popen(['sleep','999'])"`
    在父进程死后继续跑 —— 真正的逃逸不是杀掉的那个，是忘掉的那个。
    """
    if os.name == "nt":                                  # Windows 无进程组语义
        try:
            proc.kill()
        except OSError:
            pass
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        return
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _exec_process(argv: Sequence[str], *, timeout_ms: int, env: dict | None = None,
                  cwd: str | None = None,
                  preexec_fn: Callable[[], None] | None = None) -> dict:
    """统一的子进程执行层：`shell=False` + 独立会话 + 超时杀进程组。

    返回 `{"exit_code","stdout","stderr"}`；超时抛 `SandboxTimeout`（带部分输出）。
    这一层被四个后端共用，也是测试 monkeypatch 的接缝（`_execute`）。
    """
    if not argv:
        raise ValueError("argv 不能为空")
    timeout_s = max(0.001, int(timeout_ms) / 1000.0)

    kwargs: dict[str, Any] = {
        "shell": False,                      # 绝不拼字符串、绝不经过 shell
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "stdin": subprocess.DEVNULL,
        "text": True,
        "errors": "replace",                 # cat 到二进制也不炸解码
        "env": dict(env) if env is not None else dict(BASE_ENV),
    }
    if cwd:
        kwargs["cwd"] = cwd
    if os.name != "nt":
        kwargs["start_new_session"] = True    # setsid：超时能整组杀
        if preexec_fn is not None:
            kwargs["preexec_fn"] = preexec_fn

    try:
        proc = subprocess.Popen(list(argv), **kwargs)
    except FileNotFoundError as exc:          # 白名单内但本机没装
        raise SandboxUnavailable(f"executable 不可用: {argv[0]!r}") from exc
    except OSError as exc:                    # cwd 不存在 / 权限不足
        raise SandboxUnavailable(
            f"无法启动 {list(argv)!r}: {exc}") from exc

    try:
        out, err = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        try:
            out, err = proc.communicate(timeout=2.0)   # 回收僵尸，别留 defunct
        except subprocess.TimeoutExpired:
            out, err = "", ""
        raise SandboxTimeout(
            f"timeout after {int(timeout_ms)}ms（进程组已 SIGKILL）: argv={list(argv)!r}",
            argv=argv, partial_stdout=out or "", partial_stderr=err or "") from None

    return {
        "exit_code": int(proc.returncode),
        "stdout": out or "",
        "stderr": err or "",
    }


# ── rlimit（POSIX；Windows 无 resource 模块）─────────────────────
def _rlimit_hook(policy: SandboxPolicy) -> Callable[[], None] | None:
    """构造 `preexec_fn`：限制 CPU 与内存。Windows / 无 resource → None。

    **best-effort**：Darwin 内核拒绝 `RLIMIT_AS` / `RLIMIT_DATA`
    （`ValueError: current limit exceeds maximum limit`）。设不上就跳过 ——
    一条尽力项设不上，不该让整条命令执行失败；真实生效项用
    `enforceable_rlimits()` 探测，别信配置。
    """
    if os.name == "nt":
        return None
    try:
        import resource  # noqa: PLC0415 — 仅 POSIX 存在
    except ImportError:                                  # pragma: no cover
        return None

    cpu = max(1, int(getattr(policy, "max_cpu_seconds", 10) or 10))
    mem_mb = int(getattr(policy, "max_memory_mb", 512) or 0)

    def hook() -> None:
        def apply(limit_name: str, soft: int, hard: int) -> None:
            limit = getattr(resource, limit_name, None)
            if limit is None:
                return
            try:
                resource.setrlimit(limit, (soft, hard))
            except (ValueError, OSError):
                pass                                     # 内核拒绝：跳过

        apply("RLIMIT_CPU", cpu, cpu + 1)                # 硬限只多给 1s 收尾
        apply("RLIMIT_CORE", 0, 0)                       # 不留 core dump（可能含密钥）
        if mem_mb > 0:
            nbytes = mem_mb * 1024 * 1024
            apply("RLIMIT_AS", nbytes, nbytes)
            apply("RLIMIT_DATA", nbytes, nbytes)

    return hook


_RLIMIT_PROBE_CACHE: dict[int, dict[str, bool]] = {}


def enforceable_rlimits(policy: SandboxPolicy | None = None) -> dict[str, bool]:
    """探测本机**真实生效**的 rlimit 项（真实子进程内 setrlimit，不是猜）。

    返回 `{"RLIMIT_CPU": True, "RLIMIT_AS": False, ...}`。
    这是对「配置了却没生效」的直接解药：`max_memory_mb=512` 写了但内核拒绝，
    这里会诚实地告诉你 `False`。
    """
    pol = policy if isinstance(policy, SandboxPolicy) else SandboxPolicy()
    key = int(getattr(pol, "max_memory_mb", 512) or 0)
    if key in _RLIMIT_PROBE_CACHE:
        return dict(_RLIMIT_PROBE_CACHE[key])

    mem = max(1, key) * 1024 * 1024
    cpu = max(1, int(getattr(pol, "max_cpu_seconds", 10) or 10))
    code = (
        "import json, resource\n"
        "specs = {'RLIMIT_CPU': (%d, %d), 'RLIMIT_CORE': (0, 0),"
        " 'RLIMIT_AS': (%d, %d), 'RLIMIT_DATA': (%d, %d)}\n"
        "out = {}\n"
        "for name, (soft, hard) in specs.items():\n"
        "    lim = getattr(resource, name, None)\n"
        "    if lim is None:\n"
        "        out[name] = False\n"
        "        continue\n"
        "    try:\n"
        "        resource.setrlimit(lim, (soft, hard))\n"
        "    except (ValueError, OSError):\n"
        "        out[name] = False\n"
        "    else:\n"
        "        out[name] = True\n"
        "print(json.dumps(out))\n"
    ) % (cpu, cpu + 1, mem, mem, mem, mem)

    if os.name == "nt":                                  # 无 resource 模块
        result = {k: False for k in
                  ("RLIMIT_CPU", "RLIMIT_CORE", "RLIMIT_AS", "RLIMIT_DATA")}
        _RLIMIT_PROBE_CACHE[key] = dict(result)
        return result

    try:
        raw = _exec_process([sys.executable, "-c", code],
                            timeout_ms=5000, env=dict(BASE_ENV))
        import json  # noqa: PLC0415 — 只在探测路径用
        parsed = json.loads(raw["stdout"].strip() or "{}")
        result = {str(k): bool(v) for k, v in parsed.items()}
    except (SandboxUnavailable, SandboxTimeout, ValueError):
        result = {k: False for k in
                  ("RLIMIT_CPU", "RLIMIT_CORE", "RLIMIT_AS", "RLIMIT_DATA")}
    _RLIMIT_PROBE_CACHE[key] = dict(result)
    return result


# ══════════════════════════════════════════════════════════════
# 后端基类
# ══════════════════════════════════════════════════════════════
class _BaseBackend:
    """公共骨架：策略、探测缓存、可用性理由、结果组装。

    `probe: Callable[[str], bool] | None` 是**可注入的可用性判定**：
    本机没有 docker/nsjail，测试用它让后端「假装可用」，不触碰真实 daemon。
    """

    name: str = "base"
    strength: str = "none"

    def __init__(self, *, policy: SandboxPolicy | None = None,
                 probe: Callable[[str], bool] | None = None) -> None:
        self.policy: SandboxPolicy = policy if policy is not None else SandboxPolicy()
        self.probe = probe
        self._available: bool | None = None
        self._reason: str = ""

    # ── 可用性 ────────────────────────────────────────────────
    @property
    def reason(self) -> str:
        """最近一次 `available()` 给出的理由（不可用时必须非空）。"""
        return self._reason

    def _note(self, ok: bool, reason: str) -> bool:
        self._available = bool(ok)
        self._reason = reason
        return self._available

    def reset(self) -> None:
        """清探测缓存（测试 / 环境变化后重探）。"""
        self._available = None
        self._reason = ""

    def available(self) -> bool:            # pragma: no cover - 子类实现
        raise NotImplementedError

    # ── 执行层接缝（测试 monkeypatch 这里，永不真的调 docker/nsjail）──
    def _execute(self, argv: Sequence[str], *, timeout_ms: int,
                 env: dict | None = None, cwd: str | None = None,
                 preexec_fn: Callable[[], None] | None = None) -> dict:
        return _exec_process(argv, timeout_ms=timeout_ms, env=env,
                            cwd=cwd, preexec_fn=preexec_fn)

    # ── 结果组装 ──────────────────────────────────────────────
    def _result(self, inner_argv: Sequence[str], started_ms: float,
                raw: dict) -> dict:
        limit = int(getattr(self.policy, "max_output_bytes", 8192) or 0)
        out, out_cut = _truncate(str(raw.get("stdout") or ""), limit)
        err, err_cut = _truncate(str(raw.get("stderr") or ""), limit)
        return {
            "exit_code": int(raw.get("exit_code", -1)),
            "stdout": out,
            "stderr": err,
            "duration_ms": round(now_ms() - started_ms, 3),
            "argv": list(inner_argv),
            "backend": self.name,
            "strength": self.strength,
            "truncated": bool(out_cut or err_cut),
        }

    def run(self, argv: Sequence[str], *, cwd: str | None = None,
            timeout_ms: int | None = None,
            env: dict | None = None) -> dict:          # pragma: no cover
        raise NotImplementedError

    def __repr__(self) -> str:                             # pragma: no cover
        return f"<{type(self).__name__} name={self.name!r} strength={self.strength!r}>"


class SubprocessBackend(_BaseBackend):
    """同机子进程：`shell=False` + 白名单 + 元字符 + rlimit。

    这是**降级基线**，不是隔离。它挡得住「手滑」（`rm -rf /` 被白名单拦掉），
    挡不住逃逸（同 uid、同文件系统、同网络）。`strength="process"` 如实申报。
    """

    name = "subprocess"
    strength = "process"

    def __init__(self, *, policy: SandboxPolicy | None = None,
                 probe: Callable[[str], bool] | None = None) -> None:
        super().__init__(policy=policy, probe=probe)
        #: 最近一次执行实际用了哪些限制项（对「配置了没生效」的现场记录）
        self.last_exec_env: dict[str, str] = {}

    def available(self) -> bool:
        if self._available is not None:
            return self._available
        if self.probe is not None:
            ok = bool(self.probe(self.name))
            return self._note(ok, "probe says yes" if ok else "probe says no")
        return self._note(True, "always available（无外部依赖，但没有命名空间隔离）")

    def run(self, argv: Sequence[str], *, cwd: str | None = None,
            timeout_ms: int | None = None,
            env: dict | None = None) -> dict:
        guard_argv(argv, self.policy)                    # 纵深：后端自己也拦一遍
        inner = list(argv)
        ms = int(timeout_ms if timeout_ms is not None else self.policy.timeout_ms)
        merged = dict(BASE_ENV)
        if env:
            merged.update({str(k): str(v) for k, v in env.items()})
        self.last_exec_env = dict(merged)

        started = now_ms()
        raw = self._execute(inner, timeout_ms=ms, env=merged, cwd=cwd,
                            preexec_fn=_rlimit_hook(self.policy))
        return self._result(inner, started, raw)


class DockerBackend(_BaseBackend):
    """容器隔离。`strength="container"`：独立 PID/net/mount 命名空间。

    可用性判定是**两段式**，缺一不可：
      1. `shutil.which("docker")` —— CLI 在不在；
      2. `docker info` 退出码 0 —— daemon 活着。
    只查 ① 是经典事故：CLI 装了、daemon 没起，`docker run` 全报错，
    而 `available()` 一直说「可用」。

    `run()` 给每个容器打 `turing.sandbox=1`、`turing.sandbox.run_id`、
    `turing.sandbox.created_at` 标签；daemon 长时间不可达时，可先恢复 daemon，
    再调用 `prune_orphans(dry_run=True)` 预演，随后 `prune_orphans()` 清理
    带标签且已退出/已创建、超龄的容器。运行中的容器永远不会被 GC 触碰。

    默认硬化（`hardened=True`）：`--cap-drop=ALL`、`--security-opt
    no-new-privileges`、`--read-only`、`--pids-limit=256`、`--user 1000:1000`、
    可写 tmpfs `/tmp`；`/work` 的 cwd bind 默认读写，`cwd_read_only=True` 可改只读。
    `hardened=False` 或 `run_as_user=None` 是显式放宽开关（旧行为/排障）。
    """

    name = "docker"
    strength = "container"

    def __init__(self, *, image: str = DEFAULT_DOCKER_IMAGE,
                 policy: SandboxPolicy | None = None,
                 probe: Callable[[str], bool] | None = None,
                 which: Callable[[str], str | None] | None = None,
                 info_timeout_ms: int = DOCKER_INFO_TIMEOUT_MS,
                 extra_flags: Sequence[str] = (),
                 hardened: bool = True,
                 run_as_user: str | None = DOCKER_HARDENED_USER,
                 pids_limit: int = DOCKER_HARDENED_PIDS_LIMIT,
                 cwd_read_only: bool = False) -> None:
        super().__init__(policy=policy, probe=probe)
        self.image = str(image)
        self._which = which if which is not None else shutil.which
        self.info_timeout_ms = int(info_timeout_ms)
        #: 默认硬化；hardened=False 回到旧的 root + 可写根 + 全 cap 行为（排障/兼容）。
        self.hardened = bool(hardened)
        self.run_as_user = run_as_user
        self.pids_limit = int(pids_limit)
        #: cwd 挂载默认读写；True 时用 `:ro`（只读读文件，不提供写边界）。
        self.cwd_read_only = bool(cwd_read_only)
        #: 超时后等 --cidfile 落盘的时长（测试可置 0，生产保留短暂轮询）
        self.cidfile_wait_s = DOCKER_CIDFILE_WAIT_S
        #: 额外 docker run 参数（默认硬化 flags 已内置；这里供运维按环境追加
        #: 额外限制或兼容项，位置在标准 flags 之后、镜像之前）
        self.extra_flags: tuple[str, ...] = tuple(extra_flags)
        self.last_host_argv: list[str] = []
        #: 最近一次超时清理的尝试记录（命令/退出码/错误），便于审计——清理是
        #: best-effort，不能把原始 SandboxTimeout 盖掉，但也不能无声无息。
        self.last_cleanup: list[dict] = []
        #: 最近一次 run 的 run id（同时写入容器 label 与 --name 后缀）
        self.last_run_id: str = ""

    # ── 可用性 ────────────────────────────────────────────────
    def available(self) -> bool:
        if self._available is not None:
            return self._available
        if self.probe is not None:
            ok = bool(self.probe(self.name))
            return self._note(ok, "probe says yes" if ok else "probe says no")
        path = self._which("docker")
        if not path:
            return self._note(False, "not found in PATH")
        code, detail = self._probe_daemon()
        if code == 0:
            # 守护进程活着还不够：镜像不在本地时 run 会走「自动 pull」，
            # 在 8s 的工具超时里表现为神秘超时（本机实测踩到过）。
            # 可用性必须把「镜像是否就绪」算进去，否则就是"配置了却没生效"。
            if not self._image_present():
                return self._note(
                    False,
                    f"daemon ok but image {self.image!r} not present"
                    f"（先用 docker pull {self.image} 预取）")
            return self._note(True, f"docker info ok（{path}）")
        return self._note(False, f"docker info failed: exit {int(code)}"
                                 + (f"（{detail.strip().splitlines()[0][:120]}）"
                                    if detail.strip() else ""))

    def _image_present(self) -> bool:
        """镜像是否已在本地。可被测试 monkeypatch。"""
        try:
            raw = self._execute(["docker", "image", "inspect", self.image],
                                timeout_ms=self.info_timeout_ms, env=dict(BASE_ENV))
        except (SandboxTimeout, SandboxUnavailable, OSError):
            return False
        return int(raw.get("exit_code", -1)) == 0

    def _probe_daemon(self) -> tuple[int, str]:
        """`docker info` 探测。返回 (exit_code, 输出)。可被测试 monkeypatch。"""
        try:
            raw = self._execute(
                ["docker", "info", "--format", "{{.ServerVersion}}"],
                timeout_ms=self.info_timeout_ms, env=dict(BASE_ENV))
        except SandboxTimeout:
            return 124, "docker info timeout"
        except (SandboxUnavailable, OSError) as exc:
            return 127, str(exc)
        code = int(raw.get("exit_code", -1))
        out = str(raw.get("stdout") or "").strip()
        err = str(raw.get("stderr") or "").strip()
        # **退出码 0 不等于 daemon 活着**：带 `--format` 时 Docker CLI 在
        # daemon 不可达的情况下照样退出 0、stdout 为空、错误只落在 stderr
        # （macOS Docker Desktop 27.5.1 实测；同机不带 --format 的
        # `docker info` / `docker version` 才老老实实退 1）。
        # 只看退出码的后果是把「daemon 没起」误报成
        # 「daemon ok 但镜像不在」，把排查引向错误的方向 —— 报错文案错，
        # 比没有文案更贵。
        if code == 0 and not out:
            return 1, (err or "docker info 退出 0 但无输出（daemon 不可达）")
        return code, (err or out)

    # ── argv 构造（可单独测，不执行）──────────────────────────
    def build_argv(self, argv: Sequence[str], *, cwd: str | None = None,
                   env: dict | None = None,
                   cidfile: str | None = None,
                   container_name: str | None = None,
                   run_id: str | None = None,
                   created_at: int | None = None) -> list[str]:
        """`docker run --rm --network=none -v CWD:/work -w /work --memory=.. --cpus=1 IMG argv...`

        `cidfile` / `container_name` 只在 `run()` 的超时兜底路径使用；直接调用
        `build_argv()` 保持原有 argv 不含标签的形状，便于审计与既有测试。
        `run_id` / `created_at` 由 `run()` 传入时写入 GC 标签。
        """
        workdir = os.path.abspath(cwd) if cwd else os.path.abspath(os.getcwd())
        net = "bridge" if getattr(self.policy, "allow_network", False) else "none"
        cmd: list[str] = ["docker", "run", "--rm"]
        if cidfile:
            cmd.extend(["--cidfile", str(cidfile)])
        if container_name:
            cmd.extend(["--name", str(container_name)])
        if run_id:
            cmd.extend([
                "--label", DOCKER_SANDBOX_LABEL,
                "--label", f"{DOCKER_SANDBOX_RUN_ID_LABEL}={run_id}",
            ])
        if created_at is not None:
            cmd.extend([
                "--label", f"{DOCKER_SANDBOX_CREATED_LABEL}={int(created_at)}",
            ])
        if self.hardened:
            cmd.extend([
                "--cap-drop=ALL",
                "--security-opt", "no-new-privileges",
                "--read-only",
            ])
            if self.pids_limit > 0:
                cmd.append(f"--pids-limit={self.pids_limit}")
            cmd.extend([
                "--tmpfs",
                f"/tmp:rw,noexec,nosuid,size={DOCKER_HARDENED_TMPFS_SIZE}",
            ])
            if self.run_as_user:
                cmd.extend(["--user", str(self.run_as_user)])
        cwd_suffix = ":ro" if self.cwd_read_only else ""
        cmd.extend([
            f"--network={net}",
            f"--memory={int(self.policy.max_memory_mb)}m",
            "--cpus=1",
            "-v", f"{workdir}:/work{cwd_suffix}",
            "-w", "/work",
        ])
        cmd.extend(self.extra_flags)
        for key, value in sorted((env or {}).items()):
            cmd.extend(["-e", f"{key}={value}"])
        cmd.append(self.image)
        cmd.extend(list(argv))
        return cmd

    @staticmethod
    def _read_cidfile(path: str, *, wait_s: float = DOCKER_CIDFILE_WAIT_S) -> str | None:
        """读 `--cidfile`；超时瞬间 Docker CLI 可能还没把它落盘，短暂轮询。"""
        deadline = time.monotonic() + max(0.0, wait_s)
        while True:
            try:
                cid = Path(path).read_text(encoding="utf-8").strip()
            except OSError:
                cid = ""
            if cid:
                return cid
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)

    def _force_remove_container(self, cidfile: str,
                                container_name: str | None) -> None:
        """超时后杀掉并删除容器；任何失败都只记录，不覆盖原始超时异常。

        先 kill 再 rm -f：`docker kill` 让容器立刻停止（`--rm` 随后会删），
        `docker rm -f` 兜住「kill 失败 / 容器已退出但还没删」的路径。两处都用
        同一个 id/name，避免误伤别的容器。`docker run` 被杀时 cidfile 可能还
        没写出来，此时用启动前就确定的 `--name` 兜底。
        """
        cid = self._read_cidfile(cidfile, wait_s=self.cidfile_wait_s)
        ref = cid or container_name
        self.last_cleanup = []
        if not ref:
            self.last_cleanup.append({
                "cmd": [], "exit_code": None,
                "error": "no container id or name available for cleanup",
            })
            return

        for tail in (("kill", ref), ("rm", "-f", ref)):
            cmd = ["docker", *tail]
            record: dict[str, Any] = {"cmd": cmd, "exit_code": None, "error": ""}
            try:
                raw = self._execute(cmd, timeout_ms=DOCKER_CLEANUP_TIMEOUT_MS,
                                    env=dict(BASE_ENV))
                record["exit_code"] = int(raw.get("exit_code", -1))
                record["error"] = str(raw.get("stderr") or "").strip()
            except (SandboxTimeout, SandboxUnavailable, OSError) as exc:
                record["error"] = str(exc)
            self.last_cleanup.append(record)

    @staticmethod
    def _labels_dict(raw: str) -> dict[str, str]:
        """解析 `docker ps --format {{.Labels}}` 的 `k=v,k=v` 字符串。"""
        labels: dict[str, str] = {}
        for item in str(raw or "").split(","):
            if "=" in item:
                key, value = item.split("=", 1)
                labels[key] = value
        return labels

    def prune_orphans(self, *, older_than_s: float = DOCKER_ORPHAN_MAX_AGE_S,
                      dry_run: bool = False) -> dict:
        """清理带 `turing.sandbox=1` label、已退出/已创建且超龄的容器。

        只读查询 `docker ps -a`，只对 *非运行中* 且 `created_at` 超过阈值的
        容器执行 `docker rm <id>`（不带 `-f`，因此运行中的容器不会被误杀）。
        守护进程不可达/查询失败/单条 rm 失败都记录在返回 dict 中，不抛异常。
        """
        result: dict[str, Any] = {
            "ok": False,
            "dry_run": bool(dry_run),
            "older_than_s": max(0.0, float(older_than_s)),
            "candidates": [],
            "removed": [],
            "skipped": [],
            "errors": [],
        }
        ps_cmd = [
            "docker", "ps", "-a",
            "--filter", f"label={DOCKER_SANDBOX_LABEL}",
            "--format", "{{.ID}}|{{.Status}}|{{.Labels}}",
        ]
        try:
            raw = self._execute(ps_cmd, timeout_ms=DOCKER_GC_TIMEOUT_MS,
                                env=dict(BASE_ENV))
        except (SandboxTimeout, SandboxUnavailable, OSError) as exc:
            result["errors"].append(f"docker ps failed: {exc}")
            return result
        code = int(raw.get("exit_code", -1))
        if code != 0:
            err = str(raw.get("stderr") or "").strip()
            result["errors"].append(
                f"docker ps failed: exit {code}" + (f": {err}" if err else ""))
            return result

        now = time.time()
        for line in str(raw.get("stdout") or "").splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split("|", 2)
            if len(parts) != 3:
                result["errors"].append(f"unparseable docker ps line: {line[:160]}")
                continue
            cid, status, labels_raw = parts
            labels = self._labels_dict(labels_raw)
            if labels.get(DOCKER_SANDBOX_LABEL_KEY) != "1":
                # 过滤器已限定；这里再防御一次，避免误删未带标签的容器。
                continue
            if status.startswith(("Up", "Paused", "Restarting")):
                result["skipped"].append(
                    {"id": cid, "status": status, "reason": "running"})
                continue
            if not status.startswith(("Exited", "Dead", "Created")):
                result["skipped"].append(
                    {"id": cid, "status": status, "reason": "not exited/created"})
                continue
            created_raw = labels.get(DOCKER_SANDBOX_CREATED_LABEL)
            try:
                created_at = float(created_raw) if created_raw is not None else None
            except (TypeError, ValueError):
                created_at = None
            if created_at is None:
                result["skipped"].append(
                    {"id": cid, "status": status,
                     "reason": "missing/invalid created_at"})
                continue
            age = max(0.0, now - created_at)
            record = {"id": cid, "status": status,
                      "created_at": created_at, "age_s": round(age, 1)}
            if age < result["older_than_s"]:
                result["skipped"].append({**record, "reason": "too young"})
                continue
            result["candidates"].append(record)

        if not dry_run:
            for record in result["candidates"]:
                cid = record["id"]
                try:
                    raw = self._execute(
                        ["docker", "rm", cid], timeout_ms=DOCKER_GC_TIMEOUT_MS,
                        env=dict(BASE_ENV))
                except (SandboxTimeout, SandboxUnavailable, OSError) as exc:
                    result["errors"].append(f"docker rm {cid} failed: {exc}")
                    continue
                rm_code = int(raw.get("exit_code", -1))
                if rm_code == 0:
                    result["removed"].append(cid)
                else:
                    err = str(raw.get("stderr") or "").strip()
                    result["errors"].append(
                        f"docker rm {cid} failed: exit {rm_code}"
                        + (f": {err}" if err else ""))
        result["ok"] = not result["errors"]
        return result

    def run(self, argv: Sequence[str], *, cwd: str | None = None,
            timeout_ms: int | None = None,
            env: dict | None = None) -> dict:
        guard_argv(argv, self.policy)
        inner = list(argv)
        ms = int(timeout_ms if timeout_ms is not None else self.policy.timeout_ms)
        tmpdir = tempfile.mkdtemp(prefix="turing-docker-")
        try:
            cidfile = os.path.join(tmpdir, "container.cid")
            run_id = uuid.uuid4().hex[:12]
            container_name = f"turing-sbx-{run_id}"
            created_at = int(time.time())
            host_argv = self.build_argv(
                inner, cwd=cwd, env=env, cidfile=cidfile,
                container_name=container_name, run_id=run_id,
                created_at=created_at)
            self.last_host_argv = list(host_argv)
            self.last_run_id = run_id
            self.last_cleanup = []

            started = now_ms()
            try:
                # `_exec_process` 超时会杀掉宿主侧 docker CLI；容器本身仍在跑。
                # 捕获这个异常，拿 --cidfile 立即 kill/rm，再把原始超时原样抛出。
                raw = self._execute(host_argv, timeout_ms=ms, env=dict(BASE_ENV), cwd=None)
            except SandboxTimeout:
                self._force_remove_container(cidfile, container_name)
                raise
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
        return self._result(inner, started, raw)


class NsjailBackend(_BaseBackend):
    """内核级隔离（nsjail：命名空间 + rlimit + 无 loopback）。

    **seccomp 默认开启**：`NSJAIL_SECCOMP_POLICY` 用 Kafel 的
    `DEFAULT ALLOW` + `ERRNO(1)` 阻断 mount/umount/ptrace/unshare 等高危 syscall，
    默认白名单命令需要的 syscall 放行。WSL2 实测子进程 `PR_GET_SECCOMP=2`、
    `NoNewPrivs=1`。严格 allowlist 通过 `seccomp_policy=NSJAIL_STRICT_SECCOMP_POLICY`
    显式选择（覆盖范围见常量注释）；默认策略不受影响。传 `seccomp_policy=None`
    可关闭（用于对比/排障，不推荐）。

    `cwd` 会显式 bind 进 mount namespace（默认 `-R` 只读，`cwd_read_only=False`
    用 `-B` 可写）；否则只传 `--cwd` 时 cwd 在空 namespace 里并不存在。
    `--rlimit_as` 是每进程地址空间软限制；cgroup v2 内存上限需要 root/cgroup 委派，
    WSL2 非 root 实测 `mkdir('/sys/fs/cgroup/NSJAIL...')` EPERM，故默认不启用。

    `available()` 先查 PATH，再跑一次最小真实探针（`echo ok`），覆盖 userns/root
    权限不足导致「PATH 有、run 必失败」的情况；探针带同一 seccomp 策略，策略被
    Kafel 拒绝时 available() 直接为 false。探针结果缓存到 `_available`。
    `probe=` 注入仍然优先，用作测试/选择器的显式覆盖。
    """

    name = "nsjail"
    strength = "kernel"

    def __init__(self, *, policy: SandboxPolicy | None = None,
                 probe: Callable[[str], bool] | None = None,
                 which: Callable[[str], str | None] | None = None,
                 binary: str = "nsjail",
                 search_path: str | None = BASE_ENV["PATH"],
                 seccomp_policy: str | None = NSJAIL_SECCOMP_POLICY,
                 cwd_read_only: bool = True) -> None:
        super().__init__(policy=policy, probe=probe)
        self._which = which if which is not None else shutil.which
        self.binary = binary
        #: cwd 会显式 bind 进 mount namespace；默认只读，False 时用 -B 可写。
        self.cwd_read_only = bool(cwd_read_only)
        #: 查找 `binary` 的 PATH。默认用 `BASE_ENV` 的**固定** PATH，不随
        #: 调用方进程的 PATH 漂移（ssh 非登录 shell 里没有 /usr/local/bin，
        #: 会让"装了 nsjail"变成"not found in PATH"）。测试传 `""` 关掉这一层。
        self.search_path = search_path
        #: Kafel seccomp policy；默认 NSJAIL_SECCOMP_POLICY。None/"" 关闭。
        self.seccomp_policy = str(seccomp_policy) if seccomp_policy else ""
        self.last_host_argv: list[str] = []

    def available(self) -> bool:
        if self._available is not None:
            return self._available
        if self.probe is not None:
            ok = bool(self.probe(self.name))
            return self._note(ok, "probe says yes" if ok else "probe says no")
        # **先按 `BASE_ENV` 的确定 PATH 找，再退回调用方进程的 PATH。**
        # 只用进程 PATH 会让结论取决于"谁启动的进程"：ssh 非登录 shell 的 PATH
        # 里没有 /usr/local/bin，于是机器上明明装了 nsjail（`只用 sudo` 装到
        # /usr/local/bin）却报 `not found in PATH`，后端静默降级成 subprocess。
        path = None
        if self.search_path:
            path = shutil.which(self.binary, path=self.search_path)
        path = path or self._which(self.binary)
        if not path:
            return self._note(False, "not found in PATH")

        # PATH 有 nsjail 不等于内核/容器权限允许它跑：userns 被禁、seccomp 策略
        # 拦截、缺 CAP_SYS_ADMIN 都可能让 run 全失败。做一次最小真实探针，
        # 结果缓存，避免 available() 每次调用都多起一个进程。
        try:
            raw = self._execute(
                self._probe_argv(path), timeout_ms=NSJAIL_PROBE_TIMEOUT_MS,
                env=dict(BASE_ENV))
        except SandboxTimeout:
            return self._note(
                False, f"probe failed: timeout after {NSJAIL_PROBE_TIMEOUT_MS}ms")
        except (SandboxUnavailable, OSError) as exc:
            return self._note(False, f"probe failed: {exc}")

        code = int(raw.get("exit_code", -1))
        stdout = str(raw.get("stdout") or "")
        stderr = str(raw.get("stderr") or "").strip()
        if code == 0 and "ok" in stdout:
            return self._note(True, f"found in PATH + probe ok（{path}）")

        lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
        # nsjail 以 root 运行时先打两条 [W] logParams 警告（UID=0/root-level access），
        # 真正的原因在后面的 [E]/[F] 行。只取首行会把编译错误/权限错误藏掉。
        first_err = ""
        for line in lines:
            if line.startswith(("[E]", "[F]")):
                first_err = line[:200]
                break
        if not first_err and lines:
            first_err = lines[0][:200]
        if code == 0:
            detail = "stdout missing 'ok'"
        else:
            detail = f"exit {code}" + (f": {first_err}" if first_err else "")
        return self._note(False, f"probe failed: {detail}")

    @staticmethod
    def _root_binds() -> list[str]:
        """只挂跑命令需要的最小只读目录；不挂 `/`（否则带回 `/proc`、`/sys`）。"""
        binds: list[str] = []
        for root in ("/bin", "/usr", "/lib", "/lib64", "/etc/ld.so.cache"):
            if os.path.exists(root):
                binds.extend(["-R", root])
        if os.path.exists("/dev/null"):
            binds.extend(["-R", "/dev/null"])
        return binds

    def _probe_argv(self, nsjail_path: str) -> list[str]:
        """最小真实探针：不挂 `/proc`、无 loopback、3s 限时，执行 echo ok。"""
        echo_path = "/bin/echo" if os.path.exists("/bin/echo") else "/usr/bin/echo"
        cmd = [
            nsjail_path,
            "--quiet",
            "--disable_proc",
            "--iface_no_lo",
            "--time_limit", str(NSJAIL_PROBE_TIME_LIMIT_S),
        ]
        if self.seccomp_policy:
            cmd.extend(["--seccomp_string", self.seccomp_policy])
        cmd.extend(self._root_binds())
        cmd.extend(["--", echo_path, "ok"])
        return cmd

    def build_argv(self, argv: Sequence[str], *, cwd: str | None = None,
                   timeout_ms: int | None = None,
                   env: dict | None = None) -> list[str]:
        """`nsjail --quiet --disable_proc --iface_no_lo --time_limit N --rlimit_as .. -- argv...`"""
        pol = self.policy
        ms = int(timeout_ms if timeout_ms is not None else pol.timeout_ms)
        time_limit_s = max(1, (ms + 999) // 1000)          # 向上取整，别把 1.2s 砍成 1s
        cmd: list[str] = [
            self.binary,
            "--quiet",
            "--disable_proc",                              # 不挂 /proc：看不见宿主进程表
            "--iface_no_lo",                               # 连 loopback 都没有 → 打不到本机服务
            "--time_limit", str(time_limit_s),
            "--rlimit_as", str(int(pol.max_memory_mb)),    # nsjail 单位是 MiB
            "--rlimit_cpu", str(int(pol.max_cpu_seconds)),
        ]
        if self.seccomp_policy:
            cmd.extend(["--seccomp_string", self.seccomp_policy])
        # **只挂"跑命令需要的最小集合"，不挂 `/`。**
        # nsjail 新建 mount namespace，里面默认是空的 —— 什么都不挂时白名单里的
        # 命令一个都不存在，每次 run 都是
        #   `execve('/usr/bin/echo') failed: No such file or directory`
        # 旧实现 available() 只查 PATH，于是"内核级隔离后端可用"这件事从头到尾
        # 没被真跑过；现在 available() 的探针也走同一组最小挂载。
        # 但**不能图省事挂 `-R /`**：宿主根的 bind mount 会把 `/proc` 和
        # `/sys` 一起带回来，`--disable_proc` 与 `--iface_no_lo` 的承诺当场作废
        # （`ls /sys/class/net` 能看见宿主所有网卡、`cat /proc/self/status`
        # 能看见宿主进程表）。只读挂载可执行文件所在的最小目录。
        cmd.extend(self._root_binds())
        # 网络：nsjail 默认新建 netns（`--disable_clone_newnet` 反而会共享宿主网络，
        # 语义正好相反，不传）。`--iface_no_lo` 连 loopback 都不给 → 打不到本机服务。
        # 只有显式 allow_network=True 时才放开 loopback。
        if getattr(pol, "allow_network", False):
            cmd = [c for c in cmd if c != "--iface_no_lo"]
        if cwd:
            abs_cwd = os.path.abspath(cwd)
            if os.path.exists(abs_cwd):
                # 只传 --cwd 不会让 cwd 出现在空 mount namespace；必须显式 bind。
                cmd.extend(["-R" if self.cwd_read_only else "-B", abs_cwd])
            cmd.extend(["--cwd", abs_cwd])
        for key, value in sorted((env or {}).items()):
            cmd.extend(["--env", f"{key}={value}"])
        cmd.append("--")
        # **nsjail 用 `execve` 执行，不做 PATH 查找。**
        # 而 `guard_argv()` 要求的恰恰是"裸命令名"（白名单比对的是 basename），
        # 于是两条约束叠加起来，`run(["echo", ...])` 必然得到
        #   `execve('echo') failed: No such file or directory`
        # —— 后端"可用"却永远跑不起来，且只有真装了 nsjail 的机器才看得见。
        # 这里只把 argv[0] 换成绝对路径，白名单校验仍在 `guard_argv` 里做。
        resolved = list(argv)
        if resolved:
            exe = shutil.which(str(resolved[0]), path=BASE_ENV["PATH"])
            if exe:
                resolved[0] = exe
        cmd.extend(resolved)
        return cmd

    def run(self, argv: Sequence[str], *, cwd: str | None = None,
            timeout_ms: int | None = None,
            env: dict | None = None) -> dict:
        guard_argv(argv, self.policy)
        inner = list(argv)
        ms = int(timeout_ms if timeout_ms is not None else self.policy.timeout_ms)
        host_argv = self.build_argv(inner, cwd=cwd, timeout_ms=ms, env=env)
        self.last_host_argv = list(host_argv)

        started = now_ms()
        raw = self._execute(host_argv, timeout_ms=ms, env=dict(BASE_ENV), cwd=None)
        return self._result(inner, started, raw)


class NullBackend(_BaseBackend):
    """永远不可用、永远拒绝执行。

    用途：`BackendSelector` 全不可用时的返回值，以及
    「策略要求强隔离而环境不具备」时的显式失败。
    返回一个**会拒绝的后端**，好过返回 `None` 让调用方忘了判空。
    """

    name = "null"
    strength = "none"

    def available(self) -> bool:
        return self._note(False, "null backend 永远不可用：任何 run 都抛 SandboxUnavailable")

    def run(self, argv: Sequence[str], *, cwd: str | None = None,
            timeout_ms: int | None = None,
            env: dict | None = None) -> dict:
        raise SandboxUnavailable(
            "NullBackend 拒绝执行：没有可用的隔离后端（argv="
            f"{list(argv) if isinstance(argv, (list, tuple)) else argv!r}）")


# ══════════════════════════════════════════════════════════════
# 选择器
# ══════════════════════════════════════════════════════════════
_BACKEND_NAMES = ("subprocess", "docker", "nsjail", "null")


class BackendSelector:
    """按 `prefer` 顺序选第一个 `available()` 的后端。

    * 全不可用 → 返回 `NullBackend`（**不抛错**：选不出后端是常态，
      该由上层结合 `require_backend` 决定是拒绝还是降级 —— 选择器不替上层做决定）。
    * `report()` 必须能解释**每个**后端为什么不可用：运维看到的应该是
      `docker info failed: exit 1`，而不是一句「docker 不可用」。
    * 确定性：`prefer` 相同 → `pick()` 结果相同；后端实例与探测结果缓存，
      不会两次 pick 之间悄悄改主意。
    """

    def __init__(self, *, prefer: Sequence[str] = DEFAULT_PREFER,
                 probe: Callable[[str], bool] | None = None,
                 policy: SandboxPolicy | None = None) -> None:
        self.prefer: tuple[str, ...] = tuple(prefer) if prefer else DEFAULT_PREFER
        self.probe = probe
        self.policy = policy
        self._built: dict[str, _BaseBackend] = {}
        self._null = NullBackend(policy=policy, probe=probe)

    # ── 构造后端（惰性、缓存）────────────────────────────────
    def _build(self, name: str) -> _BaseBackend | None:
        key = str(name).strip().lower()
        if key in self._built:
            return self._built[key]
        backend: _BaseBackend | None
        if key == "subprocess":
            backend = SubprocessBackend(policy=self.policy, probe=self.probe)
        elif key == "docker":
            backend = DockerBackend(policy=self.policy, probe=self.probe)
        elif key == "nsjail":
            backend = NsjailBackend(policy=self.policy, probe=self.probe)
        elif key == "null":
            backend = NullBackend(policy=self.policy, probe=self.probe)
        else:
            backend = None
        if backend is not None:
            self._built[key] = backend
        return backend

    def candidates(self) -> list[_BaseBackend]:
        """`prefer` 里所有**已知**后端（未知名字不进列表，进 report）。"""
        out: list[_BaseBackend] = []
        for name in self.prefer:
            backend = self._build(name)
            if backend is not None:
                out.append(backend)
        return out

    # ── 选择 ──────────────────────────────────────────────────
    def pick(self) -> _BaseBackend:
        for backend in self.candidates():
            if backend.available():
                return backend
        return self._null

    def pick_or_refuse(self, policy: SandboxPolicy | None = None) -> _BaseBackend:
        """选一个后端，并**当场**按策略校验强度（fail-closed）。

        与 `pick()` 的区别就是这一句 `assert_strength`：
        `pick()` 允许降级，`pick_or_refuse()` 不允许。
        """
        pol = policy if policy is not None else self.policy
        backend = self.pick()
        if pol is not None:
            assert_strength(backend, pol)
        return backend

    # ── 自报 ──────────────────────────────────────────────────
    def report(self, *, refresh: bool = False) -> list[dict]:
        """`[{"name","strength","available","reason"}]` —— 每个 prefer 项一条。

        未知后端名也会出现（`strength="unknown"`, `available=False`），
        因为配置里拼错的 `"gvisor"` 必须可见，不能被静默丢弃。
        """
        rows: list[dict] = []
        for raw_name in self.prefer:
            key = str(raw_name).strip().lower()
            backend = self._build(raw_name)
            if backend is None:
                rows.append({
                    "name": str(raw_name),
                    "strength": "unknown",
                    "available": False,
                    "reason": f"unknown backend name: {raw_name!r}"
                              f"（已知 {sorted(_BACKEND_NAMES)}）",
                })
                continue
            if refresh:
                backend.reset()
            ok = backend.available()
            rows.append({
                "name": backend.name,
                "strength": backend.strength,
                "available": bool(ok),
                "reason": backend.reason or ("available" if ok else "unknown reason"),
            })
        return rows

    def __repr__(self) -> str:                             # pragma: no cover
        return f"<BackendSelector prefer={self.prefer!r}>"


# ══════════════════════════════════════════════════════════════
# 统一入口：两道闸门 + 可用性 + 执行
# ══════════════════════════════════════════════════════════════
def run_guarded(backend: Any, argv: Sequence[str], *, policy: SandboxPolicy,
                cwd: str | None = None, timeout_ms: int | None = None,
                env: dict | None = None) -> dict:
    """执行一次命令，**先把两道闸门走完**，任何一道不过就拒绝。

    顺序固定：
      1. `guard_argv`     —— 形状/白名单/元字符                  → ValueError / PermissionError
      2. `backend.available()`                                   → SandboxUnavailable
      3. `assert_strength` —— `policy.require_backend` 不满足     → SandboxStrengthUnmet
      4. `backend.run`    —— 超时                                → SandboxTimeout

    强制点：执行时把 `backend.policy` 临时设为本函数的 `policy`，
    确保「闸门用的策略」与「执行时的 rlimit/截断策略」是同一份，
    不会出现「按 A 策略放行、按 B 策略执行」的双标（结束时恢复原值）。
    """
    if not isinstance(policy, SandboxPolicy):
        raise TypeError(f"policy 必须是 SandboxPolicy，收到 {type(policy).__name__}")
    guard_argv(argv, policy)
    if not backend.available():
        raise SandboxUnavailable(
            f"后端 {getattr(backend, 'name', '?')} 不可用："
            f"{getattr(backend, 'reason', '') or '未知原因'}")
    assert_strength(backend, policy)

    original = getattr(backend, "policy", None)
    try:
        if isinstance(backend, _BaseBackend):
            backend.policy = policy
        return backend.run(argv, cwd=cwd, timeout_ms=timeout_ms, env=env)
    finally:
        if isinstance(backend, _BaseBackend):
            backend.policy = original if original is not None else policy
