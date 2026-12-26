"""B 阶段桌面端多轮工具调用计划编排器（仅查询与提议计划，不执行确认与写入）。"""

from datetime import datetime, timezone
import inspect
import json
import math
from pathlib import Path
import re
import sys

from boardguard.adapters.deepseek import (
    DEEPSEEK_API_URL,
    DEEPSEEK_MODEL,
    DeepSeekClient,
    resolve_deepseek_api_key,
)
from boardguard.adapters.openai_compatible import (
    DEFAULT_PLANNING_TIMEOUT_SECONDS,
    MAX_TIMEOUT_SECONDS,
    MIN_RUNTIME_TIMEOUT_SECONDS,
    MODEL_PROVIDER_CUSTOM,
    MODEL_PROVIDER_DEEPSEEK,
    OpenAICompatibleClient,
    _raise_if_credential_echoed,
    normalize_model_provider,
    normalize_openai_endpoint,
    resolve_custom_api_key,
    sanitize_secret,
    validate_timeout_seconds,
)
from boardguard.core.contract import (
    EDIT_MODE_APPEND,
    EDIT_MODE_REPLACE,
    normalize_edit_mode,
)
from boardguard.core.errors import BoardGuardError
from boardguard.core.paths import ensure_runtime_import_paths
from boardguard.core.project import (
    REPO_ROOT,
    compute_manifest,
    list_component_designator_counts,
    list_component_designators,
)
from boardguard.workflow.planning_guard import (
    STATUS_AWAITING_CONFIRMATION,
    STATUS_CONDITION_NOT_MET,
    STATUS_FAILED,
    STATUS_NEEDS_CLARIFICATION,
    STATUS_OUT_OF_SCOPE,
    STATUS_PLANNING_PAUSED,
    STATUS_PLAN_NOT_GENERATED,
    STATUS_READONLY_QUERY_COMPLETED,
    STOP_REASON_PLAN_GENERATED,
    STOP_REASON_TARGET_TEXT_MISMATCH,
    build_planning_correction_prompt,
    check_target_designator_alignment,
    default_stop_summary,
    detect_false_completion_claim,
    evaluate_designator_access,
    evaluate_text_only_reply,
    parse_user_requirement,
    validate_proposal_against_requirement,
)
from boardguard.workflow.session import (
    DEFAULT_ARCHIVE_ROOT,
    _verify_task_attribute_evidence,
    create_plan_step,
    find_component_step,
    get_attribute_step,
    init_task,
)

ensure_runtime_import_paths()

from 运行变更实验 import read_json, write_json  # noqa: E402

MAX_MODEL_ROUNDS = 6
MAX_PLANNING_CORRECTIONS = 1

PLANNER_APPEND_SYSTEM_PROMPT = (
    "你是 BoardGuard 的原理图改版规划助手。当前处于「追加说明（append）」模式，仅支持对本地单板单页嘉立创EDA工程中"
    "单个原理图器件实例的 Description（说明）字段末尾追加内容（或对已有明确空字符串说明进行首次填写），原始说明文本由本地程序完整保留。\n"
    "权限与阶段边界（必须严格区分）：\n"
    "- 你只负责只读查询与生成待审批计划，没有直接修改、保存或验收工程的权限。\n"
    "- find_component、get_attribute 均为只读查询操作，不修改工程。\n"
    "- propose_description_append 只提交追加计划，在本地生成待用户审批的结构化方案，不会写入或修改真实工程。\n"
    "- 计划生成成功后，由 BoardGuard 桌面端向用户展示完整计划并提供确认界面；只有用户在桌面界面明确点击确认后，"
    "才由本地可信系统在独立副本上执行实际写入、保存、关闭重开与独立验收。\n"
    "- 当用户的修改目标、前提条件与说明文案已经明确，且用户说「先展示计划」「先给我看方案」「等我确认/批准后再执行」时，"
    "通常意味着应先调用 propose_description_append(suffix) 生成待审批计划，无需在聊天中再次向用户申请生成计划的许可。\n"
    "你必须严格按以下三步顺序逐轮调用工具，每轮只能发起 1 个工具调用：\n"
    "1. find_component(designator)：按位号查找器件，获得 component_id。\n"
    "2. get_attribute(component_id, field=\"Description\")：必须使用第一步返回的 component_id 读取当前实际 Description 值。\n"
    "3. 核实实际值与用户条件均满足后，仅调用 propose_description_append(suffix) 提交要追加到原说明末尾的后缀文本。\n"
    "必须遵守的安全要求：\n"
    "- suffix 只提交追加正文。用户用引号界定正文时，逐字保留引号内全部字符（包括首尾空格、标点和换行），不含外层引号。"
    "除非用户另有明确分隔要求，禁止为排版自行增删空格、标点或换行。不要重复、删除或改写原文。"
    "若 get_attribute 返回的已有 Description 原值为明确空字符串 \"\"，在满足用户条件时直接通过 propose_description_append(suffix) 提交要首次填写的完整非空文本。\n"
    "- 严禁调用 propose_description、严禁传入 new_value、严禁提交空字符串或纯空白后缀，禁止将追加操作改为整条替换。\n"
    "- 严禁跳步、严禁单轮发送多个工具调用、严禁编造 component_id 或原值、严禁生成或执行任意代码。\n"
    "- 严禁将普通交互文本（如「方案我看过了，确认执行吧」）解释为正式工程写入授权；严禁自行宣称已经成功修改工程或已经验收通过。\n"
    "- 若用户仅要求只读查询/查看说明、或明确要求暂停/先别出方案/取消任务、或工程实际状态不满足用户条件（如仅为空时填写但当前非空）、"
    "或缺少明确可核验的目标文案、或存在互相矛盾的约束，不要调用提议工具，直接用简洁中文说明查询结果、暂停状态或需要澄清的具体点。\n"
    "- 若用户要求删除/替换原有说明，或要求修改 Description 以外的内容（如阻值、容值、封装、型号、采购料号、删件、连线、PCB 布局等），"
    "请明确说明当前支持范围或请用户切换模式，不得擅自将换料、改阻值等硬件任务降级为修改说明文字。"
)

PLANNER_REPLACE_SYSTEM_PROMPT = (
    "你是 BoardGuard 的原理图改版规划助手。当前处于「替换整条说明（replace）」模式，仅支持对本地单板单页嘉立创EDA工程中"
    "单个原理图器件实例的 Description（说明）字段提出修改计划。\n"
    "权限与阶段边界（必须严格区分）：\n"
    "- 你只负责只读查询与生成待审批计划，没有直接修改、保存或验收工程的权限。\n"
    "- find_component、get_attribute 均为只读查询操作，不修改工程。\n"
    "- propose_description 只提交替换计划，在本地生成待用户审批的结构化方案，不会写入或修改真实工程。\n"
    "- 计划生成成功后，由 BoardGuard 桌面端向用户展示完整计划并提供确认界面；只有用户在桌面界面明确点击确认后，"
    "才由本地可信系统在独立副本上执行实际写入、保存、关闭重开与独立验收。\n"
    "- 当用户的修改目标、前提条件与说明文案已经明确，且用户说「先展示计划」「先给我看方案」「等我确认/批准后再执行」时，"
    "通常意味着应先调用 propose_description(new_value) 生成待审批计划，无需在聊天中再次向用户申请生成计划的许可。\n"
    "你必须严格按以下三步顺序逐轮调用工具，每轮只能发起 1 个工具调用：\n"
    "1. find_component(designator)：按位号查找器件，获得 component_id。\n"
    "2. get_attribute(component_id, field=\"Description\")：必须使用第一步返回的 component_id 读取当前实际 Description 值。\n"
    "3. 核实实际值与用户条件均满足后，调用 propose_description(new_value) 提交修改后的完整说明文本。\n"
    "必须遵守的安全要求：\n"
    "- 若用户要求保留原文并追加内容，必须完整保留 get_attribute 返回的原始文本再追加，不得删改或编造原文；"
    "若已有说明原值为明确空字符串 \"\"，在满足用户条件时直接提交要首次填写的非空完整文本。\n"
    "- 严禁跳步、严禁单轮发送多个工具调用、严禁编造 component_id 或原值、严禁生成或执行任意代码。\n"
    "- 严禁将普通交互文本（如「方案我看过了，确认执行吧」）解释为正式工程写入授权；严禁自行宣称已经成功修改工程或已经验收通过。\n"
    "- 若用户仅要求只读查询/查看说明、或明确要求暂停/先别出方案/取消任务、或工程实际状态不满足用户条件（如仅为空时填写但当前非空）、"
    "或缺少明确可核验的目标文案、或存在互相矛盾的约束，不要调用提议工具，直接用简洁中文说明查询结果、暂停状态或需要澄清的具体点。\n"
    "- 若用户要求修改 Description 以外的内容（如阻值、容值、封装、型号、采购料号、删件、连线、PCB 布局等），"
    "请明确说明当前支持范围，不得擅自将换料、改阻值等硬件任务降级为修改说明文字。"
)

PLANNER_SYSTEM_PROMPT = PLANNER_APPEND_SYSTEM_PROMPT

_BASE_READONLY_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "find_component",
            "description": "第一步只读查询（不会修改工程）：按原理图位号查找唯一器件，返回 component_id 和可用字段名（不返回属性值）。",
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
            "description": "第二步只读查询（不会修改工程）：凭 find_component 返回的 component_id 读取器件的 Description 属性及当前实际值（含嘉立创EDA原生读回核对）。",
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
]

_PROPOSE_APPEND_TOOL = {
    "type": "function",
    "function": {
        "name": "propose_description_append",
        "description": (
            "第三步只读规划（追加模式，只提交待用户审批的追加计划，不会修改或写入真实工程）："
            "在获得真实 Description 原值且确认需求与条件满足后，仅提交需要追加到原说明末尾的后缀文本（suffix）。"
            "本地程序会完整保留原文并按「原文 + suffix」生成待确认计划，由 BoardGuard 桌面端提供确认界面；"
            "实际副本修改、保存、重开与独立验收均在用户点击确认后由本地系统执行。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "suffix": {
                    "type": "string",
                    "description": (
                        "只填追加的非空白正文，逐字保留用户指定的文字，包括引号内的首尾空格、标点和换行。"
                        "不含界定正文的外层引号。仅按用户明确要求添加分隔符，禁止自行补排版空格、标点或换行。"
                    ),
                }
            },
            "required": ["suffix"],
            "additionalProperties": False,
        },
    },
}

_PROPOSE_REPLACE_TOOL = {
    "type": "function",
    "function": {
        "name": "propose_description",
        "description": (
            "第三步只读规划（替换模式，只提交待用户审批的替换计划，不会修改或写入真实工程）："
            "在获得真实 Description 原值且确认需求与条件满足后，提交修改后的完整 Description 文本（new_value）生成待确认计划，"
            "由 BoardGuard 桌面端提供确认界面；实际副本修改、保存、重开与独立验收均在用户点击确认后由本地系统执行。"
        ),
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
}

PLANNER_APPEND_TOOLS = [*_BASE_READONLY_TOOLS, _PROPOSE_APPEND_TOOL]
PLANNER_REPLACE_TOOLS = [*_BASE_READONLY_TOOLS, _PROPOSE_REPLACE_TOOL]
PLANNER_TOOLS = PLANNER_APPEND_TOOLS

ALLOWED_APPEND_TOOL_NAMES = frozenset({"find_component", "get_attribute", "propose_description_append"})
ALLOWED_REPLACE_TOOL_NAMES = frozenset({"find_component", "get_attribute", "propose_description"})
ALLOWED_TOOL_NAMES = ALLOWED_APPEND_TOOL_NAMES


def get_planner_tools(edit_mode=EDIT_MODE_APPEND):
    mode = normalize_edit_mode(edit_mode)
    return PLANNER_APPEND_TOOLS if mode == EDIT_MODE_APPEND else PLANNER_REPLACE_TOOLS


def get_planner_system_prompt(edit_mode=EDIT_MODE_APPEND):
    mode = normalize_edit_mode(edit_mode)
    return PLANNER_APPEND_SYSTEM_PROMPT if mode == EDIT_MODE_APPEND else PLANNER_REPLACE_SYSTEM_PROMPT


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
    def unique_append_args(pairs):
        # JSON 默认取最后出现的同名参数，不能把两份不同的 suffix 当成唯一提议。
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise BoardGuardError("INVALID_TOOL_ARGUMENTS", "追加提议中存在重复参数，无法确定唯一的追加正文")
        return obj

    hook = unique_append_args if tool_name == "propose_description_append" else None
    try:
        parsed = json.loads(raw_args, object_pairs_hook=hook) if raw_args.strip() else {}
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


# 仅用于限制纠偏范围。NONE 也可能是未识别的分隔指令（如“中间补个逗号”）。
# 只检查已经屏蔽正文的指令，未知附加要求不重试，不用此表达式提取正文或授权目标。
_PLAIN_APPEND_INSTRUCTION = re.compile(
    r"(?:(?P<condition>(?:如果|若|仅当)\s*(?:[A-Za-z]+\d+[A-Za-z]?\s*的?)?\s*"
    r"(?:原|现有)?(?:说明|备注|Description)\s*(?:非空|不为空|为空)(?:时)?)\s*[，,]\s*(?:则|才|再)?)?"
    r"(?:请|只|仅|给|在|对|为|将|把|原理图|器件|位号|保留原文|[，,]|\s)*"
    r"(?:[A-Za-z]+\d+[A-Za-z]?)?"
    r"(?:的|原|现有|说明|备注|Description|末尾|后面|逐字|原样|直接|仅|只|保留原文|[，,]|\s)*"
    r"追加\s*(?:(?:的)?(?:完整)?(?:文字|内容|文本|后缀)(?:为|是|[:：])\s*)?<<SPAN_0>>"
    r"(?:[，,。；;！!\s]|逐字保留|原样保留|保留原文|其[他余]不变|不要修改其他器件|请|先展示计划|等我确认(?:后再执行)?)*",
    re.IGNORECASE,
)


def _append_space_difference(req, check):
    """只分类原校验器已经拒绝的提议。绝不生成或改写 suffix。"""
    identity = check.get("designator_check") or {}
    if not (
        check["stop_reason"] == STOP_REASON_TARGET_TEXT_MISMATCH
        and identity.get("authorized") is True
        and identity.get("target_identity_verified") is True
        and identity.get("edit_allowed") is True
    ):
        return None

    spec = req.target_text_spec
    sep = req.leading_separator_spec
    if (
        req.requested_edit_style != EDIT_MODE_APPEND
        or not req.literal_span_reliable or req.literal_span_issues
        or req.has_vague_modifier or req.user_deferred_decision
        or req.block_text is not None or len(req.spans) != 1
        or req.forbid_leading_space or sep.status != "NONE"
        or sep.forbidden_kinds or sep.zero_total_kinds
        or spec.status != "EXACT" or spec.leading_separator is not None
    ):
        return None
    span = req.spans[0]
    expected = check["expected_text"]
    if not (
        span.kind == "quote" and span.delimiter_style != "inline_backtick"
        and span.role == "target_value"
        and expected == spec.value == spec.body_value == span.inner
        and spec.accepted_values == (expected,)
    ):
        return None

    instruction = _PLAIN_APPEND_INSTRUCTION.fullmatch(req.placeholder_text)
    if not instruction or instruction["condition"] != req.precondition_spec.clause:
        return None
    actual = check["actual_text"]
    if actual == " " + expected:
        return "多"
    if expected == " " + actual:
        return "少"
    return None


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


_STATUS_TO_PROGRESS_STAGE = {
    STATUS_NEEDS_CLARIFICATION: ("needs_clarification", "需要澄清"),
    STATUS_READONLY_QUERY_COMPLETED: ("readonly_query_completed", "只读查询完成"),
    STATUS_PLANNING_PAUSED: ("planning_paused", "已暂停规划"),
    STATUS_CONDITION_NOT_MET: ("condition_not_met", "条件未满足"),
    STATUS_PLAN_NOT_GENERATED: ("plan_not_generated", "未生成计划"),
    STATUS_OUT_OF_SCOPE: ("out_of_scope", "超出当前范围"),
}


def _finalize_designator_check(record, *, status, stop_reason, plan_generated):
    """为持久化的目标授权审计证据补充规划任务最终结论，明确区分「目标身份授权通过」与「整个规划任务通过」。"""
    if not isinstance(record, dict):
        return None
    finalized = dict(record)
    finalized.setdefault("check_scope", "target_identity_only")
    finalized.setdefault(
        "target_identity_verified",
        bool(finalized.get("authorized") and finalized.get("requested_designator")),
    )
    finalized["planning_status"] = status
    finalized["planning_stop_reason"] = stop_reason
    finalized["planning_passed"] = bool(plan_generated)
    return finalized


def _accepts_kwarg(fn, name):
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _extract_client_timeout_seconds(client, default=None):
    raw = getattr(client, "timeout", None)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return default
    try:
        parsed = float(raw)
    except OverflowError:
        return default
    if not math.isfinite(parsed) or parsed <= 0:
        return default
    return parsed


def _build_timeout_audit(
    *,
    client,
    client_constructed_by_planner,
    explicit_timeout,
    client_accepts_timeout_kwarg,
):
    """构建诚实的超时审计记录，严格区分请求配置值、实际传递值与实际生效状态。"""
    client_declared = _extract_client_timeout_seconds(client, default=None)
    is_builtin_client = isinstance(client, OpenAICompatibleClient)

    if client_constructed_by_planner:
        effective = (
            float(explicit_timeout)
            if explicit_timeout is not None
            else float(client_declared if client_declared is not None else DEFAULT_PLANNING_TIMEOUT_SECONDS)
        )
        return {
            "requested_timeout_seconds": effective,
            "passed_timeout_seconds": effective,
            "client_declared_timeout_seconds": client_declared,
            "effective_timeout_seconds": effective,
            "effective_timeout_known": True,
            "client_accepts_timeout_kwarg": bool(client_accepts_timeout_kwarg),
            "timeout_source": "constructor_passed",
            "note": "由规划器内置构造标准客户端并通过构造函数传递规划超时参数。",
        }

    if explicit_timeout is not None:
        req_val = float(explicit_timeout)
        if client_accepts_timeout_kwarg:
            return {
                "requested_timeout_seconds": req_val,
                "passed_timeout_seconds": req_val,
                "client_declared_timeout_seconds": client_declared,
                "effective_timeout_seconds": req_val,
                "effective_timeout_known": True,
                "client_accepts_timeout_kwarg": True,
                "timeout_source": "call_kwarg_passed",
                "note": "已在每次 chat_completions 调用时显式传递 timeout 参数。",
            }
        # 旧式客户端签名不接受 timeout 参数：绝不将调用方期望值冒充为实际生效值。
        return {
            "requested_timeout_seconds": req_val,
            "passed_timeout_seconds": None,
            "client_declared_timeout_seconds": client_declared,
            "effective_timeout_seconds": "UNKNOWN",
            "effective_timeout_known": False,
            "client_accepts_timeout_kwarg": False,
            "timeout_source": "unknown_legacy_client_no_timeout_kwarg",
            "note": (
                "调用方请求了显式超时，但注入的旧式模型客户端 chat_completions 不支持 timeout 参数，"
                "本次未向客户端传递该值，实际生效超时无法确认，记录为 UNKNOWN。"
            ),
        }

    if is_builtin_client and client_declared is not None:
        return {
            "requested_timeout_seconds": None,
            "passed_timeout_seconds": None,
            "client_declared_timeout_seconds": client_declared,
            "effective_timeout_seconds": client_declared,
            "effective_timeout_known": True,
            "client_accepts_timeout_kwarg": bool(client_accepts_timeout_kwarg),
            "timeout_source": "builtin_client_default",
            "note": "未传入单次覆盖超时，由注入的内置标准客户端按其自身 timeout 属性执行。",
        }

    return {
        "requested_timeout_seconds": None,
        "passed_timeout_seconds": None,
        "client_declared_timeout_seconds": client_declared,
        "effective_timeout_seconds": "UNKNOWN",
        "effective_timeout_known": False,
        "client_accepts_timeout_kwarg": bool(client_accepts_timeout_kwarg),
        "timeout_source": "unknown_external_client",
        "note": "未传入覆盖超时且注入客户端非内置标准客户端，实际生效超时无法确认，记录为 UNKNOWN。",
    }


def _persist_exchange_and_summary(
    *,
    task_root,
    project_dir,
    user_task,
    edit_mode,
    original_hashes_before,
    client,
    rounds,
    status,
    plan=None,
    clarification=None,
    stop_reason=None,
    stop_summary=None,
    condition_check=None,
    designator_check=None,
    planning_correction=None,
    error=None,
    max_rounds=MAX_MODEL_ROUNDS,
    timeout_seconds=None,
    timeout_audit=None,
):
    original_hashes_after = compute_manifest(project_dir)
    original_preserved = original_hashes_after == original_hashes_before
    response_models = []
    for item in rounds:
        rm = item.get("response_model")
        if rm and rm not in response_models:
            response_models.append(rm)

    correction_record = dict(planning_correction) if isinstance(planning_correction, dict) else {
        "triggered": False,
        "count": 0,
        "max_corrections": MAX_PLANNING_CORRECTIONS,
        "origin": "planner_auto_correction",
        "is_real_user_input": False,
        "is_model_tool_call": False,
        "stage": None,
        "trigger_reason": None,
        "skipped_reason": None,
        "correction_round": None,
        "followup_round": None,
        "original_assistant_content": None,
        "correction_prompt": None,
        "followup_outcome": None,
        "final_status": status,
        "reached_max_rounds": False,
        "plan_generated": bool(plan),
    }
    correction_record["final_status"] = status
    correction_record["plan_generated"] = bool(plan)

    plan_generated_flag = bool(status == STATUS_AWAITING_CONFIRMATION and isinstance(plan, dict))
    final_designator_check = _finalize_designator_check(
        designator_check,
        status=status,
        stop_reason=stop_reason,
        plan_generated=plan_generated_flag,
    )

    if isinstance(timeout_audit, dict):
        resolved_timeout_audit = dict(timeout_audit)
    else:
        resolved_timeout_audit = _build_timeout_audit(
            client=client,
            client_constructed_by_planner=False,
            explicit_timeout=timeout_seconds if isinstance(timeout_seconds, (int, float)) and not isinstance(timeout_seconds, bool) else None,
            client_accepts_timeout_kwarg=_accepts_kwarg(getattr(client, "chat_completions", None), "timeout"),
        )
    resolved_timeout_seconds = resolved_timeout_audit["effective_timeout_seconds"]

    exchange = {
        "recorded_at": _utc_now(),
        "provider": getattr(client, "provider", "deepseek"),
        "endpoint": getattr(client, "endpoint", DEEPSEEK_API_URL),
        "request_model": getattr(client, "model", DEEPSEEK_MODEL),
        "response_models": response_models,
        "credential_source": getattr(client, "credential_source", "unspecified"),
        "edit_mode": edit_mode,
        "max_rounds": max_rounds,
        "timeout_seconds": resolved_timeout_seconds,
        "requested_timeout_seconds": resolved_timeout_audit["requested_timeout_seconds"],
        "passed_timeout_seconds": resolved_timeout_audit["passed_timeout_seconds"],
        "timeout_audit": resolved_timeout_audit,
        "outcome": status,
        "stop_reason": stop_reason,
        "stop_summary": stop_summary,
        "designator_check": final_designator_check,
        "planning_correction": correction_record,
        "rounds": rounds,
        "error": error,
    }
    write_json(task_root / "03_model_exchange.json", exchange)

    plan_target = plan.get("target") if isinstance(plan, dict) else None
    append_text = plan_target.get("append_text") if isinstance(plan_target, dict) else None
    summary = {
        "status": status,
        "stop_reason": stop_reason,
        "stop_summary": stop_summary,
        "condition_check": condition_check,
        "designator_check": final_designator_check,
        "recorded_at": _utc_now(),
        "task_dir": str(task_root),
        "project_path": str(project_dir),
        "user_task": user_task,
        "edit_mode": edit_mode,
        "append_text": append_text,
        "provider": exchange["provider"],
        "endpoint": exchange["endpoint"],
        "request_model": exchange["request_model"],
        "response_models": response_models,
        "credential_source": exchange["credential_source"],
        "timeout_seconds": exchange["timeout_seconds"],
        "requested_timeout_seconds": exchange["requested_timeout_seconds"],
        "passed_timeout_seconds": exchange["passed_timeout_seconds"],
        "timeout_audit": exchange["timeout_audit"],
        "round_count": len(rounds),
        "original_hashes_before": original_hashes_before,
        "original_hashes_after": original_hashes_after,
        "original_preserved": original_preserved,
        "plan": plan,
        "clarification": clarification,
        "planning_correction": correction_record,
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
    edit_mode=EDIT_MODE_APPEND,
    model_config=None,
    api_key=None,
    saved_api_key=None,
    env=None,
    model_client=None,
    cli=None,
    task_dir=None,
    use_eda_probe=True,
    max_rounds=MAX_MODEL_ROUNDS,
    max_corrections=MAX_PLANNING_CORRECTIONS,
    timeout=None,
    on_progress=None,
):
    """运行桌面端 B 第一步编排：本地初始化任务 + 模型多轮工具查询 + 本地生成待确认计划。

    默认处于追加模式（`edit_mode="append"`），模型仅可提交追加后缀，由本地保留原文拼接；
    仅在用户明确选择替换模式（`edit_mode="replace"`）时开放整段提议工具。
    支持默认 DeepSeek 预设与自定义 OpenAI Chat Completions 兼容服务。
    完成两步只读查询后，提前确认提醒和精确追加前导空格纠偏共用一次预算，均计入总轮次。
    本轮只开放查询和提议计划，绝不执行确认、冻结契约或写入工程。
    """
    mode = normalize_edit_mode(edit_mode)
    if not isinstance(user_task, str) or not user_task.strip():
        raise BoardGuardError("INVALID_USER_TASK", "请输入要执行的改版要求")
    task_text = user_task.strip()
    if type(max_rounds) is not int or not 1 <= max_rounds <= MAX_MODEL_ROUNDS:
        raise BoardGuardError("INVALID_MAX_ROUNDS", f"最大模型请求轮次必须为 1~{MAX_MODEL_ROUNDS} 的整数", exit_code=2)
    if not isinstance(max_corrections, int) or max_corrections < 0 or max_corrections > MAX_PLANNING_CORRECTIONS:
        raise BoardGuardError(
            "INVALID_MAX_CORRECTIONS",
            f"自动规划纠正次数上限必须在 0~{MAX_PLANNING_CORRECTIONS} 之间",
            exit_code=2,
        )

    cfg = model_config if isinstance(model_config, dict) else {}
    explicit_timeout = None
    if timeout is not None:
        explicit_timeout = validate_timeout_seconds(
            timeout,
            min_seconds=MIN_RUNTIME_TIMEOUT_SECONDS,
            max_seconds=MAX_TIMEOUT_SECONDS,
            field_label="模型规划请求超时",
        )
    elif "planning_timeout_seconds" in cfg and cfg["planning_timeout_seconds"] is not None:
        explicit_timeout = validate_timeout_seconds(
            cfg["planning_timeout_seconds"],
            min_seconds=MIN_RUNTIME_TIMEOUT_SECONDS,
            max_seconds=MAX_TIMEOUT_SECONDS,
            field_label="模型规划请求超时",
        )
    elif "timeout" in cfg and cfg["timeout"] is not None:
        explicit_timeout = validate_timeout_seconds(
            cfg["timeout"],
            min_seconds=MIN_RUNTIME_TIMEOUT_SECONDS,
            max_seconds=MAX_TIMEOUT_SECONDS,
            field_label="模型规划请求超时",
        )

    project_dir = resolve_project_directory(project_input)

    client_constructed_by_planner = model_client is None
    if client_constructed_by_planner:
        planning_timeout = (
            explicit_timeout if explicit_timeout is not None else DEFAULT_PLANNING_TIMEOUT_SECONDS
        )
        provider = normalize_model_provider(cfg.get("provider", MODEL_PROVIDER_DEEPSEEK))
        if provider == MODEL_PROVIDER_CUSTOM:
            endpoint = normalize_openai_endpoint(cfg.get("endpoint", ""))
            model_name = cfg.get("model", "")
            if not isinstance(model_name, str) or not model_name.strip():
                raise BoardGuardError("INVALID_MODEL_NAME", "请输入自定义模型名称", exit_code=2)
            resolved_key, cred_source = resolve_custom_api_key(ui_key=api_key, saved_key=saved_api_key)
            client = OpenAICompatibleClient(
                resolved_key,
                model=model_name.strip(),
                endpoint=endpoint,
                timeout=planning_timeout,
                credential_source=cred_source,
            )
        else:
            resolved_key, cred_source = resolve_deepseek_api_key(ui_key=api_key, env=env, saved_key=saved_api_key)
            client = DeepSeekClient(
                resolved_key,
                model=DEEPSEEK_MODEL,
                endpoint=DEEPSEEK_API_URL,
                timeout=planning_timeout,
                credential_source=cred_source,
            )
    else:
        client = model_client

    client_accepts_timeout_kwarg = _accepts_kwarg(client.chat_completions, "timeout")
    timeout_audit = _build_timeout_audit(
        client=client,
        client_constructed_by_planner=client_constructed_by_planner,
        explicit_timeout=explicit_timeout,
        client_accepts_timeout_kwarg=client_accepts_timeout_kwarg,
    )
    planning_timeout = timeout_audit["effective_timeout_seconds"]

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
    # 仅留在本地用于校验模型未偏离用户明确指定的工程器件位号，绝不发送给模型。
    project_designator_counts = list_component_designator_counts(project_dir)
    project_designators = sorted(project_designator_counts.keys())
    # 第一层需求结构化提取：全流程（查询对象、文本澄清、自动纠正判定、直提与纠偏后提议校验）共用同一解析结果。
    user_requirement = parse_user_requirement(task_text, project_designators=project_designators)

    active_tools = get_planner_tools(mode)
    allowed_tool_names = ALLOWED_APPEND_TOOL_NAMES if mode == EDIT_MODE_APPEND else ALLOWED_REPLACE_TOOL_NAMES
    system_prompt = get_planner_system_prompt(mode)

    # 仅向模型发送系统提示与用户需求；工程路径、整份网表和工程文件留在本地。
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": task_text},
    ]
    rounds = []
    stage = "NEED_FIND"
    last_found = None
    last_attr = None
    queried_designator = None
    last_designator_check = None

    def _compute_identity_mismatch():
        if not (isinstance(last_found, dict) and isinstance(last_attr, dict)):
            return None
        found_cid = last_found.get("component_id")
        attr_cid = last_attr.get("component_id")
        found_des = str(last_found.get("designator") or "").strip()
        attr_des = str(last_attr.get("designator") or "").strip()
        found_sheet = last_found.get("sheet_uuid")
        attr_sheet = last_attr.get("sheet_uuid")
        if not found_cid or found_cid != attr_cid:
            return f"component_id_mismatch:{found_cid}!={attr_cid}"
        if found_des and attr_des and found_des != attr_des:
            return f"designator_mismatch:{found_des}!={attr_des}"
        if found_sheet and attr_sheet and found_sheet != attr_sheet:
            return f"sheet_uuid_mismatch:{found_sheet}!={attr_sheet}"
        if last_attr.get("field") != "Description":
            return f"field_mismatch:{last_attr.get('field')}"
        if last_attr.get("writable_by_whitelist") is not True:
            return "field_not_writable_by_whitelist"
        return None
    correction_state = {
        "triggered": False,
        "count": 0,
        "max_corrections": max_corrections,
        "origin": "planner_auto_correction",
        "is_real_user_input": False,
        "is_model_tool_call": False,
        "stage": None,
        "trigger_reason": None,
        "skipped_reason": None,
        "correction_round": None,
        "followup_round": None,
        "original_assistant_content": None,
        "correction_prompt": None,
        "followup_outcome": None,
        "final_status": None,
        "reached_max_rounds": False,
        "plan_generated": False,
    }

    def _check_append_evidence():
        # 重新提交必须绑定首次查询的任务、对象和原值，不能切换到另一套有效的查询记录。
        records = (("00_task.json", task_meta), ("01_find_component.json", last_found), ("02_get_attribute.json", last_attr))
        try:
            unchanged = all(read_json(task_root / name) == value for name, value in records)
        except (OSError, ValueError):
            unchanged = False
        if not unchanged or any((task_root / name).exists() for name in (
            "03_plan.json", "04_confirmation.json", "04_contract.json", "05_execution.json"
        )):
            raise BoardGuardError("INVALID_QUERY_EVIDENCE", "追加纠偏所需的任务或查询证据缺失、变化或已过期，已停止规划")

    def _start_correction(reason, feedback, *, tool_call=None):
        if compute_manifest(project_dir) != original_hashes_before:
            raise BoardGuardError(
                "BASELINE_CHANGED",
                "原工程文件内容在规划纠正前已发生变化，已停止规划纠正并拒绝生成计划，请检查原工程后重新开始任务",
                details={"stage": stage, "round": round_index},
            )
        assistant = {"role": "assistant", "content": assistant_content}
        if tool_call is not None:
            _check_append_evidence()
            _verify_task_attribute_evidence(
                task_root, task_meta, original_hashes_before, stage="plan", q1=last_found, q2=last_attr,
            )
            assistant["tool_calls"] = [tool_call]
            reply = {
                "role": "tool",
                "tool_call_id": tool_call["id"],
                "content": json.dumps(feedback, ensure_ascii=False),
            }
            round_record["executed_tool"]["result_sent_to_model"] = feedback
        else:
            assistant["content"] = assistant_content or ""
            reply = {"role": "user", "content": feedback}
        correction_state.update(
            triggered=True, count=correction_state["count"] + 1, stage=stage,
            trigger_reason=reason, skipped_reason=None, correction_round=round_index,
            original_assistant_content=assistant_content, correction_prompt=reply["content"],
        )
        action = {
            "triggered": True,
            "correction_index": correction_state["count"],
            "origin": "planner_auto_correction",
            "is_real_user_input": False,
            "is_model_tool_call": False,
            "wire_role": reply["role"],
            "stage": stage,
            "trigger_reason": reason,
            "correction_prompt": reply["content"],
        }
        if tool_call is not None:
            action["tool_call_id"] = reply["tool_call_id"]
        round_record["planning_correction_action"] = action
        messages.extend((assistant, reply))

    try:
        client_secret = getattr(client, "_api_key", None)
        pass_explicit_timeout = (
            not client_constructed_by_planner
            and explicit_timeout is not None
            and client_accepts_timeout_kwarg
        )
        for round_index in range(1, max_rounds + 1):
            _notify(on_progress, "connecting_model", f"连接模型（第 {round_index}/{max_rounds} 轮）...")
            if correction_state["triggered"]:
                # 记录发出的轮次，即使请求超时、没有可归档的模型回复。
                correction_state["followup_round"] = round_index
            if pass_explicit_timeout:
                response = client.chat_completions(
                    messages=messages,
                    tools=active_tools,
                    timeout=explicit_timeout,
                )
            else:
                response = client.chat_completions(messages=messages, tools=active_tools)
            if client_secret:
                _raise_if_credential_echoed(
                    client_secret,
                    parsed_data=response,
                    tool_calls=(response.get("message") or {}).get("tool_calls"),
                )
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

            # 若在纠正往返期间原工程发生改动，立即以 BASELINE_CHANGED 拦截，绝不继续处理。
            if correction_state["triggered"] and compute_manifest(project_dir) != original_hashes_before:
                raise BoardGuardError(
                    "BASELINE_CHANGED",
                    "原工程文件内容在规划纠正过程中已发生变化，已停止生成计划，请检查原工程后重新开始任务",
                    details={"stage": stage, "round": round_index},
                )

            # 模型只回文字、未发起工具调用：先拦截虚假完成宣称，再决定受控 1 次纠正或按准确状态安全停止。
            if not tool_calls:
                is_false_claim, claim_reason = detect_false_completion_claim(assistant_content)
                if is_false_claim:
                    if not correction_state["triggered"]:
                        correction_state["skipped_reason"] = f"false_completion_claim:{claim_reason}"
                    else:
                        correction_state["followup_outcome"] = "ERROR:MODEL_FALSE_COMPLETION_CLAIM"
                    raise BoardGuardError(
                        "MODEL_FALSE_COMPLETION_CLAIM",
                        "模型在未获得用户确认且未执行本地写入的情况下，通过自然语言宣称工程已修改或验收通过；"
                        "已拦截该异常回复。当前原工程未被修改，未生成可交付候选。",
                        details={"claim_reason": claim_reason, "stage": stage, "round": round_index},
                    )

                queries_verified = bool(
                    stage == "NEED_PROPOSE"
                    and isinstance(last_found, dict)
                    and isinstance(last_attr, dict)
                    and last_found.get("component_id")
                    and last_found.get("component_id") == last_attr.get("component_id")
                    and last_attr.get("field") == "Description"
                    and last_attr.get("writable_by_whitelist") is True
                    and (task_root / "01_find_component.json").is_file()
                    and (task_root / "02_get_attribute.json").is_file()
                    and not (task_root / "04_confirmation.json").exists()
                    and not (task_root / "04_contract.json").exists()
                    and not (task_root / "05_execution.json").exists()
                )
                decision = evaluate_text_only_reply(
                    stage=stage,
                    user_task=task_text,
                    assistant_content=assistant_content,
                    edit_mode=mode,
                    current_value=last_attr["current_value"] if queries_verified else None,
                    designator=(
                        last_attr.get("designator")
                        if isinstance(last_attr, dict)
                        else (last_found.get("designator") if isinstance(last_found, dict) else None)
                    ),
                    project_designators=project_designators,
                    project_designator_counts=project_designator_counts,
                    queried_designator=queried_designator,
                    identity_mismatch_detail=_compute_identity_mismatch(),
                    requirement=user_requirement,
                    correction_count=correction_state["count"],
                    max_corrections=max_corrections,
                    has_budget_for_followup=(round_index < max_rounds),
                    queries_verified=queries_verified,
                )

                if decision["action"] == "correct":
                    _start_correction(decision["trigger_reason"], build_planning_correction_prompt(mode))
                    _notify(on_progress, "correcting_plan", "检测到模型提前确认，正在发送 1 次只读规划提醒...")
                    continue

                if decision["action"] == "budget_exhausted":
                    if decision.get("designator_check") is not None:
                        last_designator_check = decision.get("designator_check")
                    correction_state["skipped_reason"] = decision["skipped_reason"]
                    correction_state["reached_max_rounds"] = True
                    raise BoardGuardError(
                        "MAX_ROUNDS_EXCEEDED",
                        f"模型在 {max_rounds} 轮请求内未提交正式修改计划，已达到最大请求轮次限制，任务已停止",
                        details={"max_rounds": max_rounds, "stage": stage, "trigger_reason": decision["trigger_reason"]},
                    )

                stop_status = decision["status"]
                stop_reason = decision["stop_reason"]
                stop_summary = decision["stop_summary"]
                if correction_state["triggered"]:
                    correction_state["followup_outcome"] = stop_reason
                else:
                    correction_state["skipped_reason"] = decision["skipped_reason"]
                correction_state["final_status"] = stop_status
                correction_state["reached_max_rounds"] = round_index >= max_rounds
                correction_state["plan_generated"] = False

                clarification = (assistant_content or "").strip() or stop_summary
                prog_stage, prog_label = _STATUS_TO_PROGRESS_STAGE.get(stop_status, ("needs_clarification", "需要澄清"))
                _notify(on_progress, prog_stage, prog_label)
                return _persist_exchange_and_summary(
                    task_root=task_root,
                    project_dir=project_dir,
                    user_task=task_text,
                    edit_mode=mode,
                    original_hashes_before=original_hashes_before,
                    client=client,
                    rounds=rounds,
                    status=stop_status,
                    stop_reason=stop_reason,
                    stop_summary=stop_summary,
                    condition_check=decision.get("condition_check"),
                    designator_check=decision.get("designator_check"),
                    clarification=clarification,
                    planning_correction=correction_state,
                    max_rounds=max_rounds,
                    timeout_seconds=planning_timeout,
                    timeout_audit=timeout_audit,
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

            if tool_name not in allowed_tool_names:
                if mode == EDIT_MODE_APPEND and tool_name == "propose_description":
                    raise BoardGuardError(
                        "UNEXPECTED_TOOL_NAME",
                        "当前为「追加说明」模式，禁止调用整段替换工具 propose_description；请仅调用 propose_description_append(suffix)",
                        details={"tool_name": tool_name, "edit_mode": mode, "allowed_tools": sorted(allowed_tool_names)},
                    )
                if mode == EDIT_MODE_REPLACE and tool_name == "propose_description_append":
                    raise BoardGuardError(
                        "UNEXPECTED_TOOL_NAME",
                        "当前为「替换整条说明」模式，请调用 propose_description(new_value) 而非 propose_description_append",
                        details={"tool_name": tool_name, "edit_mode": mode, "allowed_tools": sorted(allowed_tool_names)},
                    )
                raise BoardGuardError(
                    "UNEXPECTED_TOOL_NAME",
                    f"模型请求了未开放的工具：{tool_name}",
                    details={"tool_name": tool_name, "edit_mode": mode, "allowed_tools": sorted(allowed_tool_names)},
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
                requested_ref = designator.strip()
                queried_designator = requested_ref
                access = evaluate_designator_access(
                    user_requirement,
                    requested_ref,
                    project_designators,
                    project_designator_counts=project_designator_counts,
                    queried_designator=requested_ref,
                )
                if not access["allowed_for_query"]:
                    last_designator_check = access.get("audit_record")
                    expected_refs = access["editable_designators"] or list(access["scope"].all_instruction_designators)
                    raise BoardGuardError(
                        "TARGET_DESIGNATOR_MISMATCH",
                        access["message"]
                        or f"用户任务明确指向器件 {', '.join(expected_refs)}，但模型请求查找了未指定的器件 {requested_ref}，已阻止错误目标规划。",
                        details={
                            "auth_status": access.get("auth_status"),
                            "authorized": False,
                            "expected_designators": expected_refs,
                            "missing_target_designators": access["missing_target_designators"],
                            "protected_designators": access["protected_designators"],
                            "quoted_only_designators": access["quoted_only_designators"],
                            "suggested_project_designators": access["suggested_project_designators"],
                            "requested_designator": requested_ref,
                            "reason": access["query_reason"],
                        },
                    )
                if not access["authorized"]:
                    # 明确未授权但允许只读查询（如诚实查询缺失目标、重复位号或未指定目标）时，记录真实未授权状态。
                    last_designator_check = access.get("audit_record")
                _notify(on_progress, "finding_component", f"查找器件 {requested_ref}...")
                step_out = find_component_step(task_root, requested_ref)
                res = step_out["result"]
                last_found = res
                # 仅在 find_component_step 实际成功查找到唯一工程器件后，才记录 AUTHORIZED 身份核验结果。
                if access["authorized"]:
                    last_designator_check = access.get("audit_record")
                # 只回传模型完成下一步所需的最小字段，工程路径留在本地。
                tool_payload = {
                    "ok": True,
                    "designator": res["designator"],
                    "component_id": res["component_id"],
                    "available_fields": res["available_fields"],
                }
                round_record["executed_tool"] = {
                    "name": tool_name,
                    "arguments": {"designator": requested_ref},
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
                last_attr = res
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

            if tool_name in ("propose_description_append", "propose_description"):
                is_append_tool = tool_name == "propose_description_append"
                retrying_append = correction_state["trigger_reason"] == STOP_REASON_TARGET_TEXT_MISMATCH
                single_proposal = (
                    is_append_tool and mode == EDIT_MODE_APPEND
                    and assistant_content in (None, "")
                    and call.get("type") == "function"
                    and isinstance(call_id, str) and call_id and not call_id.isspace()
                    and response.get("finish_reason") == "tool_calls"
                )
                if retrying_append and not single_proposal:
                    raise BoardGuardError("MODEL_RESPONSE_INVALID", "追加纠偏只接受单独的追加工具提议，已停止规划")
                if is_append_tool:
                    extra_keys = sorted(set(parsed_args) - {"suffix"})
                    suffix = parsed_args.get("suffix")
                    if extra_keys:
                        raise BoardGuardError(
                            "INVALID_TOOL_ARGUMENTS",
                            f"propose_description_append 仅允许传入 suffix 参数，禁止夹带其他参数：{', '.join(extra_keys)}",
                            details={"arguments": parsed_args, "extra_keys": extra_keys, "edit_mode": mode},
                        )
                    if not isinstance(suffix, str) or not suffix.strip():
                        raise BoardGuardError(
                            "INVALID_TOOL_ARGUMENTS",
                            "propose_description_append 必须传入包含有效字符的非空白字符串参数 suffix",
                            details={"arguments": parsed_args, "edit_mode": mode},
                        )
                    new_value = None
                    logged_args = {"suffix": suffix}
                else:
                    extra_keys = sorted(set(parsed_args) - {"new_value"})
                    new_value = parsed_args.get("new_value")
                    if extra_keys or not isinstance(new_value, str) or not new_value.strip():
                        raise BoardGuardError(
                            "INVALID_TOOL_ARGUMENTS",
                            "propose_description 必须且仅需传入非空字符串参数 new_value",
                            details={"arguments": parsed_args, "edit_mode": mode},
                        )
                    suffix = None
                    logged_args = {"new_value": new_value}

                # 第一层统一校验（直接提议与纠正后提议共用同一入口）：
                # 若尚未完成前两步查询，跳过此处交由 create_plan_step 以 MISSING_PREREQUISITE 拒绝并记入调用日志。
                proposal_designator_check = last_designator_check
                if stage == "NEED_PROPOSE":
                    proposal_check = validate_proposal_against_requirement(
                        requirement=user_requirement,
                        edit_mode=mode,
                        current_value=last_attr["current_value"] if isinstance(last_attr, dict) else None,
                        designator=last_attr.get("designator") if isinstance(last_attr, dict) else None,
                        project_designators=project_designators,
                        project_designator_counts=project_designator_counts,
                        queried_designator=queried_designator,
                        identity_mismatch_detail=_compute_identity_mismatch(),
                        proposed_suffix=suffix,
                        proposed_new_value=new_value,
                    )
                    proposal_designator_check = proposal_check.get("designator_check")
                    last_designator_check = proposal_designator_check
                    if not proposal_check["ok"]:
                        stop_status = proposal_check["status"]
                        stop_reason = proposal_check["stop_reason"]
                        stop_summary = proposal_check["message"] or default_stop_summary(stop_reason)
                        final_proposal_dcheck = _finalize_designator_check(
                            proposal_designator_check,
                            status=stop_status,
                            stop_reason=stop_reason,
                            plan_generated=False,
                        )
                        round_record["executed_tool"] = {
                            "name": tool_name,
                            "arguments": logged_args,
                            "ok": False,
                            "blocked_by_guard": stop_reason,
                            "detail": proposal_check["detail"],
                            "expected_text": proposal_check.get("expected_text"),
                            "actual_text": proposal_check.get("actual_text"),
                            "condition_check": proposal_check.get("condition_check"),
                            "designator_check": final_proposal_dcheck,
                        }
                        if correction_state["triggered"]:
                            correction_state["followup_outcome"] = f"BLOCKED:{stop_reason}"
                        else:
                            correction_state["skipped_reason"] = f"proposal_blocked_by_guard:{proposal_check['detail']}"
                            difference = _append_space_difference(user_requirement, proposal_check) if single_proposal else None
                            if difference and correction_state["count"] < max_corrections:
                                if round_index >= max_rounds:
                                    correction_state["skipped_reason"] = "max_rounds_budget_exhausted"
                                    raise BoardGuardError("MAX_ROUNDS_EXCEEDED", "已达到最大请求轮次，无法重新提交追加提议")
                                feedback = {
                                    "ok": False,
                                    "reason": stop_reason,
                                    "message": (
                                        f"suffix 相比用户引号内的正文开头{difference}了一个半角空格。"
                                        "请核对用户原文，仅对同一器件重新调用 propose_description_append 一次。"
                                    ),
                                }
                                _start_correction(stop_reason, feedback, tool_call=call)
                                _notify(on_progress, "correcting_plan", "追加正文的前导空格不一致，正在请求模型重新提交一次...")
                                continue
                            if difference:
                                correction_state["skipped_reason"] = "correction_disabled"
                        correction_state["final_status"] = stop_status
                        correction_state["plan_generated"] = False
                        prog_stage, prog_label = _STATUS_TO_PROGRESS_STAGE.get(stop_status, ("needs_clarification", "需要澄清"))
                        _notify(on_progress, prog_stage, prog_label)
                        return _persist_exchange_and_summary(
                            task_root=task_root,
                            project_dir=project_dir,
                            user_task=task_text,
                            edit_mode=mode,
                            original_hashes_before=original_hashes_before,
                            client=client,
                            rounds=rounds,
                            status=stop_status,
                            stop_reason=stop_reason,
                            stop_summary=stop_summary,
                            condition_check=proposal_check.get("condition_check"),
                            designator_check=final_proposal_dcheck,
                            clarification=stop_summary,
                            planning_correction=correction_state,
                            max_rounds=max_rounds,
                            timeout_seconds=planning_timeout,
                            timeout_audit=timeout_audit,
                        )

                if is_append_tool:
                    _notify(on_progress, "creating_plan", "正在按追加模式生成待确认计划...")
                    if retrying_append:
                        _check_append_evidence()
                    plan_out = create_plan_step(
                        task_root,
                        operation="update_schematic_description",
                        append_text=suffix,
                    )
                    plan = plan_out["plan"]
                    local_result = {
                        "ok": True,
                        "status": "PENDING_CONFIRMATION",
                        "plan_sha256": plan["plan_sha256"],
                        "designator": plan["target"]["designator"],
                        "field": plan["target"]["field"],
                        "edit_mode": EDIT_MODE_APPEND,
                        "append_text": suffix,
                    }
                else:
                    _notify(on_progress, "creating_plan", "正在生成待确认计划...")
                    plan_out = create_plan_step(
                        task_root,
                        new_value=new_value,
                        operation="update_schematic_description",
                    )
                    plan = plan_out["plan"]
                    local_result = {
                        "ok": True,
                        "status": "PENDING_CONFIRMATION",
                        "plan_sha256": plan["plan_sha256"],
                        "designator": plan["target"]["designator"],
                        "field": plan["target"]["field"],
                    }
                round_record["executed_tool"] = {
                    "name": tool_name,
                    "arguments": logged_args,
                    "ok": True,
                    "local_result": local_result,
                }
                if correction_state["triggered"]:
                    correction_state["followup_outcome"] = STOP_REASON_PLAN_GENERATED
                correction_state["final_status"] = STATUS_AWAITING_CONFIRMATION
                correction_state["reached_max_rounds"] = False
                correction_state["plan_generated"] = True
                _notify(on_progress, "awaiting_confirmation", "等待确认")
                return _persist_exchange_and_summary(
                    task_root=task_root,
                    project_dir=project_dir,
                    user_task=task_text,
                    edit_mode=mode,
                    original_hashes_before=original_hashes_before,
                    client=client,
                    rounds=rounds,
                    status=STATUS_AWAITING_CONFIRMATION,
                    stop_reason=STOP_REASON_PLAN_GENERATED,
                    stop_summary=default_stop_summary(STOP_REASON_PLAN_GENERATED),
                    designator_check=proposal_designator_check,
                    plan=plan,
                    planning_correction=correction_state,
                    max_rounds=max_rounds,
                    timeout_seconds=planning_timeout,
                    timeout_audit=timeout_audit,
                )

        correction_state["reached_max_rounds"] = True
        raise BoardGuardError(
            "MAX_ROUNDS_EXCEEDED",
            f"模型在 {max_rounds} 轮请求内未完成查询与计划提议，任务已停止",
            details={"max_rounds": max_rounds},
        )
    except BoardGuardError as exc:
        client_secret = getattr(client, "_api_key", None)
        safe_message = sanitize_secret(exc.message, client_secret) if client_secret else exc.message
        safe_details = {}
        for k, v in (exc.details or {}).items():
            safe_details[k] = sanitize_secret(v, client_secret) if (client_secret and isinstance(v, str)) else v
        safe_exc = BoardGuardError(exc.code, safe_message, details=safe_details, exit_code=exc.exit_code)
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
                "error": safe_exc.to_dict(),
            }
        correction_state["final_status"] = STATUS_FAILED
        correction_state["plan_generated"] = False
        if correction_state["triggered"] and not correction_state["followup_outcome"]:
            correction_state["followup_outcome"] = f"ERROR:{safe_exc.code}"
        if safe_exc.code == "MAX_ROUNDS_EXCEEDED":
            correction_state["reached_max_rounds"] = True
        if safe_exc.code in ("COMPONENT_ID_MISMATCH", "QUERY_CHAIN_MISMATCH"):
            mismatch_access = evaluate_designator_access(
                user_requirement,
                queried_designator,
                project_designators,
                project_designator_counts=project_designator_counts,
                queried_designator=queried_designator,
                identity_mismatch_detail=safe_exc.code.lower(),
            )
            last_designator_check = mismatch_access.get("audit_record")
        _persist_exchange_and_summary(
            task_root=task_root,
            project_dir=project_dir,
            user_task=task_text,
            edit_mode=mode,
            original_hashes_before=original_hashes_before,
            client=client,
            rounds=rounds,
            status=STATUS_FAILED,
            stop_reason=safe_exc.code,
            stop_summary=safe_exc.message,
            designator_check=last_designator_check,
            planning_correction=correction_state,
            error=safe_exc.to_dict(),
            max_rounds=max_rounds,
            timeout_seconds=planning_timeout,
            timeout_audit=timeout_audit,
        )
        raise BoardGuardError(
            safe_exc.code,
            safe_exc.message,
            details={**safe_exc.details, "task_dir": str(task_root)},
            exit_code=safe_exc.exit_code,
        ) from exc
