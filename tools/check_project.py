#!/usr/bin/env python3
"""一键项目完整性校验：
1. 官方 interface.schema.json 校验 assets/interface.json
2. 官方 pipeline.schema.json 校验 assets/resource/pipeline/*.json
3. 静态图引用完整性（entry / next / on_error / pipeline_override / TemplateMatch / group / option / preset）
4. Agent 自定义识别与自定义动作注册一致性 + MCP TASK_ENTRY_MAP 一致性
5. 资产安全红线与多选项 pipeline_override 冲突检测
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from jsonschema import Draft7Validator, Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT7, DRAFT202012

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agent.main import REGISTERED_ACTIONS, REGISTERED_RECOGNITIONS  # noqa: E402
from agent.mcp_server import TASK_ENTRY_MAP  # noqa: E402

SCHEMA_DIR = PROJECT_ROOT / "deps" / "tools"
INTERFACE_PATH = PROJECT_ROOT / "assets" / "interface.json"
PIPELINE_DIR = PROJECT_ROOT / "assets" / "resource" / "pipeline"
IMAGE_DIR = PROJECT_ROOT / "assets" / "resource" / "image"


def _build_local_registry(schema_dir: Path) -> Registry:
    def retrieve(uri: str) -> Resource:
        filename = uri.lstrip("./")
        candidate = schema_dir / filename
        if not candidate.exists():
            raise FileNotFoundError(f"未找到本地引用的 schema 文件: {uri} -> {candidate}")
        data = json.loads(candidate.read_text(encoding="utf-8"))
        spec = DRAFT7 if "draft-07" in data.get("$schema", "") else DRAFT202012
        return Resource.from_contents(data, default_specification=spec)

    return Registry(retrieve=retrieve)


def _validator_for(schema_path: Path):
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    uri = schema.get("$schema", "")
    cls = Draft7Validator if "draft-07" in uri or "draft/07" in uri else Draft202012Validator
    return cls(schema, registry=_build_local_registry(schema_path.parent))


def _extract_node_names(value: Any) -> list[str]:
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    names: list[str] = []
    for item in items:
        if isinstance(item, str):
            cleaned = re.sub(r"^(\[[^\]]+\])+", "", item)
            names.append(cleaned)
        elif isinstance(item, dict) and isinstance(item.get("name"), str):
            names.append(item["name"])
    return names


def _option_override_targets(opt_def: dict[str, Any]) -> set[tuple[str, str]]:
    """收集一个 option 所有可能覆写的 (node_name, field_name) 对。"""
    targets: set[tuple[str, str]] = set()
    ov = opt_def.get("pipeline_override") or {}
    for node_name, cfg in ov.items():
        if isinstance(cfg, dict):
            for field in cfg.keys():
                targets.add((node_name, field))
    for case in opt_def.get("cases", []):
        cov = case.get("pipeline_override") or {}
        for node_name, cfg in cov.items():
            if isinstance(cfg, dict):
                for field in cfg.keys():
                    targets.add((node_name, field))
    return targets


def check_all() -> list[str]:
    errors: list[str] = []

    interface_validator = _validator_for(SCHEMA_DIR / "interface.schema.json")
    pipeline_validator = _validator_for(SCHEMA_DIR / "pipeline.schema.json")

    interface_data = json.loads(INTERFACE_PATH.read_text(encoding="utf-8"))
    for err in interface_validator.iter_errors(interface_data):
        path = "/" + "/".join(str(p) for p in err.path)
        errors.append(f"[interface.schema] {path}: {err.message}")

    pipeline_files = sorted(
        p for p in PIPELINE_DIR.glob("*.json") if not p.name.startswith(".")
    )
    if not pipeline_files:
        errors.append(f"未在 {PIPELINE_DIR} 找到任何 pipeline JSON 文件")
        return errors

    all_nodes: dict[str, tuple[Path, dict[str, Any]]] = {}
    for file_path in pipeline_files:
        data = json.loads(file_path.read_text(encoding="utf-8"))
        for err in pipeline_validator.iter_errors(data):
            path = "/" + "/".join(str(p) for p in err.path)
            errors.append(f"[pipeline.schema:{file_path.name}] {path}: {err.message}")
        for node_name, node_def in data.items():
            if node_name.startswith("$"):
                continue
            if node_name in all_nodes:
                prev_file, _ = all_nodes[node_name]
                errors.append(
                    f"[duplicate-node] 节点 {node_name!r} 在 {prev_file.name} 与 {file_path.name} 重复定义"
                )
            all_nodes[node_name] = (file_path, node_def)

    # 校验所有 Pipeline 内部引用、TemplateMatch 模板文件 & Custom 注册
    registered_recos = set(REGISTERED_RECOGNITIONS)
    registered_actions = set(REGISTERED_ACTIONS)

    for node_name, (file_path, node_def) in all_nodes.items():
        if not isinstance(node_def, dict):
            continue
        for field in ("next", "on_error"):
            raw_val = node_def.get(field)
            raw_items = raw_val if isinstance(raw_val, list) else ([raw_val] if raw_val is not None else [])
            for item in raw_items:
                is_jump_back = (
                    (isinstance(item, str) and "[JumpBack]" in item)
                    or (isinstance(item, dict) and bool(item.get("jump_back")))
                )
                for target in _extract_node_names(item):
                    if target not in all_nodes:
                        errors.append(
                            f"[broken-ref:{file_path.name}] 节点 {node_name!r}.{field} 引用了不存在的节点 {target!r}"
                        )
                    elif is_jump_back:
                        _, target_def = all_nodes[target]
                        reco_type = target_def.get("recognition", "DirectHit")
                        if reco_type == "DirectHit" and "max_hit" not in target_def:
                            errors.append(
                                f"[infinite-jumpback:{file_path.name}] 节点 {node_name!r}.{field} "
                                f"以 [JumpBack] 引用了无 max_hit 的 DirectHit 节点 {target!r}"
                            )
        if node_def.get("recognition") == "TemplateMatch":
            tpl_val = node_def.get("template")
            tpl_list = tpl_val if isinstance(tpl_val, list) else ([tpl_val] if isinstance(tpl_val, str) else [])
            for tpl_name in tpl_list:
                if not (IMAGE_DIR / tpl_name).is_file():
                    errors.append(
                        f"[missing-template:{file_path.name}] 节点 {node_name!r} 引用了不存在的模板图片 {tpl_name!r}"
                    )
        if node_def.get("recognition") == "Custom":
            reco_name = node_def.get("custom_recognition")
            if reco_name not in registered_recos:
                errors.append(
                    f"[unregistered-reco:{file_path.name}] 节点 {node_name!r} 引用了未注册识别 {reco_name!r}"
                )
        if node_def.get("action") == "Custom":
            act_name = node_def.get("custom_action")
            if act_name not in registered_actions:
                errors.append(
                    f"[unregistered-action:{file_path.name}] 节点 {node_name!r} 引用了未注册动作 {act_name!r}"
                )

    # 校验 MCP TASK_ENTRY_MAP 引用的入口节点存在
    for mcp_key, (entry_node, _label) in TASK_ENTRY_MAP.items():
        if entry_node not in all_nodes:
            errors.append(f"[mcp-ref] TASK_ENTRY_MAP[{mcp_key!r}] 入口节点 {entry_node!r} 不存在")

    # 资产安全红线校验
    confirm_node = all_nodes.get("Popup_ConfirmGeneric")
    if confirm_node is not None:
        exp = str(confirm_node[1].get("expected", ""))
        for dangerous in ("确认", "确定"):
            if re.search(exp, dangerous):
                errors.append(
                    f"[safety-guard] Popup_ConfirmGeneric.expected ({exp!r}) 严禁匹配裸按钮 {dangerous!r}"
                )

    # 校验 interface.json 内部引用、default_case、preset 选项及 pipeline_override 冲突
    group_names = {g["name"] for g in interface_data.get("group", [])}
    options_map: dict[str, dict[str, Any]] = interface_data.get("option", {})
    option_names = set(options_map.keys())
    task_map: dict[str, dict[str, Any]] = {}

    if "opt_warehouse_sale" in options_map and options_map["opt_warehouse_sale"].get("default_case") != "off":
        errors.append("[safety-guard] opt_warehouse_sale.default_case 必须默认保持 'off'")

    global_opts = list(interface_data.get("global_option", []))
    for opt_name in global_opts:
        if opt_name not in option_names:
            errors.append(f"[interface-ref] global_option 引用了不存在的选项 {opt_name!r}")

    for opt_name, opt_def in options_map.items():
        cases = opt_def.get("cases", [])
        case_names = {c["name"] for c in cases}
        if cases and "default_case" in opt_def:
            dc = opt_def["default_case"]
            dc_list = dc if isinstance(dc, list) else [dc]
            for name in dc_list:
                if name not in case_names:
                    errors.append(f"[interface-ref] 选项 {opt_name!r} default_case={name!r} 不在 cases 中")
        for ov_node in (opt_def.get("pipeline_override") or {}).keys():
            if ov_node not in all_nodes:
                errors.append(
                    f"[interface-ref] 选项 {opt_name!r} pipeline_override 节点 {ov_node!r} 不存在"
                )
        for case in cases:
            for ov_node in (case.get("pipeline_override") or {}).keys():
                if ov_node not in all_nodes:
                    errors.append(
                        f"[interface-ref] 选项 {opt_name!r}.{case['name']!r} "
                        f"pipeline_override 节点 {ov_node!r} 不存在"
                    )

    for task in interface_data.get("task", []):
        task_map[task["name"]] = task
        entry = task["entry"]
        if entry not in all_nodes:
            errors.append(f"[interface-ref] 任务 {task['name']!r} 入口节点 {entry!r} 不存在")
        for g in task.get("group", []):
            if g not in group_names:
                errors.append(f"[interface-ref] 任务 {task['name']!r} 分组 {g!r} 未定义")
        task_opts = list(task.get("option", []))
        for opt_name in task_opts:
            if opt_name not in option_names:
                errors.append(f"[interface-ref] 任务 {task['name']!r} 选项 {opt_name!r} 未定义")
        for ov_node in (task.get("pipeline_override") or {}).keys():
            if ov_node not in all_nodes:
                errors.append(
                    f"[interface-ref] 任务 {task['name']!r} pipeline_override 节点 {ov_node!r} 不存在"
                )
        # 检查同一任务绑定的全局选项 + 任务选项之间是否存在同节点 custom_action_param 覆写冲突
        seen_targets: dict[tuple[str, str], str] = {}
        for opt_name in global_opts + task_opts:
            if opt_name not in options_map:
                continue
            for pair in _option_override_targets(options_map[opt_name]):
                prev_opt = seen_targets.get(pair)
                if prev_opt is not None and prev_opt != opt_name:
                    errors.append(
                        f"[override-collision] 任务 {task['name']!r} 的选项 {prev_opt!r} 与 {opt_name!r} "
                        f"同时覆写节点 {pair[0]!r}.{pair[1]!r}，将导致浅合并参数丢失"
                    )
                seen_targets[pair] = opt_name

    for preset in interface_data.get("preset", []):
        for item in preset.get("task", []):
            tname = item["name"]
            if tname not in task_map:
                errors.append(
                    f"[interface-ref] 预设 {preset['name']!r} 引用了不存在的任务 {tname!r}"
                )
                continue
            allowed_task_opts = set(task_map[tname].get("option", []))
            for opt_name, opt_val in (item.get("option") or {}).items():
                if opt_name not in options_map:
                    errors.append(
                        f"[interface-ref] 预设 {preset['name']!r}.{tname!r} 引用了不存在的选项 {opt_name!r}"
                    )
                elif opt_name not in allowed_task_opts:
                    errors.append(
                        f"[interface-ref] 预设 {preset['name']!r}.{tname!r} 选项 {opt_name!r} 未挂载在该任务上"
                    )
                else:
                    cases = options_map[opt_name].get("cases", [])
                    if cases:
                        valid_cases = {c["name"] for c in cases}
                        vals = opt_val if isinstance(opt_val, list) else [opt_val]
                        for v in vals:
                            if v not in valid_cases:
                                errors.append(
                                    f"[interface-ref] 预设 {preset['name']!r}.{tname!r}.{opt_name!r} "
                                    f"引用了不存在的选项值 {v!r}"
                                )
        if preset["name"] == "zero_spend_verify":
            startup_item = next((t for t in preset.get("task", []) if t["name"] == "startup_and_home"), None)
            if not startup_item or (startup_item.get("option") or {}).get("opt_zero_spend_lock") != "on":
                errors.append("[safety-guard] zero_spend_verify 预设必须启用 startup_and_home.opt_zero_spend_lock='on'")

    return errors


def main() -> int:
    errors = check_all()
    if errors:
        print(f"校验失败，共发现 {len(errors)} 个问题：", file=sys.stderr)
        for idx, err in enumerate(errors, 1):
            print(f"  {idx}. {err}", file=sys.stderr)
        return 1
    print("全部 Schema 校验、节点图引用、模板文件、选项冲突、安全红线与 Agent 注册检查均已通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
