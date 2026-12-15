# 执行面接口（benchmark / 外部 runner 调用）

> 给"要拿平台分"的外部 runner 用：把 **task 的工具集与状态**交给 Runtime，
> Runtime 用它的模型跑一回合，返回**逐次工具调用**与最终状态。
>
> **不做评分**：对错判定属于 benchmark 侧（BFCL 用 AST、τ-bench 用数据库终态）。
> Runtime 只负责"按规则执行"，并把过程如实交出去。

## 1. 一次调用

```bash
curl -sS -X POST $HOST/v1/turns -H 'content-type: application/json' -d @task.json
```

```json
{
  "goal": "帮我查一下订单 #W2378156 的状态，如果已发货就别动它",
  "principal": {"user_id": "bench", "tenant": "bench", "scopes": ["runtime:run", "tool.read"]},
  "tools": [
    {"name": "get_order_details",
     "description": "查订单",
     "input_schema": {"type": "object",
                      "properties": {"order_id": {"type": "string"}},
                      "required": ["order_id"]},
     "handler": "bench_retail:get_order_details",
     "side_effect": "read_only", "risk_tier": 0, "timeout_ms": 3000}
  ],
  "tool_state": {"orders": {"#W2378156": {"status": "shipped"}}},
  "budget": {"max_steps": 8}
}
```

`handler` 与 `factory` 二选一：

| 写法 | 语义 |
|---|---|
| `"handler": "module:fn"` | 无状态函数，签名与进程级工具一致：`fn(args: dict, ctx) -> payload` |
| `"factory": "module:make"` | 先调 `make(tool_state)` 拿到实现，把该任务的**状态闭包**进去（τ-bench 的订单/用户/商品就该这么写）；返回的函数同样是 `fn(args, ctx)` |

> `tools` 需要 `AGENT_RUNTIME_DYNAMIC_TOOLS=1`（默认关：等于允许调用方决定本进程执行什么代码）。

## 2. 响应（同步）

```json
{
  "ok": true, "text": "...", "phase": "DONE", "term_reason": "DONE", "steps": 3,
  "vertex": {
    "ctx_id": "ctx_ab12cd34ef56",
    "usage": {"input_tokens": 1204, "output_tokens": 88,
              "cache_hit_tokens": 0, "total_tokens": 1292, "calls": 3, "model": "..."},
    "budget": {"tool_calls": {"used": 2, "total": 20}, "token": {"used": 1292}},
    "tool_calls": [
      {"tool": "get_order_details", "call_id": "call_1", "ok": true, "kind": "ok",
       "args_preview": "{\"order_id\": \"#W2378156\"}", "duration_ms": 12.4,
       "error_code": "", "step": 1}
    ]
  }
}
```

## 3. 流式（推荐给"可取消"的 runner）

`POST /v1/turns/stream`，SSE：

```
event: accepted    data: {"ctx_id": "ctx_ab12cd34ef56", "task_id": "...", "seq": 0}
event: step        data: {"kind": "tool", "tool": "get_order_details", "ok": true,
                          "args_preview": "...", "duration_ms": 12.4, "error_code": ""}
event: completed   data: {"ok": true, "phase": "DONE", "steps": 3,
                          "usage": {...}, "budget": {...}, "tool_calls": [...]}
```

- `accepted` 的 `ctx_id` 就是取消端点要的地址；
- `completed` 的账本与同步**同一份**（都来自 `vertex`）；
- 取消：`POST /v1/turns/{ctx_id}/cancel`，语义见 DEPLOY「取消一个在跑的回合」。

## 3.5 `tool_state` 跨轮契约（方案 a：响应回传 mutated state）

τ² 的多轮任务（用户模拟器每轮说一句，工具改同一个订单/用户库）需要状态跨 HTTP
请求延续。**选方案 (a)：请求带 `tool_state` → 响应回传改后的 state**，服务端不存
state（无 TTL、无多副本同步问题）。

```
第 1 轮：POST /v1/turns  {..., "tools": [...], "tool_state": {"orders": {...}}}
        ← 200  vertex.tool_state = {"orders": {...改后的...}}
第 2 轮：POST /v1/turns  {..., "tools": [...], "tool_state": <上一轮回传的那个>}
```

- **同步**：`vertex.tool_state`；**流式**：`completed` 事件的 `tool_state` 字段；
- `tool_state` 是普通 JSON 对象，handler 的 `factory` 闭包拿到的是它的引用，
  就地修改即可（不要返回新对象）；
- **服务端不持久化**：调用方负责每轮带上；请求体上限 `AGENT_RUNTIME_MAX_BODY_BYTES`
  （默认 1 MiB）—— τ-bench 全量 `users/orders/products` 若超限，请裁剪到该任务
  相关的记录或调大该上限；
- 工具调用里**不要**把 state 写进 prompt/日志（它不进 `vertex` 之外的地方）。

## 4. 隔离与边界

| 项 | 行为 |
|---|---|
| 工具集 | **替换**进程级工具表，不合并；只活在这一回合 |
| 状态 | `tool_state` 只经 `factory` 进入闭包，不进 prompt、不进日志 |
| 跨租户 | 取消/续跑一律 404（不泄露"存在但不是你的"），`tests/test_qa_report_fixes.py` 有守门用例 |
| 参数摘要 | 120 字符截断；`key/token/secret/password/credential` 打码 `***` |
| 上限 | 同步 `tool_calls` 最多 50 条；每工具 `per_turn_limit`（默认 10） |

## 5. 错误码

| 状态 | 何时 | 客户端该做什么 |
|---|---|---|
| 200 | 回合被正确处理（`ok` 表示目标是否达成，可能是 false） | 读 `phase`/`term_reason` |
| 400 | body 不是合法 JSON（`invalid_json`） | 修 JSON |
| 401 / 403 | 鉴权失败 / 无权限 | 换凭据 |
| 404 | `ctx_id` 不存在或不属于你 | 查 id，不要重试 |
| 409 | 回合已结束 / 不在等待确认 | 停止重试 |
| 422 | 字段缺失、`tools` 非法、未开 `DYNAMIC_TOOLS` | 修请求或开开关 |
| 429 | 限流 | 退避重试（看 `Retry-After`） |
| 500 / 502 | 服务端/上游失败 | 重试；连续失败看日志 |
| 503 | 正在关停 | 换实例 |

## 6. 冒烟

```bash
.venv/bin/python scripts/bench_service_smoke.py --port 18430
.venv/bin/python scripts/bench_poc.py --bfcl 20 --tau-calls   # 执行面（BFCL 派发 / τ 真执行）
```
