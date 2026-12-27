# Windows 原生 kernel 级沙箱评估（2026-12-27）

结论：**Windows 原生目前没有与 Linux nsjail 等价、可直接替换的 kernel 级后端。**
现有路线保持：

- Windows 原生：`SubprocessBackend`（process 级，无隔离）+ `DockerBackend`（container 级）；
- kernel 级：WSL2 + `NsjailBackend`；
- Job Object 可作为 `SubprocessBackend` 的资源/生命周期加固，但不是安全隔离边界；
- AppContainer 是 Windows 原生隔离的可行方向，但需要独立的进程启动、ACL、
  capability 与网络策略工程，不建议在本轮直接实现。

## 1. Job Object

微软文档把 Job Object 定义为“把一组进程作为单元管理”的对象，可设置工作集、
CPU 速率、进程数、时间限制，终止整棵进程树，支持 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`
和嵌套 Job。它的职责是**资源管理、进程树约束、生命周期清理**。

它不提供：

- 文件系统/注册表视图隔离；
- 网络命名空间或网络访问控制；
- 用户/凭据隔离；
- 独立内核命名空间或 syscall 过滤。

因此 Job Object 只能算 process 级的资源与清理强化，不能称为 kernel 级沙箱。
若后续需要强化 `SubprocessBackend`，可评估用它补齐超时杀进程树、内存/进程数
上限和父进程退出清理；这不会改变“同 uid、同文件系统、同网络”的隔离事实。

来源：[Microsoft Learn — Job Objects](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects)。

## 2. AppContainer

微软的 AppContainer isolation 文档明确覆盖：凭据隔离、设备隔离、文件/注册表
访问控制、网络隔离（Internet / Intranet / server 能力）、进程隔离、窗口隔离，
通过 least-privilege 和 capability 授权限制应用可访问资源。[1]

工程上它比 Job Object 更接近“隔离后端”，但仍需：

- 用 `CreateAppContainerProfile` / 派生 AppContainer SID 建立容器身份；
- 为 cwd、Python 运行时、依赖 DLL/配置文件逐项授予 ACL；
- 以 `SECURITY_CAPABILITIES` / `PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES`
  启动子进程，处理 stdio、控制台、环境变量、退出码；
- 决定网络 capability（默认不给；需要时显式授予）；
- 处理子进程/线程、临时目录、崩溃清理和 Windows 版本/权限差异；
- 对 AppContainer 下 Python 启动做真实 POC（文件、网络、子进程、退出码、错误
  输出均需验证）。

它的语义与 Linux namespace + seccomp 不同：不是通过 `/proc`、mount namespace
或 syscall 过滤实现，而是基于 AppContainer SID/capability 的 Windows 安全边界。
可行，但工程量明显大于给现有 DockerBackend 加 flags；本轮只给结论，不做实现。

来源：[Microsoft Learn — AppContainer isolation](https://learn.microsoft.com/en-us/windows/win32/secauthz/appcontainer-isolation)。
相关：AppContainer for legacy apps（微软文档中的旧应用适配说明）。

## 3. 其他 Windows 方案

- **Windows Sandbox / Hyper-V 容器**：提供 VM 级隔离，强度高于进程级，但启动
  成本、镜像/分发、运维复杂度都明显更高，不适合作为每个 `echo` 命令的默认后端；
  如有强隔离需求，可作为独立后端评估。
- **Windows 原生 Docker**：当前 DockerBackend 已提供 container 级隔离；Docker
  Desktop 依赖 WSL2/Hyper-V 时，内核仍是 Linux VM，不是“Windows 原生 kernel”。

## 4. 建议

1. 当前产品路线保持：Windows 原生 process/container，kernel 级走 WSL2 nsjail。
2. 若只需强化资源/清理：优先评估 Job Object 加入 `SubprocessBackend`。
3. 若必须“不依赖 WSL/Docker 的 Windows 原生隔离”：单独立项 AppContainer POC，
   先验证 Python 运行时、cwd ACL、stdio、网络默认拒绝和进程树清理，再谈 backend。
4. 在 POC 通过前，不把 AppContainer 写成已支持的后端或已具备 kernel 级隔离。
