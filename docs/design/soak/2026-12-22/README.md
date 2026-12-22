# 48 小时 soak：原始证据（2026-12-22 / 0.9.0）

这次 48h soak 跑在本机 macOS（243 当时不可达：SSH 超时且 Tailscale 为 Logged out）。
负载使用 **scripted LLM**、**MemoryStore** 与 8 个 worker；**不是真实模型评测**，
`p95` 与吞吐不能当作真实模型延迟或平台分数。审批覆盖由
`AGENT_RUNTIME_SCRIPTED_TOOL=sandbox_run` 夹具触发（T2 工具调用 → 挂起 → resume），
不是模型自主选择工具。

## 配置

| 项 | 值 |
|---|---|
| 命令 | `scripts/soak_mixed.py --minutes 2880 --workers 8 --sample-s 15 --restart-at 0.5` |
| 时长 / worker | 48h（2880 分钟）/ 8 |
| 重启 | 总时长 50% 处（24h）一次 |
| Store | MemoryStore（避免 SQLite WAL checkpoint 写放大） |
| 审批夹具 | `AGENT_RUNTIME_SCRIPTED_TOOL=sandbox_run`、`ARGS={"argv":["echo","soak"]}` |
| TTL / 扫描 | `TOMBSTONE_TTL_S=120`、`PENDING_TTL_S=60`、`SWEEP_S=15` |
| 日志 | 服务端日志轮转 16 MB × 3；驱动写 `progress.json` / `samples.jsonl` |
| 产物目录 | 本机 `$HOME/Documents/tmp/turing-soak-results-2/`（第一轮为 `.../turing-soak-results/`） |

## 两轮记录（如实）

| 指标 | 第 1 轮（修复前，判定失败） | 第 2 轮（2026-12-22，通过） |
|---|---|---|
| 原始结果（仓库内副本） | [result-failed.json](result-failed.json) | [result.json](result.json) |
| 请求数 | 154,757,690 | **259,355,114** |
| errors | 37,908 条 `connection_error` 等 | `{}` |
| connection_errors | 37,908 | **0** |
| restart_window_errors | 6（单列） | **0**（单列） |
| shutdown_window_errors | 8（单列） | **0**（单列） |
| unexpected | 20 条（connection_error） | `[]` |
| error_rate | 0.000245 | **0.0** |
| cross_tenant_leaks | 0 | 0 |
| approval_covered | true | true |
| approval_suspended | 9,191,141 | 15,412,488 |
| p95（scripted LLM） | 12.4 ms | 12.6 ms |
| restarted / gen | true / gen=2 | true / gen=2 |
| server_crashes | 0 | 0 |
| final_inflight | 0 | 0 |
| store_entries | first 23,395 / last 54,403 / max 180,225 | first 21,078 / last 132,727 / max 170,181 |
| RSS（同代，MB） | first 243.0 / last 231.8 / growth 0.0 | first 210.9 / last 303.6 / growth 0.0 |
| time_wait_max | 0 | 0 |
| throttle_preflight | true | true |

## 第 1 轮为什么失败，以及修了什么

### 1) Dispatcher 无界容器（服务端内存）

进程级 `Dispatcher` 被所有回合共享：

- `trace_log`、`denied_log` 原为无界 list；每次 `invoke` 都 append，挂起/拒绝也会写。
- `_turn_calls` 以 `(turn_id, name)` 为键，回合结束后从不清理。
- 第一轮 9.19M 次挂起回合对应数百万条常驻记录，服务端 RSS 峰值约 2.4 GB。

修复：

- `plane/tool.py`：`trace_log` / `denied_log` → `deque(maxlen=4096)`；
  `stats()` 的 `calls` / `kinds` 改用独立累计计数（不因窗口截断丢语义）；
  `_turn_calls` 改为 `turn_id → {tool: used}`，新增 `release_turn(turn_id)`，
  并保留 4096 turn 的兜底淘汰。
- `core/loop.py`：`Loop.run()` / `Loop.resume()` 的 `finally` 释放当前 turn 计数。
- 新增 `tests/test_dispatcher_resource_bounds.py`（5 条回归）。

### 2) soak 驱动 `Stats.lat` 无界 + `p95()` 锁内排序（连接错误）

- `Stats.lat` 原为无界 list，保存全量延迟样本，驱动 RSS 持续增长。
- 每 15s 采样时在持有 `Stats.lock` 的情况下 `sorted(self.lat)`；样本增长后排序
  超过 5s，8 个 worker 全部卡在 `Stats.add()`；服务端按默认 keep-alive 空闲超时
  关闭连接，锁释放后 8 个 worker 同时复用旧连接报错 → 每周期固定 8 条
  `connection_error`，第一轮累计 37,908 条。
- 修复：`Stats.lat` → `deque(maxlen=200_000)`；`p95()` 锁内只做快照、排序在锁外；
  连接失败退避 `time.sleep(0.05)` 移出 `Stats.lock`。

## 口径与限制

- **scripted LLM**：所有 p95 是 scripted LLM 口径，不是真实模型延迟或平台分数。
- **MemoryStore**：进程内、不跨重启持久化；24h 重启会清空 store（本轮 soak 的取舍）。
- **本机运行**：243 不可达，运行在 macOS 本机而非 64 核/125G 机器。
- **审批覆盖来源**：`AGENT_RUNTIME_SCRIPTED_TOOL=sandbox_run` 夹具，不是模型自主发起工具调用。
- **TTL**：soak 显式设置 `TOMBSTONE_TTL_S=120` / `PENDING_TTL_S=60` / `SWEEP_S=15` 让
  MemoryStore 条目收敛；`AGENT_RUNTIME_PENDING_TTL_S` 生产默认仍是 0（关闭，过期
  `WAITING_USER` 快照不会被自动删除）。
- **动态工具**：`AGENT_RUNTIME_DYNAMIC_TOOLS=1` 必须启用鉴权，否则启动失败；
  `tool_state` 采用响应回传 mutated state（方案 a），服务端不存 state，默认 1 MiB
  请求体上限。
- **历史数据**：`docs/design/soak/2026-11-28/` 是旧版本的 12h 两轮（Linux 64 核）记录，保留作对照。
- 更长时间（>48h）与真实模型 48h soak 尚未运行。
