"""B 阶段桌面端多轮工具调用计划编排器（仅查询与提议计划，不执行确认与写入）。"""

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

from boardguard.adapters.deepseek import (
    DEEPSEEK_API_URL,
    DEEPSEEK_MODEL,
    DeepSeekClient,
    resolve_deepseek_api_key,
)
from boardguard.core.errors import BoardGuardError
from boardguard.core.project import REPO_ROOT, compute_manifest
from boardguard.workflow.session import (
    DEFAULT_ARCHIVE_ROOT,
    create_plan_step,
    find_component_step,
    get_attribute_step,
    init_task,
)

_PHASE0_SCRIPTS = REPO_ROOT / "阶段零技术验证" / "实验脚本"
if str(_PHASE0_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_PHASE0_SCRIPTS))

from 运行变更实验 import read_json, write_json  # noqa: E402

MAX_MODEL_ROUNDS = 6

PLANNER_SYSTEM_PROMPT = (
    "你是 BoardGuard 的原理图改版规划助手。当前仅支持对本地单板单页嘉立创EDA工程中"
    "单个原理图器件实例的 Description（说明）字段提出修改计划。\n"
    "你必须严格按以下三步顺序逐轮调用工具，每轮只能发起 1 个工具调用：\n"
    "1. 先调用 find_component(designator) 按位号查找器件，获得 component_id。\n"
    "2. 再调用 get_attribute(component_id, field=\"Description\")，必须使用第一步返回的 component_id 读取当前实际 Description 值。\n"
    "3. 拿到实际 Description 值后，调用 propose_description(new_value) 提交修改后的完整说明文本。\n"
    "要求：\n"
    "- 若用户要求在现有说明末尾追加内容，必须完整保留 get_attribute 返回的原始文本再追加，不得删改或编造原文。\n"
    "- 严禁跳步、严禁单轮发送多个工具调用、严禁编造 component_id 或原值。\n"
    "- 若用户要求含糊、缺少目标位号或要求修改 Description 以外的内容（如阻值、料号、删件、连线、PCB 布局等），"
    "不要调用工具，直接用简洁中文说明需要澄清的点或超出当前支持范围。"
)

PLANNER_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "find_component",
            "description": "第一步只读查询：按原理图位号查找唯一器件，返回 component_id 和可用字段名（不返回属性值）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "designator": {
                        "type": "string",
                        "description": "目标原理图器件位号，例如 R2。",
                    }
                },
                "required": ["designator"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_attribute",
            "description": "第二步只读查询：凭 find_component 返回的 component_id 读取器件的 Description 属性及当前实际值（含嘉立创原生读回核对）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "component_id": {
                        "type": "string",
                        "description": "本任务第一次 find_component 成功返回的 component_id。",
                    },
                    "field": {
                        "type": "string",
                        "enum": ["Description"],
                        "description": "属性字段名，本轮只允许 Description。",
                    },
                },
                "required": ["component_id", "field"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_description",
            "description": "第三步：在获得真实 Description 原值后，提交修改后的完整 Description 文本以生成待用户确认的结构化计划。",
            "parameters": {
                "type": "object",
                "properties": {
                    "new_value": {
                        "type": "string",
                        "description": "拟修改后的完整 Description 文本。",
                    }
                },
                "required": ["new_value"],
                "additionalProperties": False,
            },
        },
    },
]

ALLOWED_TOOL_NAMES = frozenset({"find_component", "get_attribute", "propose_description"})


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def resolve_project_directory(project_input):
    """接受 .eprj3 文件路径或工程目录路径，统一返回工程目录 Path。"""
    if not project_input or not str(project_input).strip():
        raise BoardGuardError("PROJECT_NOT_SELECTED", "请先选择一个本地嘉立创 .eprj3 工程文件")
    target = Path(project_input).expanduser().resolve()
    if target.is_file():
        if target.suffix.lower() != ".eprj3":
            raise BoardGuardError(
                "UNSUPPORTED_PROJECT",
                f"所选文件不是 .eprj3 工程索引文件：{target.name}",
                details={"selected_path": str(target)},
            )
        return target.parent
    if target.is_dir():
        return target
    raise BoardGuardError("PROJECT_NOT_FOUND", f"所选工程路径不存在：{target}", exit_code=2)


def _parse_tool_arguments(tool_name, raw_args):
    try:
        parsed = json.loads(raw_args) if raw_args.strip() else {}
    except json.JSONDecodeError as exc:
        raise BoardGuardError(
            "INVALID_TOOL_ARGUMENTS",
            f"模型传给工具 {tool_name} 的参数不是有效 JSON：{exc}",
            details={"tool_name": tool_name},
        ) from exc
    if not isinstance(parsed, dict):
        raise BoardGuardError(
            "INVALID_TOOL_ARGUMENTS",
            f"模型传给工具 {tool_name} 的参数必须是 JSON 对象",
            details={"tool_name": tool_name},
        )
    return parsed


def _notify(on_progress, stage, text):
    if on_progress is not None:
        on_progress(stage, text)


def _list_task_artifacts(task_root):
    names = (
        "00_task.json",
        "01_find_component.json",
        "02_get_attribute.json",
        "03_plan.json",
        "03_model_exchange.json",
        "03_desktop_plan_summary.json",
        "04_contract.json",
        "04_confirmation.json",
        "05_execution.json",
        "tool_calls.json",
    )
    return [name for name in names if (task_root / name).is_file()]


def _persist_exchange_and_summary(
    *,
    task_root,
    project_dir,
    user_task,
    original_hashes_before,
    client,
    rounds,
    status,
    plan=None,
    clarification=None,
    error=None,
    max_rounds=MAX_MODEL_ROUNDS,
):
    original_hashes_after = compute_manifest(project_dir)
    original_preserved = original_hashes_after == original_hashes_before
    response_models = []
    for item in rounds:
        rm = item.get("response_model")
        if rm and rm not in response_models:
            response_models.append(rm)

    exchange = {
        "recorded_at": _utc_now(),
        "provider": getattr(client, "provider", "deepseek"),
        "endpoint": getattr(client, "endpoint", DEEPSEEK_API_URL),
        "request_model": getattr(client, "model", DEEPSEEK_MODEL),
        "response_models": response_models,
        "credential_source": getattr(client, "credential_source", "unspecified"),
        "max_rounds": max_rounds,
        "outcome": status,
        "rounds": rounds,
        "error": error,
    }
    write_json(task_root / "03_model_exchange.json", exchange)

    summary = {
        "status": status,
        "recorded_at": _utc_now(),
        "task_dir": str(task_root),
        "project_path": str(project_dir),
        "user_task": user_task,
        "request_model": exchange["request_model"],
        "response_models": response_models,
        "credential_source": exchange["credential_source"],
        "round_count": len(rounds),
        "original_hashes_before": original_hashes_before,
        "original_hashes_after": original_hashes_after,
        "original_preserved": original_preserved,
        "plan": plan,
        "clarification": clarification,
        "error": error,
        "tool_calls": read_json(task_root / "tool_calls.json") if (task_root / "tool_calls.json").is_file() else [],
        "artifacts": _list_task_artifacts(task_root),
    }
    write_json(task_root / "03_desktop_plan_summary.json", summary)
    # 写完 summary 后刷新一次 artifacts 列表，确保包含自身。
    summary["artifacts"] = _list_task_artifacts(task_root)
    write_json(task_root / "03_desktop_plan_summary.json", summary)
    return summary


def run_desktop_planning(
    project_input,
    user_task,
    *,
    api_key=None,
    env=None,
    model_client=None,
    cli=None,
    task_dir=None,
    use_eda_probe=True,
    max_rounds=MAX_MODEL_ROUNDS,
    on_progress=None,
):
    """运行桌面端 B 第一步编排：本地初始化任务 + DeepSeek 多轮工具查询 + 本地生成待确认计划。

    本轮只开放查询和提议计划，绝不执行确认、冻结契约或写入工程。
    """
    if not isinstance(user_task, str) or not user_task.strip():
        raise BoardGuardError("INVALID_USER_TASK", "请输入要执行的改版要求")
    task_text = user_task.strip()

    project_dir = resolve_project_directory(project_input)

    if model_client is None:
        resolved_key, cred_source = resolve_deepseek_api_key(ui_key=api_key, env=env)
        client = DeepSeekClient(
            resolved_key,
            model=DEEPSEEK_MODEL,
            endpoint=DEEPSEEK_API_URL,
            credential_source=cred_source,
        )
    else:
        client = model_client

    if task_dir is None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        resolved_task_dir = DEFAULT_ARCHIVE_ROOT / f"B阶段计划-{stamp}"
    else:
        resolved_task_dir = Path(task_dir).resolve()

    _notify(on_progress, "initializing", "正在检查工程并初始化任务...")
    init_res = init_task(
        project_path=project_dir,
        user_task=task_text,
        model_id=getattr(client, "model", DEEPSEEK_MODEL),
        task_dir=resolved_task_dir,
        cli=cli,
    )
    task_root = Path(init_res["task_dir"])
    task_meta = read_json(task_root / "00_task.json")
    original_hashes_before = task_meta["original_hashes_before"]

    # 仅向模型发送系统提示与用户需求；工程路径、整份网表和工程文件留在本地。
    messages = [
        {"role": "system", "content": PLANNER_SYSTEM_PROMPT},
        {"role": "user", "content": task_text},
    ]
    rounds = []
    stage = "NEED_FIND"

    try:
        for round_index in range(1, max_rounds + 1):
            _notify(on_progress, "connecting_model", f"连接模型（第 {round_index}/{max_rounds} 轮）...")
            response = client.chat_completions(messages=messages, tools=PLANNER_TOOLS)
            assistant_msg = response["message"]
            tool_calls = assistant_msg["tool_calls"]
            assistant_content = assistant_msg.get("content")

            round_record = {
                "round": round_index,
                "timestamp": _utc_now(),
                "request_model": response.get("request_model"),
                "response_model": response.get("response_model"),
                "response_id": response.get("response_id"),
                "finish_reason": response.get("finish_reason"),
                "usage": response.get("usage"),
                "assistant_content": assistant_content,
                "requested_tool_calls": [
                    {
                        "id": tc["id"],
                        "name": tc["function"]["name"],
                        "arguments_raw": tc["function"]["arguments"],
                    }
                    for tc in tool_calls
                ],
                "executed_tool": None,
            }
            rounds.append(round_record)

            # 模型只回文字、未发起工具调用：交由界面展示「需要澄清」。
            if not tool_calls:
                clarification = (assistant_content or "").strip() or "模型未发起查询工具调用，请补充明确的目标位号和说明内容。"
                _notify(on_progress, "needs_clarification", "需要澄清")
                return _persist_exchange_and_summary(
                    task_root=task_root,
                    project_dir=project_dir,
                    user_task=task_text,
                    original_hashes_before=original_hashes_before,
                    client=client,
                    rounds=rounds,
                    status="NEEDS_CLARIFICATION",
                    clarification=clarification,
                    max_rounds=max_rounds,
                )

            # 每轮只允许一个合法的工具调用。
            if len(tool_calls) > 1:
                raise BoardGuardError(
                    "MULTIPLE_TOOL_CALLS",
                    f"模型单轮发起了 {len(tool_calls)} 个工具调用，当前仅允许每轮按序执行 1 个工具调用",
                    details={"tool_names": [tc["function"]["name"] for tc in tool_calls]},
                )

            call = tool_calls[0]
            call_id = call["id"]
            tool_name = call["function"]["name"]
            raw_args = call["function"]["arguments"]

            if tool_name not in ALLOWED_TOOL_NAMES:
                raise BoardGuardError(
                    "UNEXPECTED_TOOL_NAME",
                    f"模型请求了未开放的工具：{tool_name}",
                    details={"tool_name": tool_name, "allowed_tools": sorted(ALLOWED_TOOL_NAMES)},
                )

            parsed_args = _parse_tool_arguments(tool_name, raw_args)
            round_record["requested_tool_calls"][0]["arguments"] = parsed_args

            if tool_name == "find_component":
                if stage != "NEED_FIND":
                    raise BoardGuardError(
                        "TOOL_ORDER_VIOLATION",
                        "当前阶段已完成器件查找，不允许乱序重复调用 find_component",
                        details={"stage": stage, "tool_name": tool_name},
                    )
                extra_keys = sorted(set(parsed_args) - {"designator"})
                designator = parsed_args.get("designator")
                if extra_keys or not isinstance(designator, str) or not designator.strip():
                    raise BoardGuardError(
                        "INVALID_TOOL_ARGUMENTS",
                        "find_component 必须且仅需传入非空字符串参数 designator",
                        details={"arguments": parsed_args},
                    )
                _notify(on_progress, "finding_component", f"查找器件 {designator.strip()}...")
                step_out = find_component_step(task_root, designator.strip())
                res = step_out["result"]
                # 只回传模型完成下一步所需的最小字段，工程路径留在本地。
                tool_payload = {
                    "ok": True,
                    "designator": res["designator"],
                    "component_id": res["component_id"],
                    "available_fields": res["available_fields"],
                }
                round_record["executed_tool"] = {
                    "name": tool_name,
                    "arguments": {"designator": designator.strip()},
                    "ok": True,
                    "result_sent_to_model": tool_payload,
                }
                messages.append(
                    {
                        "role": "assistant",
                        "content": assistant_content,
                        "tool_calls": [call],
                    }
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": json.dumps(tool_payload, ensure_ascii=False),
                    }
                )
                stage = "NEED_ATTR"
                continue

            if tool_name == "get_attribute":
                extra_keys = sorted(set(parsed_args) - {"component_id", "field"})
                component_id = parsed_args.get("component_id")
                field = parsed_args.get("field")
                if extra_keys or not isinstance(component_id, str) or not isinstance(field, str):
                    raise BoardGuardError(
                        "INVALID_TOOL_ARGUMENTS",
                        "get_attribute 必须且仅需传入字符串参数 component_id 和 field",
                        details={"arguments": parsed_args},
                    )
                if stage == "NEED_PROPOSE":
                    raise BoardGuardError(
                        "TOOL_ORDER_VIOLATION",
                        "已读取目标说明，当前应提交计划而非重复调用 get_attribute",
                        details={"stage": stage, "tool_name": tool_name},
                    )
                if stage == "NEED_ATTR" and field.strip() != "Description":
                    raise BoardGuardError(
                        "UNSUPPORTED_QUERY_FIELD",
                        f"本轮桌面规划仅允许读取 Description 字段，模型请求了 {field}",
                        details={"requested_field": field, "allowed_field": "Description"},
                    )
                if stage == "NEED_ATTR":
                    _notify(on_progress, "reading_attribute", "读取说明（嘉立创EDA原生核对中）...")
                # 若 stage == NEED_FIND（跳过第一步）或 component_id 与第一步不一致，
                # A 阶段的 get_attribute_step 会在读取属性和调用嘉立创之前直接拒绝并记入 tool_calls.json。
                step_out = get_attribute_step(
                    task_root,
                    component_id=component_id.strip(),
                    field=field.strip(),
                    cli=cli,
                    use_eda_probe=use_eda_probe,
                )
                res = step_out["result"]
                tool_payload = {
                    "ok": True,
                    "designator": res["designator"],
                    "component_id": res["component_id"],
                    "field": res["field"],
                    "current_value": res["current_value"],
                    "writable_by_whitelist": res["writable_by_whitelist"],
                    "allowed_write_operation": res["allowed_write_operation"],
                }
                round_record["executed_tool"] = {
                    "name": tool_name,
                    "arguments": {"component_id": component_id.strip(), "field": field.strip()},
                    "ok": True,
                    "result_sent_to_model": tool_payload,
                }
                messages.append(
                    {
                        "role": "assistant",
                        "content": assistant_content,
                        "tool_calls": [call],
                    }
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": json.dumps(tool_payload, ensure_ascii=False),
                    }
                )
                stage = "NEED_PROPOSE"
                continue

            if tool_name == "propose_description":
                extra_keys = sorted(set(parsed_args) - {"new_value"})
                new_value = parsed_args.get("new_value")
                if extra_keys or not isinstance(new_value, str) or not new_value.strip():
                    raise BoardGuardError(
                        "INVALID_TOOL_ARGUMENTS",
                        "propose_description 必须且仅需传入非空字符串参数 new_value",
                        details={"arguments": parsed_args},
                    )
                # 若未完成前两步查询，create_plan_step 会以 MISSING_PREREQUISITE 拒绝并记入调用日志。
                _notify(on_progress, "creating_plan", "正在生成待确认计划...")
                plan_out = create_plan_step(
                    task_root,
                    new_value=new_value,
                    operation="update_schematic_description",
                )
                plan = plan_out["plan"]
                tool_payload = {
                    "ok": True,
                    "status": "PENDING_CONFIRMATION",
                    "plan_sha256": plan["plan_sha256"],
                    "designator": plan["target"]["designator"],
                    "field": plan["target"]["field"],
                }
                round_record["executed_tool"] = {
                    "name": tool_name,
                    "arguments": {"new_value": new_value},
                    "ok": True,
                    "result_sent_to_model": tool_payload,
                }
                _notify(on_progress, "awaiting_confirmation", "等待确认")
                return _persist_exchange_and_summary(
                    task_root=task_root,
                    project_dir=project_dir,
                    user_task=task_text,
                    original_hashes_before=original_hashes_before,
                    client=client,
                    rounds=rounds,
                    status="AWAITING_CONFIRMATION",
                    plan=plan,
                    max_rounds=max_rounds,
                )

        raise BoardGuardError(
            "MAX_ROUNDS_EXCEEDED",
            f"模型在 {max_rounds} 轮请求内未完成查询与计划提议，任务已停止",
            details={"max_rounds": max_rounds},
        )
    except BoardGuardError as exc:
        if (
            rounds
            and rounds[-1].get("executed_tool") is None
            and len(rounds[-1].get("requested_tool_calls") or []) == 1
        ):
            req_tc = rounds[-1]["requested_tool_calls"][0]
            rounds[-1]["executed_tool"] = {
                "name": req_tc.get("name"),
                "arguments": req_tc.get("arguments"),
                "ok": False,
                "error": exc.to_dict(),
            }
        _persist_exchange_and_summary(
            task_root=task_root,
            project_dir=project_dir,
            user_task=task_text,
            original_hashes_before=original_hashes_before,
            client=client,
            rounds=rounds,
            status="FAILED",
            error=exc.to_dict(),
            max_rounds=max_rounds,
        )
        raise BoardGuardError(
            exc.code,
            exc.message,
            details={**exc.details, "task_dir": str(task_root)},
            exit_code=exc.exit_code,
        ) from exc
