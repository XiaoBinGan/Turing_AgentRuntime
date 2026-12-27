# 沙箱后端 Windows / WSL2 实测（2026-12-25）

基线：`main` @ `f1fb96f2ef5a20083558d4a7e11ea1dca1e37c7f`。
所有数字来自本次实际执行；没有 Docker / nsjail 的机器不会复现下面这些真实执行结果。

## 环境

| 项 | 值 |
|---|---|
| Windows | Windows 11 专业版，版本 `10.0.26300.0`；PowerShell `5.1.26100.9818` |
| Docker Desktop | `4.47.0 (206054)`；Docker Engine / Client `28.4.0`，API `1.51`；containerd `1.7.27`，runc `1.2.5` |
| Docker 镜像 | `python:3.11-alpine`，ID `sha256:0d95aae90526657ded576825fc782a346e8d3adad0fc93968e36513a2caadeeb`，amd64 |
| WSL | `3.0.5.0`；默认 WSL2；Ubuntu `22.04.5 LTS`；内核 `6.18.58.1-microsoft-standard-WSL2` |
| Windows Python | 3.12.11，仓库内 `.venv` |
| WSL Python | 仓库 `.venv` 为 3.12.13（uv 安装）；`nsjail` 探针用系统 Python 3.10.12 |
| nsjail | `google/nsjail` commit `d86985bdfbf28669d56418ca09d99d994df70885`，安装到 `/usr/local/bin/nsjail` |

环境备注：

- 初始 Docker Desktop 未启动，且 `python:3.11-alpine` 不在本地；启动后从可达镜像站
  `docker.m.daocloud.io/library/python:3.11-alpine` 拉取并 `docker tag` 成本地
  `python:3.11-alpine`。
- 宿主 WinHTTP 代理原为已失效的 `127.0.0.1:7890`，Docker Desktop 通过它访问
  registry 时报 `connectex: No connection could be made`；本次在 Windows 侧执行了
  `netsh winhttp reset proxy`（原值保存在本地 `docker-winhttp-proxy-before.txt`）。
- nsjail 按题目给的依赖与 `make -j` 编译时，因 Ubuntu 22.04 的
  `/usr/include/linux/sched.h` 缺少 `PR_SCHED_CORE_SCOPE_THREAD_GROUP` 宏而失败：
  `contain.cc:176: error: 'PR_SCHED_CORE_SCOPE_THREAD_GROUP' was not declared in this scope`。
  追加 `USER_DEFINES=-DPR_SCHED_CORE_SCOPE_THREAD_GROUP=1` 后编译成功。

## 基线测试

| 环境 | 沙箱三件套 | 全量 / verify.sh |
|---|---|---|
| WSL2 Ubuntu（改动前） | `Ran 87 tests ... OK` | `verify.sh`：`Ran 2470 tests`，10 道门禁全绿 |
| WSL2 Ubuntu（P1 硬化/cwd 后） | `Ran 113 tests ... OK (skipped=7)` | `verify.sh`：`Ran 2496 tests`，10 道门禁全绿 |
| Windows 原生（改动前） | `Ran 87 tests`：18 failures / 12 errors / 1 skipped | 未作为 Linux 基线 |
| Windows 原生（P1 硬化/cwd 后） | `Ran 113 tests`：0 failures / 0 errors / 31 skipped | `Ran 2496 tests`：0 failures / 0 errors / 46 skipped；`check_readme_facts` 9/9 通过 |

Windows 原生原有失败来自测试本身使用 POSIX 语义（外部 `echo`、`/bin/echo`、`sleep`、
`/tmp`、POSIX 进程组、SIGKILL 等）。P0 适配后 Windows 原生全量为
`0 failures / 0 errors / 41 skipped`；跳过的是明确标注的 POSIX-only 用例
（沙箱 26、MCP 生命周期 6，其余为 SIGKILL/只读目录/可选依赖等），
POSIX 环境下仍照常执行。
WSL 默认 `skipped=2` 是 `TURING_DOCKER_E2E=1` 与 `TURING_NSJAIL_SECCOMP_E2E=1`
两个 opt-in 真跑用例；在 WSL2 均已实际执行通过（Docker 超时 1.820s；nsjail
seccomp 0.084s）。

## Windows 原生测试适配（P0）

在 main `ab58382` 上复现 Windows 原生全量：`Ran 2484 tests`，22 failures / 85 errors / 6 skipped。
分类后的处理：

- **文件编码**：`test_ops_endpoints.py`、`test_optional_planes.py` 的临时
  Python/YAML 用 `write_text(..., encoding="utf-8")`，避免 Windows 默认 GBK 让
  UTF-8 加载器报 `UnicodeDecodeError`。
- **SQLite teardown/排序**：`test_sqlite_store.py` 临时目录用
  `TemporaryDirectory(ignore_cleanup_errors=True)`；跨实例按 `saved_at` 排序的
  用例插入 20ms 间隔，避免 Windows 时间戳分辨率让两条记录同秒。
- **路径比较**：`test_store_env.py` 用 `Path(...)` 归一化后再比较，兼顾 Windows
  路径分隔符。
- **POSIX-only 显式跳过**：`TestSubprocessBackend` 与依赖外部 `echo`/进程组/
  rlimit 的沙箱用例、`TestNsjailBackend` 的 `/usr` 挂载 argv 断言、MCP transport
  的 SIGKILL/生命周期用例、SQLite 的 SIGKILL 断电用例、store 的只读目录用例、
  optional-plane 的 `sandbox_run` echo 用例。每个 skip 都带可读 reason；POSIX
  环境下断言照常执行。
- **跨平台夹具**：`test_release_090.py` 的 scripted sandbox 改用
  `git --version`；`test_quality.py` 的 span 耗时断言前 sleep 2ms；Windows
  上均为真实执行。
- **脚本编码**：`scripts/check_readme_facts.py` 读 `requirements-core.txt` 改用
  UTF-8，Windows 上 `check_readme_facts` 9/9 通过。

验收结果：Windows 原生全量 `Ran 2484 tests ... OK (skipped=41)`；沙箱三件套
`Ran 101 tests ... OK (skipped=26)`；`check_readme_facts` 9 项全通过；
WSL2 `verify.sh` 仍为 2484 tests / 10 道门禁全绿。产品默认行为不变，
`docs/index.html` 与 tag `v0.9.0` 保持原样。

## 可用性与 rlimits

`available()` / `reason` 为后端实例实际返回值：

| 平台 | SubprocessBackend | DockerBackend | NsjailBackend | NullBackend |
|---|---|---|---|---|
| macOS 0.9.0（任务提供） | true / `process` | true / `container` | false（无 Linux namespace/seccomp） | false / `none` |
| Windows 最终 | true / `process` | true / `container` | false / `kernel`（not found in PATH） | false / `none` |
| WSL2 最终（Docker 集成 + nsjail 探针后） | true / `process` | true / `container`（`docker info ok（/usr/bin/docker）`） | true / `kernel`（`found in PATH + probe ok（/usr/local/bin/nsjail）`） | false / `none` |

Windows 最终 `reason`：

- subprocess：`always available（无外部依赖，但没有命名空间隔离）`
- docker：`docker info ok（C:\Program Files\Docker\Docker\resources\bin\docker.EXE）`
- nsjail：`not found in PATH`
- null：`null backend 永远不可用：任何 run 都抛 SandboxUnavailable`

Windows 初始状态下 Docker daemon 未启动，`docker version` 报
`open //./pipe/dockerDesktopLinuxEngine: The system cannot find the file specified`；
启动 Docker Desktop 并准备镜像后 Docker 才变为 true。WSL2 中 nsjail 初始未安装，
编译安装后变为 true；Docker 初始为 false（`Cannot connect to the Docker daemon at
unix:///var/run/docker.sock`），在 Docker Desktop 设置
`EnableIntegrationWithDefaultWslDistro=true`、`IntegratedWslDistros=["Ubuntu"]`
并重启后变为 true。

`enforceable_rlimits()` 实际探测：

| 平台 | RLIMIT_CPU | RLIMIT_CORE | RLIMIT_AS | RLIMIT_DATA |
|---|---|---|---|---|
| macOS 0.9.0（任务提供/模块文档） | true | true | false | false |
| Windows 最终 | false | false | false | false |
| WSL2 最终 | true | true | true | true |

Windows 没有 `resource` 模块，因此四项均为 false；WSL2 的真实子进程内四项都能
`setrlimit` 成功。

## Windows Docker Desktop 真实执行

公共 host argv 模板（每次 run 实际都由这一模板展开；`cidfile` / `name` 每次唯一）：

```text
["docker", "run", "--rm",
 "--cidfile", "C:\\Users\\Alben\\AppData\\Local\\Temp\\turing-docker-<tmp>\\container.cid",
 "--name", "turing-sbx-<12hex>",
 "--network=none", "--memory=<mem>", "--cpus=1",
 "-v", "C:\\Users\\Alben\\AppData\\Local\\Temp\\turing-sandbox-probe-7um84ry2:/work",
 "-w", "/work", "python:3.11-alpine", <容器内 argv...>]
```

| 场景 | cidfile tmp / name / mem | 容器内 argv | exit | stdout | stderr | 耗时（duration_ms；例外用外层 wall） |
|---|---|---|---|---|---|---|
| echo | `turing-docker-ffanf5_j` / `turing-sbx-e1f0600dc9e5` / `512m` | `["echo","hello"]` | 0 | `hello\n` | `""` | 276.788 |
| 非白名单 `sh` | 未构造/未启动 | `["sh","-c","id"]` | — | — | `PermissionError: executable 不在白名单: 'sh'` | 0.0（外层） |
| 元字符 | 未构造/未启动 | `["echo","hi;id"]` | — | — | `PermissionError: argv[1] 含 shell 元字符 [';']: 'hi;id'` | 0.0（外层） |
| timeout | `turing-docker-2lxuf5_4` / `turing-sbx-3b8afbc63b4d` / `512m` | `["python3","-c","__import__('time').sleep(30)"]` | — | partial `""` | partial `""`；抛 `SandboxTimeout` | 1141.0（外层） |
| max_output_bytes=64 | `turing-docker-epm3hi_0` / `turing-sbx-6632619807b3` / `512m` | `["python3","-c","print('x'*500)"]` | 0 | 64 个 `x`，`truncated=true` | `""` | 236.252 |
| cwd 读宿主文件 | `turing-docker-rl41fu0d` / `turing-sbx-97b2be735dc3` / `512m` | `["cat","probe.txt"]` | 0 | `host-file-via-cwd\n` | `""` | 214.047 |
| `--network=none` | `turing-docker-zqps8u_4` / `turing-sbx-9ee8ff36dcb2` / `512m` | `python3 -c` 连接 `1.1.1.1:80` | 1 | `""` | `OSError: [Errno 101] Network unreachable`（含 traceback） | 324.87 |
| cgroup 限制 | `turing-docker-tieg6rbv` / `turing-sbx-317782d392b6` / `512m` | 读 `memory.max` / `cpu.max` | 0 | `536870912 100000 100000\n` | `""` | 246.118 |
| OOM（64m 分配 128MiB） | `turing-docker-1bclz5ik` / `turing-sbx-372b789bd7db` / `64m` | `python3 -c` 分配并触碰 128MiB | 137 | `""` | `""` | 377.342 |

超时路径的清理记录（与上表 timeout 同一场）：

```text
docker kill 8c8b8ea4105bf5da43b2f11dad2268c796e450bd6e4ef261ed6d9bc039068387  -> exit 0
docker rm -f 8c8b8ea4105bf5da43b2f11dad2268c796e450bd6e4ef261ed6d9bc039068387 -> exit 0
  stderr: Error response from daemon: No such container: 8c8b8ea4...
```

`--rm` 在 `docker kill` 之后已自动删除容器，所以 `rm -f` 返回“无此容器”；随后
`docker ps -aq --filter name=^turing-sbx-...$` 输出为空，`docker inspect <name>`
退出 1（`No such object`）。该场没有留下孤儿容器。同一次真实 Docker 超时用例
（`TURING_DOCKER_E2E=1`，`test_sandbox_backends.TestDockerBackend.test_11i...`）
在 Windows 上 `Ran 1 test ... OK`，耗时 1.805s。

## WSL2 Docker Desktop 集成（第二轮）

Docker Desktop 设置保存为 `EnableIntegrationWithDefaultWslDistro=true`、
`IntegratedWslDistros=["Ubuntu"]`，备份为 `settings-store.json.bak-wsl-integration`；
重启后 WSL2 Ubuntu 内 `docker version` 显示 Client/Server 都是 28.4.0，镜像
`python:3.11-alpine` 在本地。

WSL2 内用同一 `DockerBackend` 真跑 9 个场景（`python3.12.13`）：

| 场景 | exit | stdout / stderr | 耗时 ms |
|---|---|---|---|
| echo `["echo","hello"]` | 0 | `hello\n` / `""` | 302.759 |
| 非白名单 `sh` | — | `PermissionError: executable 不在白名单: 'sh'` | 0.02（外层） |
| 元字符 `echo "hi;id"` | — | `PermissionError: argv[1] 含 shell 元字符 [';']` | 0.01（外层） |
| timeout（1s） | — | `SandboxTimeout`；kill/rm 后无孤儿容器 | 1153.77（外层） |
| `max_output_bytes=64` | 0 | 64 个 `x`，`truncated=true` | 243.847 |
| cwd 读宿主文件 | 0 | `host-file-via-cwd\n` / `""` | 236.422 |
| `--network=none` 连接 `1.1.1.1:80` | 1 | `""` / `OSError: [Errno 101] Network unreachable` | 347.682 |
| cgroup 限制 | 0 | `536870912 100000 100000\n` / `""` | 231.151 |
| OOM（64m 限 128MiB） | 137 | `""` / `""` | 396.008 |

超时清理：

```text
docker kill 25ce4860100ffb20d524d7420b68b6bb170154ecc32df314816dd764f4420fec -> exit 0
docker rm -f 25ce4860100ffb20d524d7420b68b6bb170154ecc32df314816dd764f4420fec -> exit 0
docker ps -aq --filter name=^turing-sbx-46a4d9b72527$ -> 空
docker inspect turing-sbx-46a4d9b72527 -> exit 1（No such object）
```

WSL2 内 `TURING_DOCKER_E2E=1` 的真实超时用例 `Ran 1 test ... OK`（1.820s）。
集成后 WSL2 沙箱三件套 `Ran 97 tests ... OK (skipped=1)`；全量 `verify.sh`
`Ran 2480 tests`，10 道门禁全绿。

## WSL2 nsjail 真实执行（第二轮，未启用 seccomp）

环境：Ubuntu 22.04.5 LTS / 内核 `6.18.58.1-microsoft-standard-WSL2`，`/usr/local/bin/nsjail`，
默认用户 `uid=1000(alben)`；`user.max_user_namespaces=337817`；
`kernel.unprivileged_userns_clone` 与 `kernel.apparmor_restrict_unprivileged_userns`
两个 sysctl 文件在本内核下不存在。`libseccomp.so.2` 允许加载 filter：`seccomp_load`
返回 0。

| 场景 | 身份 | available / run | exit | stdout | stderr | 耗时 |
|---|---|---|---|---|---|---|
| echo | uid 1000 | true；run 成功 | 0 | `ok\n` | `""` | 11.069 ms（result） |
| echo | uid 0（sudo） | true；run 成功 | 0 | `ok\n` | nsjail 提示“Process will be UID/EUID=0 ... root-level access” | 5.2 ms（外层） |
| `--iface_no_lo` 断网 | uid 1000 | run 到 Python 内 | 1 | `""` | `OSError: [Errno 101] Network is unreachable` | 19.932 ms |
| seccomp / NNP 查询（开启前） | uid 1000 | run 成功 | 0 | `0 1\n` | `""` | 15.463 ms |

非 root 的完整 host argv：

```text
["nsjail","--quiet","--disable_proc","--iface_no_lo","--time_limit","5",
 "--rlimit_as","512","--rlimit_cpu","10",
 "-R","/bin","-R","/usr","-R","/lib","-R","/lib64",
 "-R","/etc/ld.so.cache","-R","/dev/null",
 "--","/usr/bin/echo","ok"]
```

结论与限制：

- `NsjailBackend.available()` 现在在 PATH 命中后执行最小真实探针
  （`--quiet --disable_proc --iface_no_lo --time_limit 3` + 最小只读挂载 +
  `/bin/echo ok`），`exit 0` 且 stdout 含 `ok` 才返回 true，结果缓存。
  WSL2 实测 reason 为 `found in PATH + probe ok（/usr/local/bin/nsjail）`，
  `run(["echo","ok"])` exit 0（4.904 ms，stdout `ok\n`）。
- 权限失败模拟：把临时目录里的假 `nsjail` 放进 `search_path`，脚本以 255 退出并
  输出 `nsjail: userns disabled (simulated permission failure)`；`available()` 返回
  false，reason 为 `probe failed: exit 255: nsjail: userns disabled
  (simulated permission failure)`。
- `NsjailBackend` 默认启用 Kafel seccomp：`DEFAULT ALLOW` + `ERRNO(1)` 阻断
  mount/umount/ptrace/unshare/bpf/keyctl/io_uring 等 32 个高危 syscall；默认白名单
  命令需要的 syscall 放行。`seccomp_policy=None` 可关闭；`available()` 探针带同一
  策略，Kafel 拒绝时直接 false 并在 reason 中保留编译错误首行。
- 当前策略是「最小拒绝」而不是按命令裁剪的严格 allowlist；需要更严格隔离时通过
  `seccomp_policy=` 传入自己的 Kafel 策略。
- Docker Desktop WSL 集成开启后，WSL2 内 Docker 后端已为 true；Windows 宿主侧
  DockerBackend 的实测结果保持不变。

## WSL2 nsjail seccomp（第三轮）

默认策略 `NSJAIL_SECCOMP_POLICY`：

```text
ERRNO(1) { mount, umount, pivot_root, chroot, unshare, setns, ptrace,
 process_vm_readv, process_vm_writev, reboot, kexec_load, kexec_file_load,
 init_module, finit_module, delete_module, swapon, swapoff, bpf, perf_event_open,
 keyctl, add_key, request_key, open_by_handle_at, userfaultfd, io_uring_setup,
 io_uring_enter, io_uring_register, mount_setattr, move_mount, fsmount, open_tree,
 name_to_handle_at } DEFAULT ALLOW
```

`available()` 探针和 `run()` 都带同一个 `--seccomp_string`。WSL2 实测：

| 项 | exit | stdout | stderr |
|---|---|---|---|
| `echo ok` | 0 | `ok\n` | `""` |
| `ls -1 /usr/bin` | 0 | 列表（`truncated=true`） | `""` |
| `cat /usr/lib/os-release` | 0 | Ubuntu 22.04.5 os-release | `""` |
| `python3 -c "print(1)"` | 0 | `1\n` | `""` |
| `grep --version` | 0 | `grep (GNU grep) 3.7...` | `""` |
| `git --version` | 0 | `git version 2.34.1\n` | `""` |
| seccomp / NNP / ptrace / unshare 查询 | 0 | `2 1\n-1 1\n-1 1\n` | `""` |

查询逐行含义：`PR_GET_SECCOMP=2`（filter 模式）、`NoNewPrivs=1`；`ptrace(PTRACE_TRACEME)`
返回 -1、errno=1（EPERM）；`unshare(CLONE_NEWUSER)` 返回 -1、errno=1（EPERM）。

关闭 seccomp 的对照（`seccomp_policy=None`）：`available()=true`，同一查询输出
`0 1\n0 0\n0 0\n`，即未启用 filter 时 ptrace/unshare 可成功。

无效策略 `seccomp_policy="DEFAULT BOGUS"`：`available()=false`，reason：

```text
probe failed: exit 255: [E][...] preparePolicy():213 Could not compile policy:
1:9: syntax error, unexpected IDENTIFIER
```

第三轮测试：沙箱三件套 `Ran 101 tests ... OK (skipped=2)`；`verify.sh`
`Ran 2484 tests`，10 道门禁全绿；`TURING_NSJAIL_SECCOMP_E2E=1` 的真实 WSL2
用例 `Ran 1 test ... OK`。

## P1：可选严格 seccomp allowlist

默认 `NSJAIL_SECCOMP_POLICY` 保持不变；新增 `NSJAIL_STRICT_SECCOMP_POLICY`，
通过 `NsjailBackend(seccomp_policy=NSJAIL_STRICT_SECCOMP_POLICY)` 显式选择。
策略的 syscall 名按运行架构由 `_nsjail_strict_seccomp_policy()` 选择：x86_64 是下面的
41 个名称；aarch64 / glibc 2.39 的实测变体（`faccessat` / `readlinkat` / `newfstat` 等）
见 [`SANDBOX_MAC_COLIMA_VERIFY.md`](SANDBOX_MAC_COLIMA_VERIFY.md)。
策略用 `DEFAULT ERRNO(1)`，只放行 41 个实测 syscall，并对 namespace 创建做参数过滤：

```text
DEFAULT ERRNO(1)
ERRNO(38) { clone3 }
ERRNO(1) { clone { (clone_flags & 0x7e020080) != 0 },
           unshare { (unshare_flags & 0x7e020080) != 0 }, setns }
ALLOW { access, arch_prctl, brk, clone, close, dup, execve, exit, exit_group,
        fadvise64, fcntl, futex, getcwd, getdents64, getegid, geteuid, getgid,
        getrandom, getuid, ioctl, lseek, mmap, mprotect, munmap, newfstatat,
        openat, pread64, prctl, prlimit64, read, readlink, rseq, rt_sigaction,
        set_robust_list, set_tid_address, sigaltstack, statfs, statx, sysinfo,
        unshare, write }
```

WSL2 实测（glibc 2.35 / Python 3.10.12 / git 2.34.1）：

| 项 | exit | 结果 |
|---|---|---|
| echo ok / ls -1 /usr/bin / cat /usr/lib/os-release | 0 | stdout 正确，stderr 空 |
| python3 -c "print(1)" / grep --version / git --version | 0 | stdout 正确，stderr 空 |
| seccomp query | 0 | `2 1\n-1 1\n-1 1\n`（Seccomp=2、NoNewPrivs=1、ptrace/unshare EPERM） |
| clone(CLONE_NEWUSER) | 1 | 子进程返回 `-1 errno=1 EPERM`（用 C 夹具实测） |
| clone(0) | 0 | 成功创建子进程 |
| clone3(CLONE_NEWUSER) | 1 | 返回 `-1 errno=38 ENOSYS`（无差别拒绝 clone3） |
| pthread_create | 0 | clone3 ENOSYS 后回退 clone(2)，`rc=0 joined=1` |
| unshare(CLONE_NEWUSER) | 1 | 返回 `-1 errno=1 EPERM` |

`available()` 探针使用同一策略；严格策略被 Kafel 拒绝时返回 false 并保留
`Could not compile policy` 首行。

限制：当前严格 profile 是 WSL2/glibc 2.35/上述工具版本下的受测集合，只覆盖
这些简单非交互调用；复杂 git 子命令、不同 libc 或额外挂载需要重测/扩展。Kafel
无法解引用 clone3 的 `struct clone_args *`，所以采用 clone3 全拒 + glibc 回退
clone(2) 的取舍；依赖 clone3 独有特性的程序会失败。`clone`/`unshare` 的
namespace flags 参数过滤已实测，`setns` 全拒。

x32 ABI 旁路已在 P3 修复：x86_64 默认策略补了 32 个 x32 对应编号、x32 clone
namespace flags 过滤与 x32 clone3 ENOSYS；aarch64 不加 x32 规则。严格 allowlist
本来就用 `DEFAULT ERRNO(1)`，未列出的 x32 syscall 默认被拒。详见下方 P3。

测试：沙箱 103 例（65+33+5，3 个 E2E 默认跳过）；全量 2486；WSL2 `verify.sh`
10 道门禁全绿。

## P2-B：Docker 孤儿容器 GC

`DockerBackend.run()` 给容器打 `turing.sandbox=1`、`turing.sandbox.run_id=<id>`、
`turing.sandbox.created_at=<epoch>` 标签，`--name` 与 run_id 同随机后缀。
新增 `prune_orphans(older_than_s=3600, dry_run=False)`：

- `docker ps -a --filter label=turing.sandbox=1` 查询，按 `.Labels` 解析创建时间；
- 只处理 `Exited`/`Dead`/`Created` 且超龄的容器；运行中、太新、缺时间戳的跳过；
- 执行 `docker rm <id>`（不带 `-f`），运行中的容器不会被误杀；
- daemon 不可达或单条 rm 失败记录在返回 dict，不抛异常、不覆盖原始超时；
- `dry_run=True` 只返回 candidates/skipped/errors；GC 由启动前或运维手动触发，不绑到每次 run。

真实 Docker E2E 在 Windows 与 WSL2 均通过：旧 `Exited` 带标签订容器被删除，
带同一标签的 `running` 容器保留。`TURING_DOCKER_GC_E2E=1` 用例两环境均 OK。

测试：沙箱 107 例（69+33+5，4 个 E2E 默认跳过）；全量 2490；WSL2 `verify.sh`
10 道门禁全绿。性能数据另见 `SANDBOX_PERF.md`。

## P3：x32 ABI 旁路修补

WSL2 内核 `/proc/config.gz`：`CONFIG_X86_X32_ABI=y`。x32 syscall 与 x86_64
共享 `AUDIT_ARCH_X86_64`，但编号带 `0x40000000` 位，原先只写原生 syscall 名的
`DEFAULT ALLOW` 规则会放行 x32 版本。修复：

- 新增 `_nsjail_seccomp_policy(machine=...)`：x86_64 在默认 denylist 中追加
  32 个 x32 对应编号（来自 `asm/unistd_x32.h`，不是简单 `nr | 0x40000000`；
  例如 x32 ptrace 为 `0x40000209`、process_vm_readv 为 `0x4000021b`）；
  另加 x32 `clone` 的 namespace flags 过滤（`0x40000038`，掩码 `0x7e020080`）
  和 x32 `clone3` → ENOSYS（`0x400001b3`）。aarch64 不加 x32 规则；
  默认原生 syscall 行为与 strict allowlist 不变。
- WSL2 实测：
  - 默认策略下 x32 `getpid` 返回当前 pid；x32 `unshare(CLONE_NEWUSER)`、
    x32 `ptrace(PTRACE_TRACEME)` 均返回 `-1 errno=1`；
  - x32 `clone(CLONE_NEWUSER)`：默认策略 `-1 errno=1`，关闭 seccomp 对照
    `ret=2 errno=0`；
  - x32 `clone3(CLONE_NEWUSER)`：默认策略 `-1 errno=38`（ENOSYS），关闭
    seccomp 对照 `ret=2 errno=0`；
  - 原生 `TURING_NSJAIL_SECCOMP_E2E=1` 与
    `TURING_NSJAIL_STRICT_SECCOMP_E2E=1` 回归均通过（默认/严格策略六命令仍 exit 0）。
- 测试：`test_13i` 验证 x86_64 加 x32 规则、aarch64 不加；`test_13j` 是
  `TURING_NSJAIL_X32_E2E=1` 门控的真实 WSL2 x32 unshare/ptrace 用例。
  沙箱 109 例（71+33+5，5 个 E2E 默认跳过）；全量 2492；`verify.sh` 10 道门禁全绿。
- 限制：未逐一执行全部 32 个 x32 编号的运行时用例（编号映射来自头文件，选测
  getpid/unshare/ptrace/clone/clone3）；默认策略仍允许原生 clone（行为不变），
  只对 x32 clone 做 namespace flags 过滤；x32 ABI 是遗留 ABI，长期建议关闭内核
  x32 支持或使用 strict allowlist。

## P1 安全硬化：Docker flags + nsjail cwd

### Docker 默认硬化

`DockerBackend(hardened=True)` 默认追加：
`--cap-drop=ALL`、`--security-opt no-new-privileges`、`--read-only`、
`--pids-limit=256`、`--user 1000:1000`、`--tmpfs /tmp:rw,noexec,nosuid,size=64m`。
`/work` 的 cwd bind 默认读写（唯一显式可写宿主路径）；
`cwd_read_only=True` 改为 `:ro`；`hardened=False` / `run_as_user=None` 是旧的
root/可写根/全 cap 行为，只用于排障或兼容。

WSL2 与 Windows Docker Desktop 真实 E2E（`TURING_DOCKER_HARDENING_E2E=1`）：
`uid=1000`、`CapEff=0000000000000000`、`NoNewPrivs=1`、`pids.max=256`；
写根文件系统返回 `30:Read-only file system`；`/tmp` 与 `/work` 可写；
`echo`、`python3 -c "print(1)"`、`ls`、`cat`、`grep` 基本调用 exit 0。
默认 `python:3.11-alpine` 镜像没有 `git`，BusyBox grep 不支持 `--version`，这两项
按镜像实际能力记录限制，未伪造通过。

macOS Docker Desktop 路径共享：cwd 必须位于 Docker Desktop 的文件共享路径
（具体路径由 Docker 设置决定）；默认 `/var/folders/...` 与 `/private/tmp` 不共享，
容器内 `/work` 会为空。macOS 复跑 E2E 时将 `TMPDIR` 指向该共享目录即可通过。

### nsjail cwd 与资源限制

- `build_argv` 现在对 cwd 显式 bind（默认 `-R` 只读；`cwd_read_only=False` 用
  `-B` 可写），再传 `--cwd`。WSL2 实测：只读 cwd 下 `cat` 成功、Python 写文件
  返回 `Read-only file system`；可写 cwd 下 Python 写文件成功
  （`TURING_NSJAIL_CWD_E2E=1`）。
- cgroup v2 评估：非 root 执行
  `nsjail --use_cgroupv2 --cgroup_mem_max 67108864 ...` 报
  `mkdir('/sys/fs/cgroup/NSJAIL...'): Permission denied`；root 下同一命令
  exit 0（`echo ok`）。默认后端保持非 root，因此保留 `--rlimit_as`（每进程
  地址空间软限制）；需要硬 cgroup 时由带 root/cgroup 委派的启动器显式启用。

测试：沙箱 113 例（75+33+5，7 个 E2E 默认跳过）；全量 2496；WSL2 `verify.sh`
10 道门禁全绿。

## 本次代码修复

`DockerBackend.run()`：

1. 每次运行使用临时 `--cidfile` 与唯一 `--name turing-sbx-<12hex>`；
2. 超时（`SandboxTimeout`）后读取 cidfile（短暂轮询），执行
   `docker kill <cid>` + `docker rm -f <cid>`；cidfile 未落盘时用唯一 name 兜底；
3. 清理是 best-effort，单条命令 5s 上限；失败记录在 `last_cleanup`，不覆盖原始
   `SandboxTimeout`；
4. 无论成功/失败都清理临时 cidfile 目录。

新增 5 个测试：cidfile/name 唯一性、cidfile 清理、kill/rm 失败不掩盖超时、
cidfile 缺失回退 name、真实 Docker 超时无孤儿（`TURING_DOCKER_E2E=1` 才执行）。
