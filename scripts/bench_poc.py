#!/usr/bin/env python3
"""Benchmark 工具环境接入 Runtime —— **执行面** PoC。

这不是模型分。它回答的问题是：

    "把 benchmark 的工具集按回合下发给 Runtime，Runtime 能不能按它的规则
     （manifest / schema 校验 / 超时 / 结果规范化 / 预算计数）正确执行？"

三件事分别验证：

  * `--bfcl N`：取 BFCL simple_python 前 N 条，把**记录下来的模型调用**通过
    Runtime 的按回合工具集执行，统计"执行成功且调用集合一致"的比例；
    同时打印 BFCL 自己在这 N 条上的判定，便于对照（两者不是同一件事）。
  * `--tau-calls`：用 τ-bench retail 的真实 env + 真实工具，经 Runtime 执行
    若干只读调用，与直接调用 env 的结果逐字比对（验证有状态后端可用）。
  * 退出码：0 = 全部一致；1 = 有差异（PoC 不吞差异）。

用法：
    .venv/bin/python scripts/bench_poc.py --bfcl 20 --tau-calls
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from dataclasses import replace
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BFCL_PKG = pathlib.Path("/private/tmp/bfcl-venv/lib/python3.12/site-packages/bfcl_eval")
BFCL_DATA = BFCL_PKG / "data" / "BFCL_v4_simple_python.json"
BFCL_RESULTS = pathlib.Path(
    "/private/tmp/bfcl-results/deepseek-flash-bfcl/non_live/BFCL_v4_simple_python_result.json")
BFCL_SCORES = pathlib.Path(
    "/private/tmp/bfcl-scores/deepseek-flash-bfcl/non_live/BFCL_v4_simple_python_score.json")
TAU_ROOT = pathlib.Path("/private/tmp/tau-bench")


def _jsonl(path: pathlib.Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _resolve_impl(name: str):
    """BFCL 的函数名 → 真实实现（能解析就解析，不能就返回 None）。

    BFCL 的 `math_factorial` 对应 `math.factorial`。这里只做**前缀映射**，
    解析不到就诚实标成 stub —— 不假装执行过。
    """
    import importlib

    if "_" not in name:
        return None
    module, _, attr = name.partition("_")
    for mod_name in (module, f"{module}_{attr.split('_')[0]}"):
        try:
            mod = importlib.import_module(mod_name)
        except Exception:                                  # noqa: BLE001
            continue
        fn = getattr(mod, attr, None)
        if callable(fn):
            return fn
    return None


#: BFCL 用 Python 类型名（`dict` / `float` / `integer`），JSON Schema 要小写类型。
_JSON_TYPES = {"dict": "object", "object": "object", "list": "array", "array": "array",
               "string": "string", "integer": "integer", "int": "integer",
               "float": "number", "number": "number", "boolean": "boolean", "bool": "boolean",
               "any": None, "tuple": "array"}


def _bfcl_to_json_schema(params: dict) -> dict:
    """BFCL 的 `parameters` → 合法 JSON Schema 子集（只做形状转换，不改语义）。

    BFCL 用 `{"type": "dict", "properties": {"interval": {"type": "list",
    "items": {"type": "float"}}}}` 这种写法；`_parse_input_schema` 会用真正的
    jsonschema 校验器，所以必须转过来说得通 —— 否则"工具加载失败"会被误读成
    "Runtime 不支持 benchmark 工具"。
    """
    def conv_type(raw):
        out = dict(raw or {})
        t = out.get("type")
        if isinstance(t, str):
            mapped = _JSON_TYPES.get(t.lower(), t)
            if mapped is None:
                out.pop("type", None)
            else:
                out["type"] = mapped
        if isinstance(out.get("properties"), dict):
            out["properties"] = {k: conv_type(v) for k, v in out["properties"].items()}
        if isinstance(out.get("items"), dict):
            out["items"] = conv_type(out["items"])
        return out

    props = {k: conv_type(v) for k, v in (params.get("properties") or {}).items()}
    schema = {"type": "object", "properties": props}
    if params.get("required"):
        schema["required"] = list(params["required"])
    return schema


def run_bfcl(limit: int) -> int:
    from contracts import ExecCtx, Principal
    from plane.tool import Dispatcher, ToolRegistry
    from toolconfig import build_tools_from_specs

    rows = _jsonl(BFCL_DATA)[:limit]
    recorded = {row["id"]: row for row in _jsonl(BFCL_RESULTS)}
    # BFCL 的 score 文件**只列失败项**（28 条 invalid + 一行汇总），
    # 所以"不在失败清单里"就等于 benchmark 判它有效 —— 早先按 `valid` 字段取真值，
    # 结果把 372 条通过全算成失败（0/20 是解析假象，不是分数）。
    failures: set[str] = set()
    if BFCL_SCORES.exists():
        for line in BFCL_SCORES.read_text(encoding="utf-8").splitlines():
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict) and "id" in obj and obj.get("valid") is False:
                failures.add(obj["id"])

    executed_ok = 0
    matched = 0
    stubbed = 0
    details: list[dict] = []
    for row in rows:
        case_id = row["id"]
        functions = row.get("function") or []
        specs = []
        impls = {}
        _alias_to_name = {}
        for fn in functions:
            impl = _resolve_impl(fn["name"])
            if impl is None:
                stubbed += 1
                impl = lambda **kw: {"stub": True}       # noqa: E731
            impls[fn["name"]] = impl
            _alias_to_name[fn["name"]] = fn["name"]
            params = fn.get("parameters") or {}
            specs.append({
                "name": fn["name"],
                "description": fn.get("description", ""),
                "input_schema": _bfcl_to_json_schema(params),
                "handler": "builtins:len",
                "side_effect": "read_only",
                "risk_tier": 0,
            })
        # 用 handler 占位建 manifest，再把实现换进 registry（保持 schema 校验路径）
        loaded = build_tools_from_specs(
            [{**s, "handler": "builtins:len"} for s in specs])
        reg = ToolRegistry()
        for man in loaded.manifests:
            impl_name = _alias_to_name.get(man.name, man.name)
            reg.register(man, lambda args, ctx, _n=impl_name: impls[_n](**args))
            # **别名**：BFCL 数据集声明 `math.factorial`，模型输出 `math_factorial`。
            # 这正是他们报告里 `underscore_to_dot` 那个开关负责的归一化；
            # Runtime 侧用"两个名字都能派发"来对齐，而不是改 benchmark 的数据。
            alias = man.name.replace(".", "_")
            if alias != man.name:
                try:
                    reg.register(replace(man, name=alias),
                                 lambda args, ctx, _n=impl_name: impls[_n](**args))
                except Exception:                      # noqa: BLE001 - 重名跳过
                    pass
        disp = Dispatcher(reg)
        e = ExecCtx(principal=Principal(user_id="bench", tenant="bench"), task_id=case_id)

        calls = (recorded.get(case_id) or {}).get("result") or []
        ok_all = True
        seen = []
        for frame in calls:
            for name, args_json in frame.items():
                try:
                    args = json.loads(args_json) if isinstance(args_json, str) else dict(args_json)
                except Exception:                            # noqa: BLE001
                    ok_all = False
                    continue
                seen.append(name)
                out = disp.invoke(name, args, e)
                if out.kind != "ok":
                    ok_all = False
        if ok_all:
            executed_ok += 1
        if seen == [list(f)[0] for f in calls if f]:
            matched += 1
        details.append({"id": case_id, "ok": ok_all, "calls": seen,
                        "bfcl_valid": case_id not in failures})

    print(f"BFCL simple_python 前 {limit} 条（**执行面**，不是模型分）")
    print(f"  执行成功（Runtime 派发无错）: {executed_ok}/{len(rows)}")
    print(f"  调用集合与记录一致          : {matched}/{len(rows)}")
    print(f"  未解析到真实实现（stub）    : {stubbed} 个函数")
    if BFCL_SCORES.exists():
        bfcl_ok = sum(1 for r in rows if r["id"] not in failures)
        print(f"  BFCL 自己对这 {len(rows)} 条的判定: {bfcl_ok}/{len(rows)}"
              f"（参考值：那是**模型分**，这里是执行面）")
    bad = [d for d in details if not d["ok"] or not d["calls"]]
    for d in bad[:5]:
        print("   ✗", d["id"], d["calls"])
    return 0 if executed_ok == len(rows) and matched == len(rows) else 1


def run_tau_calls() -> int:
    """τ-bench retail：真实工具 + 真实数据，经 Runtime 执行并与直调逐字比对。

    **不 import `tau_bench.envs.retail`**：那个包的 `user.py` 依赖 litellm（用户
    模拟器），而这里只验工具层。所以直接加载 `tau_bench.envs.retail.tools` 下的
    工具类与 `data/*.json` —— 用的是 benchmark 的真实现与真数据，不是替身。
    """
    tools_dir = TAU_ROOT / "tau_bench" / "envs" / "retail" / "tools"
    data_dir = TAU_ROOT / "tau_bench" / "envs" / "retail" / "data"
    if not tools_dir.exists():
        print(f"τ-bench 不在 {TAU_ROOT}，跳过")
        return 0
    # **按文件路径加载工具**，不走包的 `__init__`：
    # `tau_bench/__init__.py` → `envs/base` → `user.py` → litellm（用户模拟器依赖）。
    # 我们只验工具层，不需要模拟器；把整条 import 链绕开会把"缺一个可选依赖"
    # 误报成"τ-bench 接不进来"。
    import importlib.util

    from contracts import ExecCtx, Principal
    from plane.tool import Dispatcher, ToolRegistry
    from toolconfig import build_tools_from_specs

    data = {
        "orders": json.loads((data_dir / "orders.json").read_text()),
        "users": json.loads((data_dir / "users.json").read_text()),
        "products": json.loads((data_dir / "products.json").read_text()),
    }
    impls: dict[str, Any] = {}
    specs = []
    tool_base: dict[str, Any] = {}
    exec(compile((TAU_ROOT / "tau_bench" / "envs" / "tool.py").read_text(),
                 "tool.py", "exec"), tool_base)

    for path in sorted(tools_dir.glob("*.py")):
        if path.stem == "__init__":
            continue
        src = path.read_text()
        # 把 `from tau_bench.envs.tool import Tool` 换成本地那份 Tool
        src = src.replace("from tau_bench.envs.tool import Tool", "Tool = _Tool")
        ns: dict[str, Any] = {"_Tool": tool_base["Tool"]}
        exec(compile(src, str(path), "exec"), ns)
        for obj in list(ns.values()):
            # exec 进 ns 的 `Tool` 基类也带 invoke/get_info（都会抛 NotImplemented），跳过
            if not isinstance(obj, type) or obj.__name__ == "Tool":
                continue
            if hasattr(obj, "invoke") and hasattr(obj, "get_info"):
                info = obj.get_info()["function"]
                name = info["name"]
                impls[name] = lambda args, _cls=obj: _cls.invoke(data, **args)
                specs.append({
                    "name": name,
                    "description": info.get("description", ""),
                    "input_schema": info.get("parameters") or {"type": "object", "properties": {}},
                    "handler": "builtins:len",
                    "side_effect": "read_only",
                    "risk_tier": 0,
                    "per_turn_limit": 100,
                })
    if not specs:
        print("τ-bench 工具没加载到，跳过")
        return 1

    loaded = build_tools_from_specs(specs)
    reg = ToolRegistry()
    for man in loaded.manifests:
        reg.register(man, lambda args, ctx, _n=man.name: impls[_n](args))
    disp = Dispatcher(reg)
    e = ExecCtx(principal=Principal(user_id="tau", tenant="tau"), task_id="tau-poc")

    email = next(iter(data["users"].values()))["email"]
    order_id = next(iter(data["orders"]))
    checks = [("find_user_id_by_email", {"email": email}),
              ("get_order_details", {"order_id": order_id}),
              ("get_product_details", {"product_id": next(iter(data["products"]))})]
    ok = 0
    for name, args in checks:
        direct = impls[name](args)
        via = disp.invoke(name, args, e)
        payload = getattr(via.result, "payload", None)
        same = via.kind == "ok" and json.dumps(payload, sort_keys=True, default=str) \
            == json.dumps(direct, sort_keys=True, default=str)
        print(f"  τ-bench {name}: 经 Runtime {via.kind} | 与直调一致={same}")
        ok += 1 if same else 0
    print(f"  τ-bench 工具集: {len(specs)} 个（真实实现 + 真实数据）")
    return 0 if ok == len(checks) else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="benchmark 工具环境 → Runtime 执行面 PoC")
    ap.add_argument("--bfcl", type=int, default=0, help="跑 BFCL simple_python 前 N 条")
    ap.add_argument("--tau-calls", action="store_true", help="跑 τ-bench retail 调用比对")
    a = ap.parse_args()
    rc = 0
    if a.bfcl:
        rc |= run_bfcl(a.bfcl)
    if a.tau_calls:
        rc |= run_tau_calls()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
