# macOS Colima Linux VM：nsjail kernel 级后端实测（2026-12-27）

基线：远程 `main` @ `9f80a10d07f5ccb90d2f14d936adff27c0019db5`。
macOS 宿主实测已覆盖 process（SubprocessBackend）与 container（DockerBackend）；
本报告补齐 kernel 级（NsjailBackend）在 Linux VM 内的真实执行证据。所有数字均来自
本次实际运行；未运行的项目明确标注。

## 环境

| 项 | 值 |
|---|---|
| 宿主 | macOS arm64；Colima（macOS Virtualization.Framework，runtime docker，mountType virtiofs） |
| VM 发行版 | Ubuntu 24.04.4 LTS |
| VM 内核 / 架构 | `6.8.0-117-generic` / `aarch64` |
| glibc | `2.39-0ubuntu8.14` |
| Python | 系统 `/usr/bin/python3` 3.12.3 |
| nsjail | `google/nsjail` commit `d86985bdfbf28669d56418ca09d99d994df70885`，安装到 `/usr/local/bin/nsjail` |
| 构建 | `make -j4` 成功（Ubuntu 24.04 不需要 `USER_DEFINES`；Ubuntu 22.04 需 `-DPR_SCHED_CORE_SCOPE_THREAD_GROUP=1`） |
| 代码副本 | `$HOME/Documents/tmp/agent-runtime-9f80a10d`（从远程 main 9f80a10d 下载，VM 内经 `$HOME` 挂载可见） |

构建依赖：`build-essential git bison flex pkg-config libprotobuf-dev
libnl-3-dev libnl-route-3-dev libseccomp-dev libcap-dev protobuf-compiler
libprotobuf-c-dev protobuf-c-compiler`。

## 可用性

| 身份 | `NsjailBackend().available()` | reason |
|---|---|---|
| 普通用户 uid=504 | false | `probe failed: exit 255: [E] ... buildMountTree():706 mount('/', MS_REC|MS_PRIVATE): Permission denied` |
| root（sudo） | **true** | `found in PATH + probe ok（/usr/local/bin/nsjail）` |

结论：Colima VM 中 nsjail 需要 root（普通用户 mount namespace 被拒绝）。
`run(["echo","ok"])` 以 root 实测：exit 0、stdout `ok\n`、backend `nsjail`、
strength `kernel`；stderr 有 nsjail 的 `[W] Process will be UID/EUID=0 ... root-level
access ...` 警告（root 运行预期）。macOS 宿主原生仍然没有 Linux namespace/seccomp，
只能通过 Linux VM 执行。

## seccomp 实测（root，策略与探针均在 `NsjailBackend` 内选择）

### 默认策略 `NSJAIL_SECCOMP_POLICY`（最小拒绝）

六条白名单命令与探针均 exit 0：

| 命令 | stdout / 说明 |
|---|---|
| `echo ok` | `ok\n` |
| `ls -1 /usr/bin` | 正常列表；`truncated=true`（`max_output_bytes=4096`） |
| `cat /usr/lib/os-release` | Ubuntu 24.04.4 LTS |
| `python3 -c "print(1)"` | `1\n` |
| `grep --version` | `grep (GNU grep) 3.11` |
| `git --version` | `git version 2.43.0` |
| seccomp 查询 | `2 1\n-1 1\n-1 1`（Seccomp=2、NoNewPrivs=1、ptrace/unshare EPERM） |

### 严格策略 `NSJAIL_STRICT_SECCOMP_POLICY`

同样六条命令全部 exit 0，seccomp 查询同为 `2 1\n-1 1\n-1 1`。
额外 C 夹具 `clone_probe`（strict 策略下执行）实测：

```text
clone_newuser rc=-1 errno=1        # clone(CLONE_NEWUSER) 被 namespace flags 过滤拒绝
clone_plain rc=2 errno=0           # clone(SIGCHLD) 正常
clone3_newuser rc=-1 errno=38      # clone3 统一 ENOSYS
pthread_create rc=0 joined=1       # glibc 回退 clone(2) 后线程正常
unshare_newuser rc=-1 errno=1      # unshare(CLONE_NEWUSER) 被拒绝
```

因此 PR_GET_SECCOMP=2、PR_GET_NO_NEW_PRIVS=1、ptrace EPERM、unshare(CLONE_NEWUSER)
EPERM、clone(CLONE_NEWUSER) EPERM、clone3 ENOSYS、pthread 回退可用均在 aarch64
Colima VM 上实测通过。

无效策略 `seccomp_policy="DEFAULT BOGUS"`：`available()=false`，reason 为
`probe failed: exit 255: [E] ... Could not compile policy: 1:9: syntax error, unexpected IDENTIFIER`
（已从 stderr 的 `[W]` root 警告之后选择首个 `[E]/[F]` 行）。

## aarch64 / glibc 2.39 的差异与修复

严格 allowlist 在 x86_64 / WSL2（glibc 2.35）的 syscall 名不能直接用于 aarch64：

- Kafel aarch64 syscall 表没有 `access`、`arch_prctl`、`readlink`，首次编译报
  `Could not compile policy: 4:9: Undefined identifier 'access'`。
- 改为按 `platform.machine()` 选择 `_nsjail_strict_seccomp_policy()`：
  x86_64 保持原 41 个名称；aarch64 使用 44 个名称，替换为
  `faccessat` / `faccessat2`、`readlinkat`、`newfstat`（Kafel 对 aarch64 fstat 的命名），
  去掉 x86 专属 `arch_prctl`，并加入 `rt_sigprocmask` / `writev`。
- 初始 aarch64 版本在 glibc 2.39 动态加载时仍被 `fstat` 与 `writev` EPERM 拒绝
  （strace 观察到 `fstat(3, ...) = -1 EPERM`）；补入后再次因 Kafel 名称差异报
  `Undefined identifier 'fstat'`，最终改用 `newfstat` 后全套通过。
- `NsjailBackend.available()` 的失败 reason 现在跳过 nsjail 的 `[W]` 警告行，
  优先取 `[E]/[F]` 错误行；否则 root 运行时的 UID/EUID 警告会把
  `Could not compile policy` / mount 权限错误隐藏掉（本次实际踩到）。

## 测试与验证

VM 内（root，带真实 seccomp E2E）：

```text
sudo env TURING_NSJAIL_SECCOMP_E2E=1 TURING_NSJAIL_STRICT_SECCOMP_E2E=1 \
  /usr/bin/python3 -m unittest tests.test_sandbox_backends -v
Ran 69 tests ... OK (skipped=2)   # 跳过的是需显式开关的 Docker E2E/GC 用例
```

- `test_13f_real_nsjail_seccomp_e2e`：通过
- `test_13h_real_nsjail_strict_seccomp_e2e`：通过
- 默认与严格策略的六命令、seccomp 查询、C 夹具 clone/clone3/pthread/unshare 均通过

宿主（同步后的当前工作树）验证：`./verify.sh` 全绿，2490 tests、10 道门禁、
11/11 场景、80/80 断言；沙箱三件套 107 tests（69+33+5）通过。

## 限制

- Colima VM 里普通用户执行 nsjail 会因 mount namespace 权限失败；必须用 root/sudo，
  或在目标 Linux 环境显式配置允许 unprivileged userns 与 AppArmor 策略。
- 严格 allowlist 只覆盖简单非交互的六条命令和当前 glibc/工具版本；不同 aarch64
  发行版、glibc、coreutils/git 版本可能需要扩展 syscall 集合。
- `ls -1 /usr/bin` 输出超过 4096 字节会被截断（`truncated=true`）；root 运行时
  nsjail 的 UID/EUID 警告保留在 stderr。
- 本报告不改变 `docs/index.html` 官网首页，也不移动 `v0.9.0` tag。
