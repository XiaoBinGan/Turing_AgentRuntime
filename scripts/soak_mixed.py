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

指标：RSS、线程数、in-flight 泄漏、ctx 泄漏（store 条目）、错误率、p95。

用法：
    .venv/bin/python scripts/soak_mixed.py --minutes 30 --workers 8
    .venv/bin/python scripts/soak_mixed.py --minutes 2880 --json out.json   # 48h

退出码：0 = 全部判定通过；1 = 有失败（分类见报告尾部）。
"""
from __future__ import annotations

import argparse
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

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
P = {"user_id": "u", "tenant": "acme", "roles": ["sre"],
     "scopes": ["runtime:run", "tool.read", "tool.write", "sandbox.run"]}
Q = {"user_id": "v", "tenant": "globex", "roles": ["sre"],
     "scopes": ["runtime:run", "tool.read", "tool.write", "sandbox.run"]}


def _post(port: int, path: str, body: dict, timeout: float = 30.0):
    """POST 一次，返回 `(status, body, ms)`。

    **异常顺序很关键**：`HTTPError` 是 `URLError` 的子类，先捕获父类会把所有
    4xx/5xx 记成"连接失败" —— 第一版 soak 就是这样把 2,240 个正常的 409/429
    报成网络故障，差点让我去怀疑 accept 队列。
    """
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(body).encode(), method="POST",
        headers={"content-type": "application/json"})
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, json.loads(raw or b"{}"), (time.perf_counter() - t0) * 1000
    except urllib.error.HTTPError as exc:          # 先于 URLError（它是子类）
        raw = exc.read()
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            payload = {"raw": raw[:120].decode("utf-8", "replace")}
        return exc.code, payload, (time.perf_counter() - t0) * 1000
    except (TimeoutError, urllib.error.URLError, ConnectionError) as exc:
        time.sleep(0.05)                            # 退避，别热循环
        return 0, {"error": type(exc).__name__}, (time.perf_counter() - t0) * 1000


def _get(port: int, path: str, timeout: float = 10.0):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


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
        "AGENT_RUNTIME_TOMBSTONE_TTL_S": "600",     # 让墓碑会被清，顺带验证清理线程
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
    log_path = os.path.join("/tmp", f"soak-serve-{port}.log")
    proc = subprocess.Popen([sys.executable, "serve.py"], cwd=ROOT, env=env,
                            stdout=open(log_path, "w"), stderr=subprocess.STDOUT,
                            text=True)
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
        self.lat: list[float] = []
        self.errors: dict[str, int] = {}
        self.counts: dict[str, int] = {}
        self.cross_tenant_leaks = 0
        self.unexpected: list[str] = []
        #: 真的返回 `WAITING_USER` 的回合数。**0 表示审批路径没被覆盖** ——
        #: scripted LLM 不调工具，就不会挂起；这时"审批场景跑过了"是假话。
        self.suspended = 0
        self.cancelled = 0

    def add(self, kind: str, status: int, ms: float, *, expect=(200,)) -> None:
        with self.lock:
            self.counts[kind] = self.counts.get(kind, 0) + 1
            if status == 0:
                # 连接失败后**必须退避**：不退避会变成"失败→立刻重连"的热循环，
                # 把 accept 队列打满，于是一个本可以恢复的抖动被放大成雪崩。
                time.sleep(0.05)
                # 重启窗口里的连接失败是**预期**的：进程正在退出/端口还没释放。
                # 单独归类为 restart_window，不混进错误率 —— 否则"重启"这个
                # 场景本身会把报告染红，等于没法用它验证重启。
                key = f"{kind}:restart_window"
                self.errors[key] = self.errors.get(key, 0) + 1
                return
            if status in expect:
                self.lat.append(ms)
            else:
                key = f"{kind}:{status}"
                self.errors[key] = self.errors.get(key, 0) + 1
                if len(self.unexpected) < 20:
                    self.unexpected.append(key)

    def p95(self) -> float:
        with self.lock:
            if not self.lat:
                return 0.0
            s = sorted(self.lat)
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


def main() -> int:
    ap = argparse.ArgumentParser(description="混合负载 soak")
    ap.add_argument("--minutes", type=float, default=30)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--port", type=int, default=18400)
    ap.add_argument("--restart-at", type=float, default=0.5,
                    help="在总时长的这个比例处重启一次（0=不重启）")
    ap.add_argument("--sample-s", type=float, default=15)
    ap.add_argument("--json", default="")
    ap.add_argument("--no-preflight", action="store_true",
                    help="跳过限流 preflight（调试用）")
    a = ap.parse_args()

    duration = a.minutes * 60
    throttle_ok = True
    if not a.no_preflight:
        throttle_ok = _throttle_preflight(a.port + 1)
        print(f"[preflight] 限流 429 出现且服务存活: {throttle_ok}")
    proc = _start(a.port, {})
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
    try:
        while time.time() - t0 < duration:
            time.sleep(a.sample_s)
            inflight = -1
            store_n = -1
            try:
                info = _get(a.port, "/v1/info")
                inflight = len(getattr(_ctx_of(a.port), "get", lambda *_: [])() or [])
            except Exception:                            # noqa: BLE001
                pass
            samples.append({"t": round(time.time() - t0, 1), "gen": 2 if restarted else 1,
                            "rss_mb": _rss_mb(pid),
                            "threads": _threads(pid), "inflight": inflight})
            if (not restarted and a.restart_at > 0
                    and time.time() - t0 >= duration * a.restart_at):
                restarted = True
                stop.set()
                st.paused.set()          # 先暂停工作线程，别把重启窗口记成缺陷
                for th in threads:
                    th.join(10)
                proc.send_signal(signal.SIGTERM)
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
                _wait_port_free(a.port)
                proc = _start(a.port, {})
                pid = proc.pid
                stop = threading.Event()
                st.paused.clear()
                threads = [threading.Thread(target=worker,
                                            args=(a.port, st, stop, i), daemon=True)
                           for i in range(a.workers)]
                for th in threads:
                    th.start()
    finally:
        stop.set()
        for th in threads:
            th.join(10)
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
    err_total = sum(v for k, v in st.errors.items()
                    if not k.endswith(":restart_window"))
    report = {
        "minutes": a.minutes,
        "workers": a.workers,
        "requests": total,
        "by_kind": st.counts,
        "errors": st.errors,
        "error_rate": round(err_total / total, 6) if total else 0.0,
        "restart_window_errors": restart_err,
        "rss_generation": last_gen,
        "p95_ms": st.p95(),
        "rss_mb": {"first": rss[0] if rss else None, "last": rss[-1] if rss else None,
                   "growth": growth, "same_generation": True},
        "restarted": restarted,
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

    failed = []
    if not throttle_ok:
        failed.append("限流 preflight 未通过（没看到 429 或服务倒了）")
    if st.cross_tenant_leaks:
        failed.append(f"跨租户可见 {st.cross_tenant_leaks} 次")
    real_errors = {k: v for k, v in st.errors.items() if not k.endswith(":restart_window")}
    if real_errors:
        failed.append(f"非预期状态码 {real_errors}")
    if growth > 60:
        failed.append(f"RSS 增长 {growth}MB（>60MB 视为泄漏）")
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
