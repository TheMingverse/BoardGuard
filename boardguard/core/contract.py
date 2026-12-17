"""白名单操作定义、结构化修改计划与冻结验收契约。"""

from datetime import datetime, timezone
from hashlib import sha256
import json

from boardguard.core.errors import BoardGuardError
from boardguard.core.project import FIELD_TO_OPERATION, WHITELIST_FIELDS

OPERATION_WHITELIST = {
    "update_schematic_description": {
        "field": "Description",
        "scope": "schematic_instance_attribute",
        "description": "仅修改单个原理图器件实例的 Description 说明字段",
    }
}

EDIT_MODE_APPEND = "append"
EDIT_MODE_REPLACE = "replace"
VALID_EDIT_MODES = frozenset({EDIT_MODE_APPEND, EDIT_MODE_REPLACE})
EDIT_MODE_LABELS = {
    EDIT_MODE_APPEND: "追加说明",
    EDIT_MODE_REPLACE: "替换整条说明",
}


def normalize_edit_mode(edit_mode):
    """校验并规范化说明修改模式（append / replace）。"""
    if not isinstance(edit_mode, str) or edit_mode.strip() not in VALID_EDIT_MODES:
        raise BoardGuardError(
            "INVALID_EDIT_MODE",
            f"不支持的修改模式 {edit_mode!r}；仅允许 append（追加说明）或 replace（替换整条说明）",
            details={"edit_mode": edit_mode, "allowed_edit_modes": sorted(VALID_EDIT_MODES)},
        )
    return edit_mode.strip()


def canonical_json_bytes(data):
    return (json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def canonical_sha256(data):
    return sha256(canonical_json_bytes(data)).hexdigest()


def _require_nonempty_str_field(mapping, key, *, role_label, error_code="INVALID_QUERY_EVIDENCE", designator=None):
    """校验字典中的必要标识字段存在且为非空白字符串，防止后续下标访问触发裸 KeyError。"""
    target_hint = f"器件 {designator} 的" if isinstance(designator, str) and designator.strip() else ""
    if key not in mapping:
        raise BoardGuardError(
            error_code,
            f"{role_label}缺少必要字段（{key}），当前无法确认{target_hint}修改对象，本次尚未写入，请重新读取工程。",
            details={"missing_field": key, "role": role_label, "designator": designator},
            exit_code=2,
        )
    value = mapping[key]
    if not isinstance(value, str) or not value.strip():
        raise BoardGuardError(
            error_code,
            f"{role_label}中的字段 {key} 无效，当前无法确认{target_hint}修改对象，本次尚未写入，请重新读取工程。",
            details={"invalid_field": key, "value": value, "role": role_label, "designator": designator},
            exit_code=2,
        )
    return value


def _validate_attribute_key_and_id(mapping, *, role_label, designator=None, error_code="INVALID_QUERY_EVIDENCE"):
    """校验 attribute_key（['ATTR', id]）与 attribute_id 均合法且指向同一属性编号。"""
    attr_id = _require_nonempty_str_field(
        mapping, "attribute_id", role_label=role_label, error_code=error_code, designator=designator
    )
    target_hint = f"器件 {designator} 的" if isinstance(designator, str) and designator.strip() else ""
    if "attribute_key" not in mapping:
        raise BoardGuardError(
            error_code,
            f"{role_label}缺少必要的目标编号（attribute_key），当前无法确认{target_hint}修改对象，本次尚未写入，请重新读取工程。",
            details={"missing_field": "attribute_key", "role": role_label, "designator": designator},
            exit_code=2,
        )
    attr_key = mapping["attribute_key"]
    if (
        not isinstance(attr_key, (list, tuple))
        or len(attr_key) != 2
        or attr_key[0] != "ATTR"
        or not isinstance(attr_key[1], str)
        or not attr_key[1].strip()
    ):
        raise BoardGuardError(
            error_code,
            f"{role_label}中的属性记录编号（attribute_key）格式无效，当前无法确认{target_hint}修改对象，本次尚未写入，请重新读取工程。",
            details={"attribute_key": attr_key, "role": role_label, "designator": designator},
            exit_code=2,
        )
    if attr_key[1] != attr_id:
        raise BoardGuardError(
            "QUERY_IDENTITY_MISMATCH",
            f"{target_hint}属性编号（attribute_id={attr_id}）与属性记录编号（attribute_key={list(attr_key)}）不一致，"
            "本次尚未写入，请重新读取工程并生成修改计划。",
            details={"designator": designator, "attribute_id": attr_id, "attribute_key": list(attr_key)},
            exit_code=2,
        )
    return attr_id, [attr_key[0], attr_key[1]]


def _validate_confirmed_empty_description(query2_result, actual_field):
    """核验已有空白 Description 首次填写的全部前置证据：源文件与嘉立创原生读回均严格为 ""。"""
    designator = query2_result.get("designator")
    if actual_field != "Description":
        raise BoardGuardError(
            "EMPTY_CURRENT_VALUE",
            f"器件 {designator} 的 {actual_field} 当前值为空，仅 Description 允许经双源证实后首次填写",
            details={"field": actual_field, "current_value": query2_result.get("current_value")},
        )
    if query2_result.get("source_has_value_key") is not True:
        raise BoardGuardError(
            "MISSING_ATTRIBUTE_VALUE_KEY",
            f"器件 {designator} 的 {actual_field} 源记录缺少 value 键，不能当作已证实的空字符串执行首次填写",
            details={
                "source_has_value_key": query2_result.get("source_has_value_key"),
                "source_value": query2_result.get("source_value"),
            },
        )
    source_value = query2_result.get("source_value")
    if not isinstance(source_value, str) or source_value != "":
        raise BoardGuardError(
            "EMPTY_CURRENT_VALUE",
            f"器件 {designator} 的 {actual_field} 工程源文件原值不是明确空字符串，无法执行首次填写",
            details={"source_value": source_value, "native_value": query2_result.get("native_value")},
        )
    if query2_result.get("value_source") != "easyeda_native_and_source":
        raise BoardGuardError(
            "MISSING_NATIVE_EMPTY_EVIDENCE",
            f"器件 {designator} 的 {actual_field} 缺少嘉立创原生读回核对证据，禁止仅凭源文件执行首次填写",
            details={"value_source": query2_result.get("value_source"), "current_value": ""},
            exit_code=2,
        )
    if query2_result.get("native_field_present") is not True:
        raise BoardGuardError(
            "NATIVE_FIELD_MISSING",
            f"嘉立创原生网表中未确认器件 {designator} 存在 {actual_field} 字段，无法执行首次填写",
            details={"native_field_present": query2_result.get("native_field_present")},
            exit_code=2,
        )
    native_value = query2_result.get("native_value")
    if not isinstance(native_value, str) or native_value != "":
        raise BoardGuardError(
            "EMPTY_CURRENT_VALUE",
            f"器件 {designator} 的 {actual_field} 嘉立创原生读回值不是明确空字符串，无法执行首次填写",
            details={"source_value": source_value, "native_value": native_value},
            exit_code=2,
        )


def build_plan(
    user_task,
    baseline_manifest,
    query1_result,
    query2_result,
    new_value=None,
    operation="update_schematic_description",
    *,
    append_text=None,
):
    """根据两次只读查询结果生成待用户确认的结构化修改计划。

    支持两种方式二选一：
    - 替换模式：传入 `new_value`（完整新值）；
    - 追加模式：仅限关键字传入 `append_text`，本地按 `current_value + append_text` 拼接并原样保留空格与换行。
    """
    if not isinstance(query1_result, dict) or not isinstance(query2_result, dict):
        raise BoardGuardError(
            "INVALID_QUERY_EVIDENCE",
            "前置查询记录格式异常（应为 JSON 对象），请重新执行器件查找与属性查询。",
            details={
                "query1_type": type(query1_result).__name__,
                "query2_type": type(query2_result).__name__,
            },
            exit_code=2,
        )
    if not isinstance(operation, str) or operation not in OPERATION_WHITELIST:
        raise BoardGuardError(
            "UNSUPPORTED_OPERATION",
            f"不支持的写入操作 {operation}；当前白名单仅允许: {sorted(OPERATION_WHITELIST)}",
            details={"operation": operation, "allowed_operations": sorted(OPERATION_WHITELIST)},
        )

    expected_field = OPERATION_WHITELIST[operation]["field"]
    if "field" not in query2_result:
        raise BoardGuardError(
            "INVALID_QUERY_EVIDENCE",
            "属性查询记录缺少必要字段（field），当前无法确认修改对象，本次尚未写入，请重新读取工程。",
            details={"missing_field": "field"},
            exit_code=2,
        )
    actual_field = query2_result.get("field")
    if not isinstance(actual_field, str) or actual_field != expected_field or actual_field not in WHITELIST_FIELDS:
        raise BoardGuardError(
            "UNSUPPORTED_WRITE_FIELD",
            f"操作 {operation} 仅允许修改 {expected_field} 字段，当前查询字段为 {actual_field}",
            details={"operation": operation, "expected_field": expected_field, "actual_field": actual_field},
        )

    q1_comp_id = query1_result.get("component_id")
    q2_comp_id = query2_result.get("component_id")
    if (
        isinstance(q1_comp_id, str)
        and q1_comp_id.strip()
        and isinstance(q2_comp_id, str)
        and q2_comp_id.strip()
        and q1_comp_id != q2_comp_id
    ):
        raise BoardGuardError(
            "QUERY_CHAIN_MISMATCH",
            "第二次属性查询的 component_id 与第一次器件查找结果不一致",
            details={
                "find_component_id": q1_comp_id,
                "get_attribute_component_id": q2_comp_id,
            },
        )

    designator_hint = query2_result.get("designator") if isinstance(query2_result.get("designator"), str) else None
    component_id = _require_nonempty_str_field(
        query2_result, "component_id", role_label="属性查询记录", designator=designator_hint
    )
    if not isinstance(q1_comp_id, str) or not q1_comp_id.strip():
        raise BoardGuardError(
            "INVALID_QUERY_EVIDENCE",
            "器件查找记录缺少有效的器件编号（component_id），本次尚未写入，请重新读取工程。",
            details={"missing_or_invalid_field": "component_id"},
            exit_code=2,
        )
    if q1_comp_id != component_id:
        raise BoardGuardError(
            "QUERY_CHAIN_MISMATCH",
            "第二次属性查询的 component_id 与第一次器件查找结果不一致",
            details={"find_component_id": q1_comp_id, "get_attribute_component_id": component_id},
        )

    # 先校验全部必要身份字段及 attribute_key / attribute_id 一致性，避免后续访问抛出 KeyError。
    designator = _require_nonempty_str_field(query2_result, "designator", role_label="属性查询记录")
    sheet_uuid = _require_nonempty_str_field(query2_result, "sheet_uuid", role_label="属性查询记录", designator=designator)
    schematic_path = _require_nonempty_str_field(
        query2_result, "schematic_path", role_label="属性查询记录", designator=designator
    )
    index_path = _require_nonempty_str_field(query2_result, "index_path", role_label="属性查询记录", designator=designator)
    project_path = _require_nonempty_str_field(
        query2_result, "project_path", role_label="属性查询记录", designator=designator
    )
    attribute_id, attribute_key = _validate_attribute_key_and_id(
        query2_result, role_label="属性查询记录", designator=designator
    )
    if "designator" in query1_result and query1_result.get("designator") != designator:
        raise BoardGuardError(
            "QUERY_IDENTITY_MISMATCH",
            f"器件查找记录位号（{query1_result.get('designator')}）与属性查询记录位号（{designator}）不一致，"
            "本次尚未写入，请重新读取工程并生成修改计划。",
            details={"find_designator": query1_result.get("designator"), "attr_designator": designator},
            exit_code=2,
        )

    # 源记录完全缺少 value 键或辅助标志存在非法类型/显式冲突时，统一禁止生成可执行计划。
    if "source_has_value_key" in query2_result:
        src_has_key = query2_result["source_has_value_key"]
        if src_has_key is False:
            raise BoardGuardError(
                "MISSING_ATTRIBUTE_VALUE_KEY",
                f"器件 {designator} 的 {actual_field} 源属性记录缺少 value 键，不支持生成可执行修改计划，请先检查工程属性结构。",
                details={
                    "source_has_value_key": False,
                    "source_value": query2_result.get("source_value"),
                    "native_value": query2_result.get("native_value"),
                },
            )
        if type(src_has_key) is not bool:
            raise BoardGuardError(
                "INVALID_QUERY_EVIDENCE",
                f"器件 {designator} 的属性查询记录中 source_has_value_key 类型无效，本次尚未写入，请重新读取工程。",
                details={"designator": designator, "source_has_value_key": src_has_key},
                exit_code=2,
            )
    if "native_field_present" in query2_result:
        nat_present = query2_result["native_field_present"]
        if query2_result.get("value_source") == "easyeda_native_and_source":
            if nat_present is False:
                raise BoardGuardError(
                    "NATIVE_FIELD_MISSING",
                    f"嘉立创原生网表中缺少器件 {designator} 的 {actual_field} 字段",
                    details={"native_field_present": False},
                    exit_code=2,
                )
            if type(nat_present) is not bool:
                raise BoardGuardError(
                    "INVALID_QUERY_EVIDENCE",
                    f"器件 {designator} 的属性查询记录中 native_field_present 类型无效，本次尚未写入，请重新读取工程。",
                    details={"designator": designator, "native_field_present": nat_present},
                    exit_code=2,
                )
        elif nat_present is not None:
            raise BoardGuardError(
                "INVALID_QUERY_EVIDENCE",
                f"器件 {designator} 的仅源码查询记录中 native_field_present 值无效，本次尚未写入，请重新读取工程。",
                details={"designator": designator, "native_field_present": nat_present},
                exit_code=2,
            )

    if "current_value" not in query2_result:
        raise BoardGuardError(
            "INVALID_QUERY_EVIDENCE",
            f"器件 {designator} 的属性查询记录缺少当前说明值（current_value），本次尚未写入，请重新读取工程。",
            details={"missing_field": "current_value", "designator": designator},
            exit_code=2,
        )

    current_value = query2_result["current_value"]
    # 在依赖 current_value 选择分支前，先检查查询记录内部 source_value / native_value / current_value 是否自洽。
    if query2_result.get("value_source") == "easyeda_native_and_source":
        src_val = query2_result.get("source_value")
        nat_val = query2_result.get("native_value")
        if src_val == "" and nat_val == "" and (not isinstance(current_value, str) or current_value != ""):
            raise BoardGuardError(
                "EMPTY_VALUE_EVIDENCE_INVALID",
                f"器件 {designator} 的属性查询记录存在原值冲突（源值与原生读回均为空字符串，但 current_value 为 {current_value!r}），"
                "本次尚未写入，请重新读取工程并生成修改计划。",
                details={"designator": designator, "source_value": src_val, "native_value": nat_val, "current_value": current_value},
                exit_code=2,
            )
        if isinstance(nat_val, str) and nat_val.strip() and current_value != nat_val:
            raise BoardGuardError(
                "QUERY_VALUE_CONFLICT",
                f"器件 {designator} 的属性查询记录存在原值冲突（原生读回值为 {nat_val!r}，但 current_value 为 {current_value!r}），"
                "本次尚未写入，请重新读取工程并生成修改计划。",
                details={"designator": designator, "source_value": src_val, "native_value": nat_val, "current_value": current_value},
                exit_code=2,
            )
    elif "source_value" in query2_result and isinstance(query2_result.get("source_value"), str):
        if current_value != query2_result["source_value"]:
            raise BoardGuardError(
                "QUERY_VALUE_CONFLICT",
                f"器件 {designator} 的属性查询记录存在原值冲突（工程源值为 {query2_result['source_value']!r}，但 current_value 为 {current_value!r}），"
                "本次尚未写入，请重新读取工程并生成修改计划。",
                details={"designator": designator, "source_value": query2_result["source_value"], "current_value": current_value},
                exit_code=2,
            )

    is_initial_fill = False
    if not isinstance(current_value, str):
        if query2_result.get("native_field_present") is False:
            raise BoardGuardError(
                "NATIVE_FIELD_MISSING",
                f"嘉立创原生网表中缺少器件 {designator} 的 {actual_field} 字段",
                details={"native_field_present": False},
                exit_code=2,
            )
        raise BoardGuardError(
            "NULL_CURRENT_VALUE",
            f"器件 {designator} 的 {actual_field} 当前值为空对象（None/null），不能当作已证实的空字符串执行首次填写",
            details={
                "current_value": current_value,
                "source_value": query2_result.get("source_value"),
                "native_value": query2_result.get("native_value"),
            },
        )
    if current_value == "":
        _validate_confirmed_empty_description(query2_result, actual_field)
        is_initial_fill = True
    elif not current_value.strip():
        raise BoardGuardError(
            "WHITESPACE_ONLY_CURRENT_VALUE",
            f"器件 {designator} 的 {actual_field} 当前值仅包含空白字符，禁止当作空字符串执行首次填写",
            details={"current_value": current_value},
        )

    if new_value is not None and append_text is not None:
        raise BoardGuardError(
            "CONFLICTING_PLAN_VALUE",
            "不能同时传入 new_value 和 append_text，请根据修改模式二选一",
        )

    if append_text is not None:
        if not isinstance(append_text, str) or not append_text.strip():
            raise BoardGuardError(
                "INVALID_APPEND_TEXT",
                "追加内容（append_text）必须为包含有效字符的非空白字符串",
            )
        # 原文与追加后缀均原样拼接，保留前导/尾随空格与换行。
        resolved_new_value = current_value + append_text
        edit_mode = EDIT_MODE_APPEND
    else:
        if not isinstance(new_value, str) or not new_value.strip():
            raise BoardGuardError("INVALID_NEW_VALUE", "目标新值必须为非空字符串")
        if new_value == current_value:
            raise BoardGuardError("NO_OP_PLAN", "目标新值与当前值相同，无需生成修改计划")
        resolved_new_value = new_value
        edit_mode = EDIT_MODE_REPLACE

    target = {
        "designator": designator,
        "component_id": component_id,
        "sheet_uuid": sheet_uuid,
        "schematic_path": schematic_path,
        "field": actual_field,
        "attribute_key": attribute_key,
        "attribute_id": attribute_id,
        "current_value": current_value,
        "new_value": resolved_new_value,
        "value_source": query2_result.get("value_source"),
        "edit_mode": edit_mode,
    }
    native_probe_sha = query2_result.get("native_probe_sha256")
    if isinstance(native_probe_sha, str) and native_probe_sha.strip():
        target["native_probe_sha256"] = native_probe_sha.strip()
    if edit_mode == EDIT_MODE_APPEND:
        target["append_text"] = append_text
        if is_initial_fill:
            allowed_change = (
                f"仅在原理图页 {sheet_uuid} 中首次填写器件 {designator} ({component_id}) "
                f"已有的空白 {actual_field} 说明属性（原说明为空字符串）"
            )
        else:
            allowed_change = (
                f"仅在原理图页 {sheet_uuid} 中器件 {designator} ({component_id}) "
                f"的 {actual_field} 原说明末尾追加内容（原文保持不变）"
            )
    else:
        if is_initial_fill:
            allowed_change = (
                f"仅在原理图页 {sheet_uuid} 中首次填写器件 {designator} ({component_id}) "
                f"已有的空白 {actual_field} 说明属性（替换模式，原说明为空字符串）"
            )
        else:
            allowed_change = (
                f"仅修改原理图页 {sheet_uuid} 中器件 {designator} ({component_id}) "
                f"的 {actual_field} 实例属性"
            )

    plan_body = {
        "plan_version": 1,
        "operation": operation,
        "user_task": user_task,
        "project_path": project_path,
        "baseline_files": baseline_manifest,
        "target": target,
        "allowed_scope": {
            "allowed_operations": [operation],
            "allowed_files": sorted({schematic_path, index_path}),
            "allowed_change": allowed_change,
            "protected_scope": (
                "其余器件的存在与属性、引脚与网络连接、PCB/面板等受保护文件、工程结构均禁止改动，"
                "且不得引入新的原理图规则告警"
            ),
        },
    }
    plan_sha256 = canonical_sha256(plan_body)
    return {
        **plan_body,
        "status": "PENDING_CONFIRMATION",
        "plan_sha256": plan_sha256,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def compute_plan_sha256(plan):
    """重新计算计划正文（去除状态与时间戳后）的 SHA-256，防止计划被篡改。"""
    if not isinstance(plan, dict):
        raise BoardGuardError("PLAN_TAMPERED", "计划文件内容不是有效的 JSON 对象")
    core_keys = ("plan_version", "operation", "user_task", "project_path", "baseline_files", "target", "allowed_scope")
    missing = [key for key in core_keys if key not in plan]
    if missing:
        raise BoardGuardError(
            "PLAN_TAMPERED",
            f"计划文件缺少必要字段: {', '.join(missing)}",
            details={"missing_fields": missing},
        )
    body = {key: plan[key] for key in core_keys}
    return canonical_sha256(body)


def derive_contract_from_plan(plan):
    """从已校验的计划推导 V1 独立验收契约（与 核心工具/独立验收.py 契约格式一致）。"""
    if not isinstance(plan, dict):
        raise BoardGuardError("PLAN_TAMPERED", "计划文件内容不是有效的 JSON 对象")
    operation = plan.get("operation")
    target = plan.get("target")
    if not isinstance(operation, str) or operation not in OPERATION_WHITELIST:
        raise BoardGuardError(
            "UNSUPPORTED_OPERATION",
            f"计划中的操作 {operation} 不在白名单内；当前白名单仅允许: {sorted(OPERATION_WHITELIST)}",
            details={"operation": operation, "allowed_operations": sorted(OPERATION_WHITELIST)},
        )
    if not isinstance(target, dict):
        raise BoardGuardError("PLAN_TAMPERED", "计划文件缺少有效的 target 结构")
    expected_field = OPERATION_WHITELIST[operation]["field"]
    actual_field = target.get("field")
    if not isinstance(actual_field, str) or actual_field != expected_field or expected_field not in WHITELIST_FIELDS:
        raise BoardGuardError(
            "UNSUPPORTED_WRITE_FIELD",
            f"计划中的字段 {actual_field} 不在白名单内，操作 {operation} 仅允许 {expected_field}",
            details={"operation": operation, "expected_field": expected_field, "actual_field": actual_field},
        )
    designator = target.get("designator")
    before = target.get("current_value")
    after = target.get("new_value")
    before_valid = isinstance(before, str) and (
        bool(before.strip())
        or (
            before == ""
            and expected_field == "Description"
            and target.get("value_source") == "easyeda_native_and_source"
        )
    )
    if (
        not isinstance(designator, str)
        or not designator.strip()
        or not before_valid
        or not isinstance(after, str)
        or not after.strip()
        or before == after
    ):
        raise BoardGuardError("PLAN_TAMPERED", "计划中的位号、当前值或目标新值无效")
    # 校验计划目标中的 attribute_id 与 attribute_key 结构及指向一致，防止冻结属性编号冲突的计划。
    attr_id = target.get("attribute_id")
    attr_key = target.get("attribute_key")
    if (
        not isinstance(attr_id, str)
        or not attr_id.strip()
        or not isinstance(attr_key, (list, tuple))
        or len(attr_key) != 2
        or attr_key[0] != "ATTR"
        or attr_key[1] != attr_id
    ):
        raise BoardGuardError("PLAN_TAMPERED", "计划中的属性编号（attribute_id）与属性记录编号（attribute_key）无效或不一致")
    # 兼容旧整段计划（无 edit_mode 字段）；追加模式计划须确保 new_value 严格等于 current_value + append_text。
    edit_mode = target.get("edit_mode")
    if edit_mode is not None:
        if not isinstance(edit_mode, str) or edit_mode not in VALID_EDIT_MODES:
            raise BoardGuardError("PLAN_TAMPERED", f"计划中的修改模式无效: {edit_mode!r}")
        if edit_mode == EDIT_MODE_APPEND:
            append_val = target.get("append_text")
            if not isinstance(append_val, str) or not append_val.strip() or after != before + append_val:
                raise BoardGuardError(
                    "PLAN_TAMPERED",
                    "追加模式计划中的 append_text 无效，或拟改值不等于原文与追加内容的拼接结果",
                )
    return {
        "version": 1,
        "designator": designator,
        "field": expected_field,
        "before": before,
        "after": after,
    }


def freeze_contract(plan, current_baseline_manifest, confirmed_by, note="", expected_plan_sha256=None):
    """用户确认计划后冻结独立验收契约与确认记录。"""
    if not isinstance(confirmed_by, str) or not confirmed_by.strip():
        raise BoardGuardError("INVALID_CONFIRMATION", "必须记录确认人信息（confirmed_by）")

    actual_plan_sha = compute_plan_sha256(plan)
    if actual_plan_sha != plan.get("plan_sha256"):
        raise BoardGuardError("PLAN_TAMPERED", "计划文件内容与其 plan_sha256 不一致，请重新生成计划")
    if expected_plan_sha256 and expected_plan_sha256.strip() != actual_plan_sha:
        raise BoardGuardError(
            "PLAN_HASH_MISMATCH",
            "待确认的 plan_sha256 与当前计划不匹配，请先向用户展示最新计划后再确认",
            details={"expected": expected_plan_sha256.strip(), "actual": actual_plan_sha},
        )

    if current_baseline_manifest != plan["baseline_files"]:
        raise BoardGuardError(
            "BASELINE_CHANGED",
            "原工程在计划生成后已发生变化，请重新读取工程并生成新计划后再确认",
        )

    # 严格兼容 核心工具/独立验收.py 的 V1 验收契约格式。
    contract = derive_contract_from_plan(plan)
    contract_sha = canonical_sha256(contract)
    confirmation = {
        "status": "CONFIRMED_AND_FROZEN",
        "confirmed_at": datetime.now(timezone.utc).isoformat(),
        "confirmed_by": confirmed_by.strip(),
        "confirmation_note": (note or "").strip(),
        "plan_sha256": actual_plan_sha,
        "contract_sha256": contract_sha,
        "frozen_operation": plan["operation"],
        "project_path": plan["project_path"],
        "baseline_files": plan["baseline_files"],
        "frozen_target": plan["target"],
        "allowed_scope": plan["allowed_scope"],
    }
    return contract, confirmation


def verify_frozen_contract(plan, confirmation, contract, current_baseline_manifest):
    """执行前核对：计划、确认记录与契约完全一致，操作在白名单内，且原工程仍匹配计划基线。"""
    if not isinstance(confirmation, dict) or confirmation.get("status") != "CONFIRMED_AND_FROZEN":
        raise BoardGuardError("PLAN_NOT_CONFIRMED", "计划尚未经用户确认并冻结，禁止执行写入")

    plan_sha = compute_plan_sha256(plan)
    if plan_sha != plan.get("plan_sha256"):
        raise BoardGuardError("PLAN_TAMPERED", "计划文件内容与其保存的 plan_sha256 不一致")
    if plan_sha != confirmation.get("plan_sha256"):
        raise BoardGuardError("PLAN_TAMPERED", "冻结确认记录中的 plan_sha256 与当前计划不一致")

    # 核对确认记录中重复保存的五项核心字段必须与已批准计划完全一致。
    mismatched_fields = [
        conf_key
        for conf_key, plan_key in (
            ("frozen_operation", "operation"),
            ("frozen_target", "target"),
            ("project_path", "project_path"),
            ("baseline_files", "baseline_files"),
            ("allowed_scope", "allowed_scope"),
        )
        if confirmation.get(conf_key) != plan.get(plan_key)
    ]
    if mismatched_fields:
        raise BoardGuardError(
            "CONFIRMATION_MISMATCH",
            f"确认记录与已批准计划不一致（差异字段: {', '.join(mismatched_fields)}）",
            details={"mismatched_fields": mismatched_fields},
        )

    # 用同一套规则从已批准计划重新推导预期契约，并与磁盘契约及校验值比对。
    expected_contract = derive_contract_from_plan(plan)
    expected_contract_sha = canonical_sha256(expected_contract)
    if (
        not isinstance(contract, dict)
        or contract != expected_contract
        or canonical_sha256(contract) != expected_contract_sha
        or confirmation.get("contract_sha256") != expected_contract_sha
    ):
        raise BoardGuardError(
            "CONTRACT_TAMPERED",
            "冻结的验收契约与已批准计划推导出的契约或校验值不一致",
            details={
                "expected_contract_sha256": expected_contract_sha,
                "actual_contract_sha256": canonical_sha256(contract) if isinstance(contract, dict) else None,
                "confirmation_contract_sha256": confirmation.get("contract_sha256"),
            },
        )

    if current_baseline_manifest != plan["baseline_files"]:
        raise BoardGuardError(
            "BASELINE_CHANGED",
            "执行前核对发现原工程文件已变化，与计划中的基线指纹不匹配，已中止执行",
        )

    return expected_contract, expected_contract_sha
