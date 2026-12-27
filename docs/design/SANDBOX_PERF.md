# 沙箱后端性能实测（2026-12-27）

范围：P2-A 顺序 + P2 并发。工作负载固定为 `backend.run(["echo", "ok"])`，一次运行一个命令。
顺序部分每个 case 先 warm-up 2 次（不计入），再顺序执行 **50** 次；记录调用方的
`time.perf_counter()` 墙钟耗时。p50/p95 使用 nearest-rank，原始样本在
[`sandbox_perf_2026-12-27.json`](sandbox_perf_2026-12-27.json)。

并发部分在 WSL2 下用 `ThreadPoolExecutor` 跑 4/8 并发，每个配置 **200** 次、
warm-up 2 次，重复 3 轮；Docker 使用 PR #9 的默认硬化配置。原始三份样本在
[`sandbox_perf_concurrency_2026-12-27.json`](sandbox_perf_concurrency_2026-12-27.json)。

## 环境

| 项 | 值 |
|---|---|
| Windows | Windows 11 专业版 `10.0.26300.0`；Python `3.12.11` |
| Docker Desktop | `4.47.0 (206054)`；Docker Engine `28.4.0`，runc `1.2.5` |
| WSL2 | Ubuntu `22.04.5 LTS`；内核 `6.18.58.1-microsoft-standard-WSL2`；glibc `2.35` |
| WSL Python / venv | `3.12.13` |
| nsjail | `d86985bdfbf28669d56418ca09d99d994df70885`；Kafel `20231004-19-gdf38168` |
| 镜像 | `python:3.11-alpine`（amd64） |

## 结果（ms）

| case | n | mean | p50 | p95 | max |
|---|---:|---:|---:|---:|---:|
| Windows subprocess (`cmd /c echo ok`) | 50 | 16.759 | 16.545 | 18.196 | 21.776 |
| Windows Docker Desktop | 50 | 354.087 | 323.741 | 505.860 | 1158.921 |
| WSL2 subprocess (`echo ok`) | 50 | 3.018 | 3.030 | 3.842 | 4.001 |
| WSL2 Docker Desktop | 50 | 251.000 | 236.043 | 313.765 | 425.098 |
| WSL2 nsjail 默认策略 | 50 | 5.680 | 5.514 | 6.830 | 7.417 |
| WSL2 nsjail strict allowlist | 50 | 5.320 | 5.260 | 6.194 | 6.885 |

全部 case 50/50 成功，exit 0、stdout 含 `ok`、失败数 0。

## 并发 4/8（WSL2，200 次/轮 × 3 轮）

工作负载仍为 `echo ok`；下表为三轮中位数，括号内是三轮最小–最大吞吐。
每轮 200/200 成功、无失败。

| 后端 | 并发 | 吞吐中位数（ops/s） | 范围（ops/s） | 延迟 p50 / p95（ms，中位数） |
|---|---:|---:|---:|---:|
| WSL2 subprocess | 4 | 381.63 | 237.23–436.24 | 9.92 / 16.30 |
| WSL2 subprocess | 8 | 385.26 | 334.36–428.12 | 19.81 / 32.13 |
| WSL2 Docker | 4 | 10.46 | 8.35–14.38 | 367.36 / 476.46 |
| WSL2 Docker | 8 | 17.95 | 15.68–21.19 | 433.99 / 547.44 |
| WSL2 nsjail 默认 | 4 | 372.75 | 214.33–550.17 | 8.57 / 22.01 |
| WSL2 nsjail 默认 | 8 | 577.11 | 435.07–656.60 | 13.24 / 17.99 |
| WSL2 nsjail strict | 4 | 491.52 | 324.61–580.96 | 6.79 / 14.93 |
| WSL2 nsjail strict | 8 | 607.84 | 392.70–666.26 | 12.29 / 19.21 |

并发场景下 Docker 启动仍是主要成本；subprocess/nsjail 吞吐随轮次上升
（warm cache / Docker Desktop 调度），因此同时给出三轮范围。Docker 4→8
并发吞吐约 1.7×；nsjail 两组 4→8 并发吞吐也明显上升，但 nsjail 默认与 strict
的差异被本轮抖动淹没，不能据此得出 strict 更快/更慢的结论。

## 观察

- 容器启动是主要成本：Docker Desktop 比 nsjail 慢约 40–60 倍；Windows 侧
  Docker 的 p95 和 max 受 Docker Desktop 冷启动/调度抖动影响更明显。
- nsjail 默认策略与 strict allowlist 的本机差异约 0.36ms（均值），低于本机
  抖动级别；strict 的主要成本是策略维护，而不是 echo 的执行延迟。
- Windows subprocess 使用 `cmd /c` 并显式传入 Windows PATH（SandboxBackend 的
  默认 `BASE_ENV` 是 POSIX 风格）；它衡量的是 Windows 进程创建 + cmd 开销，
  不应与 WSL2 的 `/bin/echo` 直接等价比较。

## 限制

- 单机、warm image；顺序与 4/8 并发均已测，但并发数据只有 3 轮、每配置 200 次，且受 WSL2/Docker Desktop 调度抖动影响，绝对吞吐不应当作 SLA。
- 只测 `echo ok`；Python/git 等更重的子进程、不同镜像、不同内核/glibc 可能
  改变绝对数值。
- Docker Desktop 的性能受宿主负载和缓存影响；这些数字是本次环境样本，不是
  生产 SLA。
