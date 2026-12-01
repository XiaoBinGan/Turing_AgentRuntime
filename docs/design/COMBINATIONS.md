# 配置组合与用例

> 单项开关的说明在 [`DEPLOY.md`](DEPLOY.md) §2 的配置全表里，每条都有「配错的后果」。
> 这份文档回答**另一个问题**：几个能力**同时开**时怎么配、互相影响是什么、配完怎么确认它真的生效。
>
> 每条都给：**env 块（可直接复制）→ 装配成功的日志（实测粘贴）→ 验证命令 → 这条组合特有的坑**。
> 日志全部来自真实运行，不是示意。

---

## 0. 组合时的三条硬规则

1. **装配失败必须报错，不许静默降级。** 本仓的约定是：开了却装不上 → 启动失败（`RuntimeError`），
   而不是"看起来起来了、实际没生效"。所以看到启动失败先读报错，别急着删那行 env。
2. **能自述的都在自述。** `/v1/info` 的 `features` / `config` / `backends`、`/v1/tools` 的
   `configured`、`/v1/capabilities` 的 `counts` —— 判断"到底生效了没有"用这些端点，不要靠猜。
3. **日志里每个面都有一行装配事件**（见下表）。`grep` 那一行比读代码快。

| 能力 | 装配成功的事件 | 装配失败时 |
|---|---|---|
| 记忆面 | `memory.enabled` | 启动失败（`Memory 装配失败`） |
| 语义召回 | `memory.semantic` | 启动失败（需 embedding 网关） |
| 资源面 | `resources.enabled` + `resources.tools` | 启动失败（工厂形状不对） |
| 知识面 | `knowledge.enabled` + `knowledge.tools` | 启动失败（工厂没返回 `[Document]`） |
| 共享黑板 | `blackboard.enabled`（`mode=in-process\|distributed`） | 启动失败（Redis 不可达） |
| 沙箱工具 | `sandbox.tool`（`risk_tier=T1_LOW\|T2_HIGH`） | 启动失败（白名单/档位非法） |
| 工具表 | `tools.loaded`（`count=N source=…`） | `tools.config_warning`，`/v1/tools` 报 `configured_but_empty` |
| 鉴权 | `auth.enabled` / `auth.configured` | 启动失败（`StartupRefused`，附修复命令） |

---

## 1. 工具表 + 审批（T0 与 T2 混装）

**场景**：同一个进程里既有只读工具（直接跑），也有写操作（挂起等人批）。

```bash
AGENT_RUNTIME_TOOLS=/etc/turing/tools.yaml \
AGENT_RUNTIME_AUTH=off \
  .venv/bin/python serve.py
```

`tools.yaml` 里混装两档：

```yaml
version: 1
tools:
  - name: echo
    description: 回显（只读）
    import: "mytools:echo"
    side_effect: read_only
    risk_tier: 0
  - name: deploy
    description: 发布（写，需审批）
    import: "mytools:deploy"
    side_effect: mutating
    risk_tier: 2
    required_scope: tool.write
```

实测日志：

```
tools.loaded {"count": 2, "names": ["echo", "deploy"], "source": "/etc/turing/tools.yaml"}
```

验证：

```bash
curl -s localhost:8000/v1/tools | jq '.count, .needs_approval'   # 2, 1
```

**坑**：`risk_tier` 写 `0` 而 `side_effect: mutating` 时，工具会**静默不进 prompt**（档位与副作用不匹配）。
`/v1/tools` 里 `needs_approval=false` 就是这条坑的信号。

---

## 2. MCP 工具接入（stdio 子进程）

**场景**：复用生态里的 MCP server（filesystem / git / postgres），不用自己写适配。

```bash
.venv/bin/pip install mcp           # 可选依赖，不装则 MCP 相关工具不可用
AGENT_RUNTIME_TOOLS=/etc/turing/tools-mcp.yaml .venv/bin/python serve.py
```

```yaml
version: 1
tools:
  - name: notes
    description: 笔记 MCP server
    mcp:
      command: python3
      args: ["/opt/mcp/notes_server.py"]
      server_name: notes
```

实测日志：

```
tools.loaded {"count": 3, "names": ["notes__get", "notes__create", "notes__delete"], "source": "..."}
```

**坑**：MCP 子进程的生命周期由 `lifespan` 收口（关停时 `tools.closed`）。
进程被 `kill -9` 会留下孤儿 —— 只在 `ps` 里看得见。别用 `kill -9`。

---

## 3. 沙箱工具 + 白名单 + 风险档

**场景**：允许模型执行受限命令，但必须人工审批、且只许跑白名单里的命令。

```bash
AGENT_RUNTIME_SANDBOX_TOOL=1 \
AGENT_RUNTIME_SANDBOX_ALLOW='git,grep,ls,cat' \
AGENT_RUNTIME_SANDBOX_TIER=2 \
  .venv/bin/python serve.py
```

实测日志：

```
sandbox.tool {"name": "sandbox_run", "risk_tier": "T2_HIGH", "allowlist": "default"}
```

验证：

```bash
curl -s localhost:8000/v1/tools | jq '.tools[] | select(.name=="sandbox_run") | {risk_level, needs_approval}'
# {"risk_level": 2, "needs_approval": true}
```

**坑**：`SANDBOX_TIER=1` 会把审批**关掉**（免审批直接执行），只应该出现在测试里。
生产用默认 `2`；改成 `3` 也能起，但 `Dispatcher` 一律 `denied` —— 那是刻意的硬边界。

---

## 4. 知识面 + 资源面（RAG + 只读资源）

**场景**：模型既能检索内部文档，也能按 URI 读外部资源（仓库、手册、配置）。

```python
# mykn.py —— 知识工厂
from plane.knowledge import Document
def make():
    return [Document(doc_id="runbook-oom", title="OOM 处置",
                     text="容器 OOMKilled 先看 Last State，再核对 memory limit。")]
```

```python
# myres.py —— 资源工厂
from contracts import ResourceRef
def resources():
    ref = ResourceRef(uri="git://repo/deploy.md", name="deploy", mime="text/markdown")
    return [(ref, lambda uri: open("/srv/deploy.md").read())]
```

```bash
AGENT_RUNTIME_KNOWLEDGE='mykn:make' \
AGENT_RUNTIME_RESOURCES='myres:resources' \
  .venv/bin/python serve.py
```

实测日志：

```
knowledge.enabled {"docs": 2, "chunks": 2}
knowledge.tools {"names": ["search_knowledge"]}
resources.enabled {"count": 1, "uris": ["git://repo/deploy.md"]}
resources.tools {"count": 1, "names": ["read_git_repo_deploy.md"]}
```

验证：

```bash
curl -s localhost:8000/v1/tools | jq '.count'          # 2（search_knowledge + read_*）
```

**坑**：`KnowledgeBase.add_many()` 之后**必须 `rebuild()`**，否则检索永远 0 命中 ——
`knowledge.enabled` 里的 `chunks=0` 就是信号。

---

## 5. 语义召回 + 记忆面

**场景**：记忆召回按语义相似而不是字面重合（"数据库满"能召回"连接池耗尽"）。

```bash
AGENT_RUNTIME_EXTRACTOR='agents.extractor:OpsExtractor' \
AGENT_RUNTIME_MEMORY_PROVIDER='module:make_provider' \
AGENT_RUNTIME_SEMANTIC=1 \
AGENT_RUNTIME_EMBEDDING_BASE_URL=http://gpu-host:8000/v1 \
AGENT_RUNTIME_EMBEDDING_MODEL=bge-m3 \
  .venv/bin/python serve.py
```

实测日志：

```
extension.loaded {"kind": "extractor", "spec": "agents.extractor:OpsExtractor"}
memory.enabled {"extractor": "OpsExtractor", "semantic": true}
memory.semantic {"enabled": true, "cls": "SemanticMemory"}
```

**坑**：`SEMANTIC=1` 但没配 embedding 网关 → **启动失败**（刻意）。
另外没配 `EXTRACTOR` 时 `SEMANTIC` / `RECALL_K` 是空转的，现在会打
`memory.semantic_ignored` / `memory.recall_k_ignored`。

---

## 6. 会话多轮 + 跨副本

**场景**：同一 `session_id` 的多轮请求带上前几轮问答骨架，且换副本也能接上。

```bash
AGENT_RUNTIME_SESSION=1 \
AGENT_RUNTIME_SESSION_MAX_HISTORY=20 \
AGENT_RUNTIME_STORE=redis AGENT_RUNTIME_REDIS_HOST=10.0.0.5 \
  .venv/bin/python serve.py
```

响应 `vertex` 会带会话定位（实测字段）：

```
session_id · session_turns · session_persisted · session_expired · session_new · session_resumed
```

**坑**：`SESSION` 关着时带 `session_id` **不会**报错，但也不承接 —— 现在会回
`vertex.session_ignored=true` 并打一条 `session_ignored`。别把它当成"会话已生效"。

---

## 7. 多 agent 共享黑板 + 分布式 KV

```bash
AGENT_RUNTIME_BLACKBOARD=1 \
AGENT_RUNTIME_KV=redis AGENT_RUNTIME_REDIS_HOST=10.0.0.5 \
AGENT_RUNTIME_BLACKBOARD_PREFIX='bb:' \
  .venv/bin/python serve.py
```

实测日志：

```
blackboard.enabled {"mode": "distributed"}
blackboard.tools {"names": ["blackboard_read"]}
```

**坑**：`BLACKBOARD=1` 但 `KV=memory` → `mode=in-process`，**两个副本各写各的**。
跨副本 CAS 只有 `mode=distributed` 才有意义；`KV=redis` 连不上时现在是启动失败。

---

## 8. 多副本（workers + 分布式限流 + Redis）

```bash
AGENT_RUNTIME_WORKERS=4 \
AGENT_RUNTIME_RATE_LIMIT_DISTRIBUTED=1 \
AGENT_RUNTIME_RATE_LIMIT=60 \
AGENT_RUNTIME_KV=redis AGENT_RUNTIME_REDIS_HOST=10.0.0.5 \
AGENT_RUNTIME_STORE=redis AGENT_RUNTIME_REDIS_HOST=10.0.0.5 \
  .venv/bin/python serve.py
```

实测日志：

```
server.multi_worker {"workers": 4}
```

**坑**：多 worker **≈ 多副本**。不开 `RATE_LIMIT_DISTRIBUTED=1` 时，限流/配额/`audit_log`/
workflow 状态表各进程一份 → 实际阈值 × N。`/v1/info` 的 `rate_limit_distributed` 会如实报。

---

## 9. 观测（OTLP / Langfuse + 脱敏）

```bash
OTEL_EXPORTER_OTLP_ENDPOINT=http://langfuse:4318 \
OTEL_EXPORTER_OTLP_HEADERS='x-langfuse-public-key=pk-...' \
AGENT_RUNTIME_LOG_LEVEL=INFO \
  .venv/bin/python serve.py
```

实测日志：

```
otel.installed {...}
```

不配时是 `otel.disabled`（**不报错**：观测面 fail-open）。

**坑**：脱敏是**强制底线** —— `apikey/authorization/password` 与五类 OAuth 键
（`access_token` / `refresh_token` / `session_token` / `client_secret` / `private_key`）
不可关闭。裸 `token` 不在底线里（会和 `input_tokens` 撞名）。

---

## 10. 流式 + 审批续跑

```bash
AGENT_RUNTIME_STREAMING=1        # 默认就开
AGENT_RUNTIME_SANDBOX_TOOL=1     # 造一个需要审批的工具，验证挂起/续跑
  .venv/bin/python serve.py
```

时序：`POST /v1/turns/stream` → `accepted → started → step… → completed(WAITING_USER)`；
再 `POST /v1/turns/{ctx_id}/resume {"decision":true}` → 继续跑完。

**坑**：**跑完的回合会留一块墓碑**（264 字节，`phase=DONE`）。对它再 resume 是 **409**
（已完成，别重试），不是 404（不存在，去查 id）——两者语义不同，客户端要分开处理。
即使客户端不开启额外配置，结束回合一小时后可用 `AGENT_RUNTIME_TOMBSTONE_TTL_S` 定期清理。

---

## 11. 自查清单（配完之后按顺序打勾）

```bash
curl -s localhost:8000/healthz            # 活着
curl -s localhost:8000/readyz | jq .ready # 依赖齐了（关键依赖坏 → 503）
curl -s localhost:8000/v1/info | jq '.features, .config'     # 自述：哪些面开了
curl -s localhost:8000/v1/tools | jq '.count, .configured'   # 工具表：几个、配没配
curl -s localhost:8000/v1/capabilities | jq '.counts'        # 派发器申报的保障
grep -E "memory.enabled|resources.enabled|knowledge.enabled|blackboard.enabled|sandbox.tool" <启动日志>
```

六条全对，才算"这套组合真的生效了"。
