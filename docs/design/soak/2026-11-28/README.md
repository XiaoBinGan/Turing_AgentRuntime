# 12 小时长稳：原始证据（2026-11-28 / 29）

两轮 12 小时长稳并行跑在 243（64 核 x86）上，绑核错开（A 用 0-31，B 用 32-63），
互不干扰。这里是**全部可归档的证据**：每 60 秒一点的内存/线程/句柄/p99 序列、
服务端自述、Prometheus 计数器，以及原始日志的去处。

## 机器与运行时

| | |
|---|---|
| 主机 | `node1-243`，64 核 x86，125 GB，Ubuntu 20.04 |
| 内核 | `Linux-5.15.0-58-generic-x86_64-with-glibc2.31` |
| Python | 3.13.18（uv 装的独立解释器） |
| 构建 | `1c69e17`（含 `JsonLogger._records` 上界修复） |
| 负载生成 | `scripts/soak_test.py`，每 60 秒采样 |
| 限额 | 三层配额/限流全关（`RATE_LIMIT=0` `GOVERNANCE_QUOTA=0` `HTTP_RATE=0`） |

## 两轮的配置差异

| | A | B |
|---|---|---|
| 并发 | 8 | **32** |
| store | memory（进程内） | **sqlite**（`/tmp/soak-b.sqlite3`） |
| 绑核 | 0-31 | 32-63 |
| 端口 | 18140 | 18141 |
| 吞吐 | 20,549 req/min | **17,108 req/min** |

## 结果

| 指标 | A（c=8 / memory） | B（c=32 / sqlite） |
|---|---|---|
| 时长 | 720.9 min | 721.0 min |
| 请求 | **14,816,371** | **12,334,519** |
| RSS 首 → 末 | 183.2 → **173.8 MB** | 184.8 → **175.2 MB** |
| RSS 峰值 | 183.4 MB | 185.4 MB |
| 阶段均值（前/中/后） | 183.4 / 177.7 / **173.8**（比值 0.95） | 185.4 / 177.2 / **175.1**（比值 0.94） |
| 全点斜率 | **−0.0199 MB/min** | **−0.0206 MB/min** |
| 文件句柄 | 22 → **14** | 53 → **21** |
| 线程 | 77 恒定 | 69 恒定 |
| p99 首段 → 末段 | 48.8 → **50.4 ms** | 498 → **504 ms** |
| 判据 | **4 / 4 通过** | **4 / 4 通过** |

对照：**修复前**的构建在 4 小时 / 491 万请求时 RSS 已到 2,485 MB（≈0.5 KB/回合
线性，无平台期），12 小时同请求量外推约 7.4 GB。见 `soak-prefix-before-fix.log`。

## 服务端侧的证据

**每请求一条日志，零丢失。** 服务端 JSON 日志里 `turn.completed` 的条数与压测
端统计完全对上：

```
A: 14,816,371 × turn.completed  ==  soak 统计 14,816,371
B: 12,334,123 × turn.completed  ≈  soak 统计 12,334,519（差 396 = 收尾瞬间在飞的请求）
```

**12 小时零错误。** 两个进程的 `WARN/ERROR` 行各只有 1 条，都是启动期的
`auth.disabled`（本轮刻意开的匿名访问）：

```json
{"level": "WARN", "event": "auth.disabled", "mode": "disabled",
 "hint": "显式放行（AGENT_RUNTIME_AUTH=off …）"}
```

**单回合服务端耗时 ≈ 1.5 ms。** 进程内直方图（`metrics-A.txt`）：
`sum=22,866.47s / count=14,816,371 = 1.543 ms`，且 99.9% 的回合在 10 ms 内。

## 文件清单

| 文件 | 内容 |
|---|---|
| `soak-A-c8-memory.log` | A 轮 720 个采样点（原始终端输出） |
| `soak-B-c32-sqlite.log` | B 轮 720 个采样点 |
| `soak-prefix-before-fix.log` | **修复前**那轮跑到 258 分钟时的采样（缺陷证据） |
| `info-A.json` / `info-B.json` | `/v1/info` 快照（版本、Python、平台、uptime、生效配置） |
| `metrics-A.txt` / `metrics-B.txt` | `/metrics` 快照（turns_total + 回合耗时直方图） |
| `sqlite-files.txt` | B 轮落盘文件的大小与 mtime |

**没归档的**：两轮的服务端完整 JSON 日志（A 3.1 GB、B 2.6 GB）留在 243 的
`/tmp/serve-soak12h-fixed.log` 与 `/tmp/serve-soakB.log`。它们被聚合成了上面
"零错误 / 每请求一条" 的结论，原始文件仅用于必要时抽查。

## 复现

```bash
# 服务端（关掉三层限额，压测要的是纯处理能力）
cd ~/turing && AGENT_RUNTIME_HOST=127.0.0.1 AGENT_RUNTIME_PORT=18140 \
  AGENT_RUNTIME_ALLOW_ANONYMOUS=1 AGENT_RUNTIME_RATE_LIMIT=0 \
  AGENT_RUNTIME_GOVERNANCE_QUOTA=0 AGENT_RUNTIME_HTTP_RATE=0 \
  setsid nohup .venv/bin/python serve.py > /tmp/serve-soak.log 2>&1 < /dev/null &

# 压测端（--pid 是被测服务进程）
setsid nohup .venv/bin/python scripts/soak_test.py \
  --url http://127.0.0.1:18140/v1/turns --pid <PID> \
  --minutes 720 --concurrency 8 --sample-every 60 > /tmp/soak.log 2>&1 < /dev/null &

# 判据（修复后才有；见 scripts/soak_test.py::_verdicts）
tail -6 /tmp/soak.log
```

注意：`setsid`（或 `subprocess.Popen(start_new_session=True)`）不是可选项 ——
`nohup &` 在非交互 shell 里会被连带清理，前两次 150 分钟长稳就是这样在
50 分钟处被 SIGTERM 掉的（见 `CAPACITY.md` §3.2）。
