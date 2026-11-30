#!/usr/bin/env bash
# verify.sh — 一键验收。任何一步失败即整体失败。
#
#   ./verify.sh          全量
#   ./verify.sh -q       只跑测试，不跑 demo
set -uo pipefail
cd "$(dirname "$0")"

QUIET="${1:-}"

# 项目现在依赖 tiktoken / prometheus_client / jsonschema / redis。
# 有 venv 就用 venv 的 python —— 否则依赖相关的用例会静默退化（"配置了没生效"的经典形态）。
if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
  PY_NOTE="(venv)"
else
  PY="python3"
  PY_NOTE="(system python：未装依赖，部分能力会降级)"
fi
echo "  解释器: $PY $PY_NOTE"
FAIL=0
line() { printf '%s\n' "────────────────────────────────────────────────────────────────"; }
title() { line; printf '  %s\n' "$1"; line; }

title "Turing Agent Runtime 验收"

# ① 语法
printf '① 语法编译 ... '
if out=$("$PY" -m compileall -q . 2>&1); then
  echo "OK"
else
  echo "FAIL"; echo "$out" | head -20; FAIL=1
fi

# ② 全量测试
printf '② 单元 + 集成测试 ... '
out=$("$PY" -m unittest discover -s tests -t . 2>&1)
if echo "$out" | tail -1 | grep -q '^OK'; then
  echo "$(echo "$out" | grep -E '^Ran ' | tail -1)"
else
  echo "FAIL"; echo "$out" | tail -30; FAIL=1
fi

# ③ 契约自洽性（单独点名，因为这是最容易被忽略的一类）
printf '③ 契约自洽性 ... '
if "$PY" -m unittest tests.test_integration -q 2>&1 | tail -1 | grep -q '^OK'; then
  echo "OK"
else
  echo "FAIL"; FAIL=1
fi

# ③b 文档事实核对（README 里的数字必须与实际一致）
#
# 为什么把文档放进验收门禁：README 里的"138 模块 / 15 协议 / 2167 用例"
# 会随代码漂移，而**文档错了不会让构建失败** —— 漂很久也没人知道。
# 本仓的纪律是"文档可以写错，测试不会"，那就把文档也纳入测试。
printf '③b 文档事实核对 ... '
if "$PY" scripts/check_readme_facts.py >/tmp/readme-facts.log 2>&1; then
  echo "OK"
else
  echo "FAIL"; FAIL=1
  grep -E 'FAIL|不符' /tmp/readme-facts.log | head -5 | sed 's/^/     /'
fi

# ③c 配置默认值核对（文档承诺的默认值必须与生产路径一致）
#
# 为什么单独一道：README 的数字门禁查得出"模块数漂了"，
# 查不出"默认值反了"。真实踩过 —— 文档说该用标定档，生产路径用保守档，
# 纯中文预算高估 1.57x，白扔 36%。
printf '③c 配置默认值核对 ... '
if "$PY" scripts/check_config_defaults.py >/tmp/cfg-defaults.log 2>&1; then
  echo "OK"
else
  echo "FAIL"; FAIL=1
  grep -E 'FAIL|不一致' /tmp/cfg-defaults.log | head -5 | sed 's/^/     /'
fi

# ③d 开放项时效（"测完了但文档还写着没做"是这类仓最容易漂的一种）
#
# 为什么单独一道：`check_readme_facts.py` 只校验数字，校验不了"这条还在不在
# 待办里"。官网曾挂着「8 worker 曲线 · 需第二台机器」，而 64 核池上早已跑完；
# `CAPACITY.md §9` 写「长稳只跑了 20 分钟」，同一份文件里就有 150 分钟的数据。
# 这里强制每条开放项带 `<!-- checked: YYYY-MM-DD -->`，过期即红。
printf '③d 开放项时效 ... '
if "$PY" scripts/check_open_items.py >/tmp/open-items.log 2>&1; then
  echo "OK"
else
  echo "FAIL"; FAIL=1
  grep -E "缺少|过期|不存在|找不到" /tmp/open-items.log | head -5 | sed 's/^/     /'
fi

# ③e 环境变量文档覆盖（代码读的变量必须能在部署手册里查到）
#
# 为什么单独一道：serve.py 读了 79 个 `AGENT_RUNTIME_*`，漏掉的那一批里包括
# `SANDBOX_ALLOW` / `SANDBOX_TIER`（沙箱白名单与风险档）和 `WORKFLOW_*`（容量）——
# 运维看不到这些名字，只能读源码或猜。反向也查：文档写了但代码不读 = 死配置。
printf '③e 环境变量文档 ... '
if "$PY" scripts/check_env_docs.py >/tmp/env-docs.log 2>&1; then
  echo "OK"
else
  echo "FAIL"; FAIL=1
  grep -E "^-" /tmp/env-docs.log | head -8 | sed 's/^/     /'
fi

# ③f 文档新鲜度（不许有作者本机的绝对路径 / 过期版本号）
#
# 两处都真踩过：`QUICKSTART.md` 第一条命令是 `cd /Users/supre/...`（别人照抄必失败），
# `DEPLOY.md` 的示例输出写着 `version=0.1.0`（实际 0.8.0，照着对日志会以为装错了）。
printf '③f 文档新鲜度 ... '
if "$PY" scripts/check_doc_freshness.py >/tmp/doc-fresh.log 2>&1; then
  echo "OK"
else
  echo "FAIL"; FAIL=1
  grep -E "^-" /tmp/doc-fresh.log | head -5 | sed 's/^/     /'
fi

# ④ 端到端 demo
if [ "$QUIET" != "-q" ]; then
  printf '④ 端到端场景 ... '
  if out=$("$PY" demo/run.py 2>&1); then
    n_pass=$(echo "$out" | grep -c '断言:.*→ PASS' || true)
    n_fail=$(echo "$out" | grep -c '断言:.*→ FAIL' || true)
    echo "$(echo "$out" | grep -E '完成：' | tail -1) (断言 PASS=$n_pass FAIL=$n_fail)"
    [ "$n_fail" -ne 0 ] && FAIL=1
  else
    echo "FAIL"; echo "$out" | tail -30; FAIL=1
  fi
fi

# ⑤ HTTP 服务层（用 serve 的用例做门禁：端点/状态码/SSE/探针）
if [ "$QUIET" != "-q" ]; then
  printf '⑤ HTTP 服务面 ... '
  if out=$("$PY" -m unittest tests.test_serve 2>&1) && echo "$out" | tail -1 | grep -q '^OK'; then
    echo "$(echo "$out" | grep -E '^Ran ' | tail -1)"
  else
    echo "FAIL"; echo "$out" | tail -20; FAIL=1
  fi
fi

# ⑥ 可选：真集群 / 真 Langfuse（需显式开启，否则跳过）
#    VERIFY_CLUSTER=1   起 Milvus 三容器集群并跑 46 个契约用例（约 3 分钟）
#    VERIFY_LANGFUSE=1  起 Langfuse 并真投递 + 读回（约 1 分钟）
if [ "${VERIFY_CLUSTER:-0}" = "1" ]; then
  printf '⑥ 真 Milvus 集群 ... '
  if out=$(bash scripts/verify_milvus_cluster.sh 2>&1) && echo "$out" | grep -q '集群契约全绿'; then
    echo "$(echo "$out" | grep -E '^Ran ' | tail -1)"
  else
    echo "FAIL"; echo "$out" | tail -15; FAIL=1
  fi
fi
if [ "${VERIFY_LANGFUSE:-0}" = "1" ]; then
  printf '⑦ 真 Langfuse 投递 ... '
  if out=$(bash scripts/verify_langfuse.sh 2>&1) && echo "$out" | grep -q '真投递 + 读回通过'; then
    echo "OK"
  else
    echo "FAIL"; echo "$out" | tail -15; FAIL=1
  fi
fi

line
if [ "$FAIL" -eq 0 ]; then
  echo "  ✅ 全部通过"
else
  echo "  ❌ 有失败项"
fi
line
exit "$FAIL"
