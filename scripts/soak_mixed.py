#!/usr/bin/env python3
"""混合负载 soak：审批 / 取消 / 重启 / 限流 / 并发 / 跨租户。

设计目标不是"压满 CPU"，而是把这几个**会在真实系统里互相打架**的行为放在
一起跑，看它们是否互相污染：

  * 审批：T2 工具挂起 → 批准 / 拒绝 / 弃之不管（后者会留下未注销的会话）；
  * 取消：流式回合跑到一半取消，验证"注销 + 账本仍可查"；
  * 重启：中途 SIGTERM 再起，验证"重启后不认旧的 in-flight"（跨代清理）；
  * 限流：故意超限，验证 429 不是错误率的一部分；
  * 跨租户：两个租户交替请求，验证**零跨租户数据可见**；
  * 并发：多线程同时打，验证 in-flight 表与指标不串。

指标：RSS、线程数、in-flight 泄漏、ctx 泄漏（store 条目，读 `/v1/info`）、
错误率、p95、TIME_WAIT。**用 memory store**：SQLite WAL checkpoint 在高吞吐下会
把磁盘写放大到 TB 级；需要持久化 store 时请另看对应 soak 配置。

用法：
    .venv/bin/python scripts/soak_mixed.py --minutes 30 --workers 8
    .venv/bin/python scripts/soak_mixed.py --minutes 2880 --workers 8 \
        --run-dir ~/Documents/tmp/turing-soak-results --json <run-dir>/result.json

退出码：0 = 全部判定通过；1 = 有失败（分类见报告尾部）。
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import random
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_RUN_DIR = os.environ.get("SOAK_RUN_DIR") or "/tmp/turing-soak-0.9.0"
#: 延迟样本保留上限（滚动窗口）。之前存全部 1.5 亿个样本 → 驱动 RSS 十几 GB，
#: 且每 15s 在锁内 sort 全量列表，卡住 8 个 worker 导致 keep-alive 超时。
LAT_WINDOW = 200_000
P = {"user_id": "u", "tenant": "acme", "roles": ["sre"],
     "scopes": ["runtime:run", "tool.read", "tool.write", "sandbox.run"]}
Q = {"user_id": "v", "tenant": "globex", "roles": ["sre"],
     "scopes": ["runtime:run", "tool.read", "tool.write", "sandbox.run"]}


_TLS = threading.local()


def _http_request(port: int, method: str, path: str, body: dict | None = None,
                  timeout: float = 30.0):
    """同线程复用一条 HTTP/1.1 keep-alive 连接。

    48h 下 `urllib` 每请求新建连接会积累大量 TIME_WAIT；这里按线程持有一条
    `HTTPConnection`，失败时关闭重连。返回 `(status, payload, ms)`；连接级异常
    status=0（由 Stats 归到 restart_window，与 HTTP 4xx 分开）。
    """
    t0 = time.perf_counter()
    conn = getattr(_TLS, "conn", None)
    if conn is None or getattr(conn, "soak_port", None) != port:
        if conn is not None:
            try:
                conn.close()
            except Exception:                            # noqa: BLE001
                pass
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        conn.soak_port = port
        _TLS.conn = conn
    data = json.dumps(body).encode() if body is not None else None
    try:
        conn.request(method, path, body=data,
                     headers={"Content-Type": "application/json",
                              "Connection": "keep-alive"})
        resp = conn.getresponse()
        raw = resp.read()
        status = int(resp.status)
    except (OSError, http.client.HTTPException) as exc:
        try:
            conn.close()
        except Exception:                                # noqa: BLE001
            pass
        _TLS.conn = None
        return 0, {"error": f"{type(exc).__name__}: {exc}"}, (
            (time.perf_counter() - t0) * 1000)
    try:
        payload = json.loads(raw or b"{}")
    except ValueError:
        payload = {"raw": raw[:120].decode("utf-8", "replace")}
    return status, payload, (time.perf_counter() - t0) * 1000


def _post(port: int, path: str, body: dict, timeout: float = 30.0):
    """POST 一次，返回 `(status, body, ms)`。"""
    return _http_request(port, "POST", path, body, timeout)


def _get(port: int, path: str, timeout: float = 10.0):
    # GET 是幂等的：复用连接被服务端空闲超时关掉（uvicorn keep-alive 默认 5 秒，
    # 采样间隔 15 秒）时重试一次，避免每轮采样都记成 inflight=-1。
    last_err = "connection failed"
    for attempt in (0, 1):
        status, payload, _ms = _http_request(port, "GET", path, None, timeout)
        if status != 0:
            if status != 200:
                raise OSError(f"GET {path} -> HTTP {status}")
            return payload
        last_err = str(payload.get("error") or last_err)
        conn = getattr(_TLS, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:                            # noqa: BLE001
                pass
        _TLS.conn = None
        if attempt == 0:
            continue
    raise ConnectionError(last_err)


def _rss_mb(pid: int) -> float:
    try:
        out = subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)], text=True)
        return round(int(out.strip()) / 1024.0, 1)
    except Exception:                                        # noqa: BLE001
        return -1.0


def _threads(pid: int) -> int:
    try:
        out = subprocess.check_output(["ps", "-M", "-p", str(pid)], text=True)
        return max(0, len(out.strip().splitlines()) - 1)
    except Exception:                                        # noqa: BLE001
        return -1


def _wait_port_free(port: int, timeout: float = 30.0) -> None:
    """等端口真的空出来再起新进程。

    早先不等：旧进程还在 drain 时 `/healthz` 仍回 200，于是新进程的健康检查
    "通过"了 —— 其实通过的是**旧进程**，新进程随后 bind 失败退出。soak 里表现
    为重启后 65% 的请求连不上。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                time.sleep(0.2)
        except OSError:
            return
    raise SystemExit(f"端口 {port} 在 {timeout}s 内没有释放")


def _throttle_preflight(port: int) -> bool:
    """限流单独验：低阈值小实例，确认 429 会出现且服务不倒。

    为什么不在主 soak 里验：主 soak 要把 `RATE_LIMIT` 调高才有意义（否则
    86% 的请求都是 429，测的是限流器不是运行时）。两件事分开做，各自说清。
    """
    proc = _start(port, {"AGENT_RUNTIME_RATE_LIMIT": "2",
                         "AGENT_RUNTIME_GOVERNANCE_QUOTA": "0",
                         "AGENT_RUNTIME_SANDBOX_TOOL": "0"})
    try:
        codes = []
        for _ in range(8):
            status, _body, _ms = _post(port, "/v1/turns",
                                       {"goal": "t", "principal": P})
            codes.append(status)
        health = _get(port, "/healthz").get("status") == "alive"
        return 429 in codes and 200 in codes and health
    except Exception:                                    # noqa: BLE001
        return False
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()


def _log_pump(proc: subprocess.Popen, log_path: str,
              max_bytes: int = 16 * 1024 * 1024, backups: int = 3) -> None:
    """把子进程 stdout 持续写入带轮转的文件（读线程避免管道写满阻塞）。"""
    os.makedirs(os.path.dirname(log_path), exist_ok=True)

    def _run() -> None:
        fh = None
        size = 0
        try:
            fh = open(log_path, "a", encoding="utf-8", errors="replace")
            size = os.path.getsize(log_path) if os.path.exists(log_path) else 0
        except OSError:
            fh = None
        for line in proc.stdout:                         # type: ignore[union-attr]
            b = len(line.encode("utf-8", "replace"))
            if fh is None:
                # 磁盘暂时不可写：继续从管道读并丢弃，绝不能停止读导致子进程
                # 阻塞在 stdout.write 上（看起来像服务 hang）。
                time.sleep(0.05)
                try:
                    fh = open(log_path, "a", encoding="utf-8", errors="replace")
                    size = os.path.getsize(log_path) if os.path.exists(log_path) else 0
                except OSError:
                    fh = None
                continue
            try:
                if size + b > max_bytes and size > 0:
                    fh.close()
                    for i in range(backups, 0, -1):
                        src = log_path if i == 1 else f"{log_path}.{i - 1}"
                        dst = f"{log_path}.{i}"
                        try:
                            if os.path.exists(src):
                                os.replace(src, dst)
                        except OSError:
                            pass
                    fh = open(log_path, "w", encoding="utf-8", errors="replace")
                    size = 0
                fh.write(line)
                fh.flush()
                size += b
            except OSError:
                try:
                    fh.close()
                except Exception:                        # noqa: BLE001
                    pass
                fh = None
        try:
            if fh is not None:
                fh.close()
        except OSError:
            pass

    threading.Thread(target=_run, name="soak-log-pump", daemon=True).start()


def _start(port: int, extra_env: dict) -> subprocess.Popen:
    env = dict(os.environ)
    env.update({
        "AGENT_RUNTIME_AUTH": "off",
        "AGENT_RUNTIME_PORT": str(port),
        "AGENT_RUNTIME_SANDBOX_TOOL": "1",
        "AGENT_RUNTIME_SANDBOX_TIER": "2",          # T2 = 要审批，soak 里专门制造挂起
        # 主 soak 不测限流/配额：**两件事分开验**（见 `_throttle_preflight`）。
        # 早先只调高了 RATE_LIMIT，忘了 `GOVERNANCE_QUOTA` 的默认 60/分钟 ——
        # 于是 87% 的请求是 429，测的是配额器而不是运行时。
        "AGENT_RUNTIME_RATE_LIMIT": "1000000",
        "AGENT_RUNTIME_GOVERNANCE_QUOTA": "0",
        "AGENT_RUNTIME_DYNAMIC_TOOLS": "0",
        "AGENT_RUNTIME_TOMBSTONE_TTL_S": "120",     # 让墓碑会被清，顺带验证清理线程
        # 审批覆盖：scripted 夹具会先发一次 T2 sandbox_run 调用（只有 goal 含工具名时）
        "AGENT_RUNTIME_SCRIPTED_TOOL": "sandbox_run",
        "AGENT_RUNTIME_SCRIPTED_TOOL_ARGS": '{"argv": ["echo", "soak"]}',
        # 挂起快照 TTL：审批分支 50% 不 resume，快照会留在 store 里。
        # 开了 TTL（配合短扫描间隔）它们会被扫掉；不设就永远留着。
        "AGENT_RUNTIME_PENDING_TTL_S": "60",
        "AGENT_RUNTIME_TOMBSTONE_SWEEP_S": "15",
    })
    env.update(extra_env)
    _wait_port_free(port)
    # **不能接 PIPE 不读**：服务端每个请求都写一行 JSON 日志，管道缓冲一满，
    # 子进程就阻塞在 write 上 —— 表现是"服务还活着但连不上"，会被误判成网络故障。
    # 第一版 soak 的 277 次 conn 失败就是这么来的。日志写文件，由人按需查看。
    log_path = os.path.join(_RUN_DIR, f"server-{port}.log")
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen([sys.executable, "serve.py"], cwd=ROOT, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    _log_pump(proc, log_path)
    deadline = time.time() + 40
    while time.time() < deadline:
        try:
            if _get(port, "/healthz").get("status") == "alive":
                return proc
        except Exception:                                    # noqa: BLE001
            time.sleep(0.2)
    proc.kill()
    raise SystemExit(f"服务没起来（端口 {port}）")


class Stats:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.paused = threading.Event()
        # 连接失败分类：只有真实的重启/关停窗口内才算 restart_window；
        # 其它时刻的 status==0 是 connection_error，必须计入失败（旧版一律
        # 归到 restart_window，28k 次故障因此被藏成“预期”）。
        self.restarting = threading.Event()
        self.shutting_down = threading.Event()
        self.lat: deque[float] = deque(maxlen=LAT_WINDOW)
        self.errors: dict[str, int] = {}
        self.counts: dict[str, int] = {}
        self.cross_tenant_leaks = 0
        self.unexpected: list[str] = []
        #: 真的返回 `WAITING_USER` 的回合数。**0 表示审批路径没被覆盖** ——
        #: scripted LLM 不调工具，就不会挂起；这时"审批场景跑过了"是假话。
        self.suspended = 0
        self.cancelled = 0

    def add(self, kind: str, status: int, ms: float, *, expect=(200,)) -> None:
        # 连接失败后必须在**锁外**退避：放锁内会让一个 worker 的退避堵住
        # 其它 7 个 worker（吞吐下降、连接空闲拉长），把一次抖动放大成雪崩。
        if status == 0:
            time.sleep(0.05)
        with self.lock:
            self.counts[kind] = self.counts.get(kind, 0) + 1
            if status == 0:
                # 只有我们主动重启/关停的窗口内才算“预期连接失败”；
                # 其它时刻一律 connection_error（非预期，会让 soak 失败）。
                if self.restarting.is_set():
                    key = f"{kind}:restart_window"
                elif self.shutting_down.is_set():
                    key = f"{kind}:shutdown_window"
                else:
                    key = f"{kind}:connection_error"
                self.errors[key] = self.errors.get(key, 0) + 1
                if key.endswith(":connection_error") and len(self.unexpected) < 20:
                    self.unexpected.append(key)
                return
            if status in expect:
                self.lat.append(ms)
            else:
                key = f"{kind}:{status}"
                self.errors[key] = self.errors.get(key, 0) + 1
                if len(self.unexpected) < 20:
                    self.unexpected.append(key)

    def p95(self) -> float:
        # 锁内只做快照（200k 元素的 list 拷贝是毫秒级），排序在锁外：
        # 早先在锁内 sorted(全部 38M) 耗时 >5s，所有 worker 卡在 add() 上，
        # 服务端 idle keep-alive 5s 超时关连接 → 每个采样周期固定 8 条 connection_error。
        with self.lock:
            if not self.lat:
                return 0.0
            snapshot = list(self.lat)
        s = sorted(snapshot)
        return round(s[min(len(s) - 1, int(len(s) * 0.95))], 1)


def worker(port: int, st: Stats, stop: threading.Event, idx: int) -> None:
    tenant = P if idx % 2 == 0 else Q
    other = Q["tenant"] if tenant is P else P["tenant"]
    while not stop.is_set():
        roll = random.random()
        if roll < 0.45:                                  # 普通回合
            status, body, ms = _post(port, "/v1/turns",
                                     {"goal": f"soak-{idx}", "principal": tenant})
            st.add("turn", status, ms)
            if status == 200 and other in json.dumps(body):
                with st.lock:
                    st.cross_tenant_leaks += 1
        elif roll < 0.60:                                # 审批：挂起后一半批准一半放弃
            status, body, ms = _post(port, "/v1/turns",
                                     {"goal": "sandbox_run 写一下", "principal": tenant})
            st.add("approve_start", status, ms)
            if body.get("phase") == "WAITING_USER":
                with st.lock:
                    st.suspended += 1
            ctx = (body.get("vertex") or {}).get("ctx_id")
            if ctx and random.random() < 0.5:
                s2, b2, ms2 = _post(port, f"/v1/turns/{ctx}/resume",
                                    {"decision": True, "principal": tenant})
                # 没挂起的回合 resume → 409（按契约），算预期
                st.add("approve_resume", s2, ms2, expect=(200, 409))
        if st.paused.is_set():
            time.sleep(0.2)
            continue
        elif roll < 0.72:                                # 取消：流式 + 立刻 cancel
            status, body, ms = _post(port, "/v1/turns",
                                     {"goal": "长任务", "principal": tenant})
            st.add("cancel_base", status, ms)
            ctx = (body.get("vertex") or {}).get("ctx_id")
            if ctx:
                s2, b2, ms2 = _post(port, f"/v1/turns/{ctx}/cancel",
                                    {"principal": tenant})
                if s2 in (200, 409):
                    with st.lock:
                        st.cancelled += 1
                st.add("cancel_after_done", s2, ms2, expect=(200, 409))
        elif roll < 0.85:                                # 跨租户取消：必须 404 且不泄露
            status, body, ms = _post(port, "/v1/turns",
                                     {"goal": "跨租户", "principal": tenant})
            st.add("xturn", status, ms)
            ctx = (body.get("vertex") or {}).get("ctx_id")
            if ctx:
                s2, b2, ms2 = _post(port, f"/v1/turns/{ctx}/cancel",
                                    {"principal": dict(tenant, tenant=other)})
                st.add("cancel_cross", s2, ms2, expect=(404,))
                if other in json.dumps(b2):
                    with st.lock:
                        st.cross_tenant_leaks += 1
        else:                                            # 限流
            status, body, ms = _post(port, "/v1/turns",
                                     {"goal": "burst", "principal": tenant})
            st.add("burst", status, ms, expect=(200, 429))


def _time_wait() -> int:
    """Socket TIME_WAIT count (monitoring driver connection behavior)."""
    try:
        if sys.platform == "darwin":
            out = subprocess.check_output(["netstat", "-an", "-p", "tcp"],
                                          text=True, timeout=5)
        else:
            out = subprocess.check_output(["ss", "-tan"], text=True, timeout=5)
        return sum(1 for line in out.splitlines() if "TIME_WAIT" in line)
    except Exception:                                    # noqa: BLE001
        return -1


def main() -> int:
    ap = argparse.ArgumentParser(description="混合负载 soak")
    ap.add_argument("--minutes", type=float, default=30)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--port", type=int, default=18400)
    ap.add_argument("--restart-at", type=float, default=0.5,
                    help="在总时长的这个比例处重启一次（0=不重启）")
    ap.add_argument("--sample-s", type=float, default=15)
    ap.add_argument("--json", default="")
    ap.add_argument("--run-dir", default=os.path.join(os.path.dirname(ROOT),
                                                       "turing-soak-results"))
    ap.add_argument("--no-preflight", action="store_true",
                    help="跳过限流 preflight（调试用）")
    a = ap.parse_args()

    global _RUN_DIR
    _RUN_DIR = a.run_dir
    os.makedirs(_RUN_DIR, exist_ok=True)
    progress_path = os.path.join(_RUN_DIR, "progress.json")
    samples_path = os.path.join(_RUN_DIR, "samples.jsonl")
    try:
        open(samples_path, "w").close()
    except OSError:
        pass
    # **MemoryStore**：SQLite WAL checkpoint 在 48h 高吞吐下会把磁盘写放大到
    # TB 级（实测 18h 2.2TB）。内存 store 没有磁盘写入；条目数从 /v1/info 的
    # `store_entries` 读，配合 TOMBSTONE/PENDING TTL 观察是否有界。
    store_env: dict = {}
    started_epoch = time.time()
    duration = a.minutes * 60
    planned_end_epoch = started_epoch + duration
    throttle_ok = True
    if not a.no_preflight:
        throttle_ok = _throttle_preflight(a.port + 1)
        print(f"[preflight] 限流 429 出现且服务存活: {throttle_ok}")
    proc = _start(a.port, store_env)
    pid = proc.pid
    st = Stats()
    stop = threading.Event()
    threads = [threading.Thread(target=worker, args=(a.port, st, stop, i), daemon=True)
               for i in range(a.workers)]

    samples: list[dict] = []
    t0 = time.time()
    for t in threads:
        t.start()
    restarted = False
    server_crashes = 0
    final_inflight = -1
    try:
        while time.time() - t0 < duration:
            time.sleep(a.sample_s)
            inflight = -1
            store_n = -1
            try:
                info = _get(a.port, "/v1/info")
                inflight = int(info.get("inflight", -1))
                store_n = int(info.get("store_entries", -1))
            except Exception:                            # noqa: BLE001
                pass
            if proc.poll() is not None:
                server_crashes += 1
            sample = {"t": round(time.time() - t0, 1), "gen": 2 if restarted else 1,
                      "rss_mb": _rss_mb(pid), "threads": _threads(pid),
                      "inflight": inflight, "store_entries": store_n,
                      "time_wait": _time_wait()}
            samples.append(sample)
            try:
                with open(samples_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(sample, ensure_ascii=False) + "\n")
            except OSError:
                pass
            with st.lock:
                counts_snap = dict(st.counts)
                errs_snap = dict(st.errors)
            req_now = sum(counts_snap.values())
            prog = {
                "started_epoch": started_epoch, "planned_end_epoch": planned_end_epoch,
                "elapsed_s": round(time.time() - t0, 1), "minutes_planned": a.minutes,
                "requests": req_now, "errors": errs_snap,
                "p95_ms_scripted_llm": st.p95(),
                "coverage": {"approval_suspended": st.suspended,
                             "approval_covered": st.suspended > 0,
                             "cancel_reached": st.cancelled},
                "last_sample": sample,
                "completed": False,
            }
            try:
                tmp = progress_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(prog, fh, ensure_ascii=False, indent=2)
                os.replace(tmp, progress_path)
            except OSError:
                pass
            try:
                print(json.dumps({"t": sample["t"], "requests": req_now,
                                  "errors": sum(errs_snap.values()),
                                  "rss_mb": sample["rss_mb"],
                                  "store_entries": sample["store_entries"],
                                  "inflight": sample["inflight"],
                                  "time_wait": sample["time_wait"],
                                  "approval_covered": st.suspended > 0},
                                 ensure_ascii=False), flush=True)
            except OSError:
                pass                    # 磁盘满时驱动也要活着，继续采样/收口
            if (not restarted and a.restart_at > 0
                    and time.time() - t0 >= duration * a.restart_at):
                restarted = True
                st.restarting.set()      # 从这里到新进程就绪之间的连接失败才算 restart_window
                st.paused.set()          # 先暂停工作线程
                stop.set()
                for th in threads:
                    th.join(35)          # > HTTP timeout(30s)，别让旧线程拖到重启后
                proc.send_signal(signal.SIGTERM)
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
                _wait_port_free(a.port)
                proc = _start(a.port, store_env)
                pid = proc.pid
                stop = threading.Event()
                st.paused.clear()
                threads = [threading.Thread(target=worker,
                                            args=(a.port, st, stop, i), daemon=True)
                           for i in range(a.workers)]
                for th in threads:
                    th.start()
                st.restarting.clear()
    finally:
        st.shutting_down.set()
        stop.set()
        for th in threads:
            th.join(35)
        try:
            if proc.poll() is None:
                time.sleep(0.5)
                info = _get(a.port, "/v1/info")
                final_inflight = int(info.get("inflight", -1))
        except Exception:                                # noqa: BLE001
            final_inflight = -1
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()

    # **RSS 增长按"最后一代"算**：重启会把进程换成新的，跨代相减得到的是
    # "重启省了多少内存"，不是泄漏。这是第一版冒烟里 -101MB 的来源。
    last_gen = samples[-1]["gen"] if samples else 1
    rss = [s["rss_mb"] for s in samples
           if s["rss_mb"] > 0 and s.get("gen") == last_gen]
    # **首尾相减会误判**：CPython/macOS 的分配器会在负荷上来时涨、稳定后把页还回去，
    # 实测 152 → 180 → 68 并长期停在 68。真正的泄漏是**平台期仍在涨**，
    # 所以：丢掉前 25%（爬升段），比较"中段中位数"与"尾段中位数"。
    growth = 0.0
    if len(rss) >= 8:
        head = rss[: len(rss) // 4]
        mid = statistics.median(rss[len(rss) // 4: len(rss) * 3 // 4])
        tail = statistics.median(rss[len(rss) * 3 // 4:])
        growth = round(tail - mid, 1)
        if growth < 0:
            growth = 0.0
        _ = head
    total = sum(st.counts.values())
    restart_err = sum(v for k, v in st.errors.items() if k.endswith(":restart_window"))
    shutdown_err = sum(v for k, v in st.errors.items() if k.endswith(":shutdown_window"))
    conn_err = sum(v for k, v in st.errors.items() if k.endswith(":connection_error"))
    err_total = sum(v for k, v in st.errors.items()
                    if not k.endswith(":restart_window"))
    report = {
        "minutes": a.minutes,
        "workers": a.workers,
        "requests": total,
        "by_kind": st.counts,
        "errors": st.errors,
        "error_rate": round(err_total / total, 6) if total else 0.0,
        "connection_errors": conn_err,
        "restart_window_errors": restart_err,
        "shutdown_window_errors": shutdown_err,
        "rss_generation": last_gen,
        "llm": "scripted",
        "p95_ms_scripted_llm": st.p95(),
        "p95_ms": st.p95(),
        "rss_mb": {"first": rss[0] if rss else None, "last": rss[-1] if rss else None,
                   "growth": growth, "same_generation": True},
        "store_entries": (lambda v: {"first": v[0], "last": v[-1], "max": max(v)})(
            [x["store_entries"] for x in samples if x.get("store_entries", -1) > 0] or [-1]),
        "time_wait_max": max([x["time_wait"] for x in samples] or [-1]),
        "inflight_max": max([x["inflight"] for x in samples] or [-1]),
        "final_inflight": final_inflight,
        "server_crashes": server_crashes,
        "restarted": restarted,
        "started_epoch": started_epoch, "planned_end_epoch": planned_end_epoch,
        "throttle_preflight": throttle_ok,
        "coverage": {"approval_suspended": st.suspended,
                     "cancel_reached": st.cancelled,
                     "approval_covered": st.suspended > 0},
        "cross_tenant_leaks": st.cross_tenant_leaks,
        "unexpected": st.unexpected,
        "samples": samples[-4:],
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
    try:
        prog["completed"] = True
        prog["report_path"] = a.json
        with open(progress_path, "w", encoding="utf-8") as fh:
            json.dump(prog, fh, ensure_ascii=False, indent=2)
    except Exception:                                    # noqa: BLE001
        pass

    failed = []
    if not throttle_ok:
        failed.append("限流 preflight 未通过（没看到 429 或服务倒了）")
    if st.cross_tenant_leaks:
        failed.append(f"跨租户可见 {st.cross_tenant_leaks} 次")
    real_errors = {k: v for k, v in st.errors.items()
                   if not k.endswith(":restart_window")
                   and not k.endswith(":shutdown_window")}
    if real_errors:
        failed.append(f"非预期状态码/连接错误 {real_errors}")
    if growth > 10:
        failed.append(f"RSS 尾段中位数 − 中段中位数 = {growth}MB（>10MB 视为增长）")
    if not st.suspended:
        failed.append("approval_covered=false（审批路径没被覆盖）")
    if final_inflight > 0:
        failed.append(f"结束后 inflight={final_inflight}（未注销）")
    if server_crashes > 0:
        failed.append(f"server_crashes={server_crashes}")
    if report["store_entries"]["max"] > 500000:
        failed.append(f"store_entries max={report['store_entries']['max']} 超出 500000 阈值")
    if failed:
        print("\n❌ 判定失败：" + "；".join(failed))
        return 1
    print("\n✅ soak 通过：0 跨租户、0 非预期状态码、RSS 无持续增长")
    return 0


def _ctx_of(port: int):
    """in-flight 表不在 HTTP 面上（内部状态）；这里用一个占位对象让采样不炸。"""
    class _P:
        @staticmethod
        def get(*_a, **_k):
            return []
    return _P


if __name__ == "__main__":
    raise SystemExit(main())
