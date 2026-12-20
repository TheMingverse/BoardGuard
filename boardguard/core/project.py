"""本地单板单页嘉立创EDA工程的只读检查与查询。"""

import json
from pathlib import Path
import sys

from boardguard.core.errors import BoardGuardError
from boardguard.core.paths import ensure_runtime_import_paths, get_resource_root

REPO_ROOT = get_resource_root()
ensure_runtime_import_paths()

from 运行变更实验 import hashes, part_info, project_state, read_json  # noqa: E402

# 首个受支持的写入操作只允许原理图实例说明字段 Description。
WHITELIST_FIELDS = frozenset({"Description"})
FIELD_TO_OPERATION = {"Description": "update_schematic_description"}
SCHEMATIC_DOCUMENT_TYPE = 1


def _extract_native_schematic_parts(netlist, *, source_label="嘉立创原生读取记录"):
    """严格校验并解析原理图原生网表，替代直接下标访问以避免原始 TypeError/KeyError。"""
    if not isinstance(netlist, dict):
        raise BoardGuardError(
            "NATIVE_PROBE_INVALID",
            f"{source_label}缺少有效的原理图网表（netlist 为空或格式异常），本次尚未写入，请重新读取工程。",
            details={"netlist_type": type(netlist).__name__},
            exit_code=2,
        )
    components = netlist.get("components")
    if not isinstance(components, dict):
        raise BoardGuardError(
            "NATIVE_PROBE_INVALID",
            f"{source_label}中的器件网表结构异常（components 缺失或格式无效），本次尚未写入，请重新读取工程。",
            details={"components_type": type(components).__name__},
            exit_code=2,
        )
    parts = {}
    for uid, component in components.items():
        if not isinstance(uid, str) or not isinstance(component, dict):
            raise BoardGuardError(
                "NATIVE_PROBE_INVALID",
                f"{source_label}中的器件记录结构异常（uid={uid!r}），本次尚未写入，请重新读取工程。",
                details={"uid": uid, "component_type": type(component).__name__},
                exit_code=2,
            )
        fields = component.get("props")
        pins = component.get("pinInfoMap")
        if not isinstance(fields, dict) or not isinstance(pins, dict):
            raise BoardGuardError(
                "NATIVE_PROBE_INVALID",
                f"{source_label}中的器件 {uid} 缺少有效的 props 或 pinInfoMap 结构，本次尚未写入，请重新读取工程。",
                details={
                    "uid": uid,
                    "props_type": type(fields).__name__,
                    "pin_info_map_type": type(pins).__name__,
                },
                exit_code=2,
            )
        ref = fields.get("Designator")
        if not isinstance(ref, str) or not ref.strip():
            raise BoardGuardError(
                "NATIVE_PROBE_INVALID",
                f"{source_label}中存在缺少有效位号（Designator）的器件记录（uid={uid}），无法可靠核对。",
                details={"uid": uid, "designator": ref},
                exit_code=2,
            )
        if ref in parts:
            raise BoardGuardError(
                "NATIVE_PROBE_INVALID",
                f"{source_label}中存在重复位号 {ref}，无法唯一定位器件，已停止执行。",
                details={"designator": ref, "uid": uid},
                exit_code=2,
            )
        parts[ref] = {"uid": uid, "fields": fields, "pins": pins}
    return parts


def validate_schematic_probe_payload(
    probe,
    *,
    expected_sheet_uuid=None,
    designator=None,
    field=None,
    source_label="嘉立创原生读取记录",
):
    """统一校验原理图原生读回载荷（value 对象）：文档类型、页面 UUID、网表、器件及 DRC 结构。"""
    if not isinstance(probe, dict):
        raise BoardGuardError(
            "NATIVE_PROBE_INVALID",
            f"{source_label}内容格式异常（应为 JSON 对象，实际为 {type(probe).__name__}），本次尚未写入，请重新读取工程。",
            details={"payload_type": type(probe).__name__},
            exit_code=2,
        )

    document = probe.get("document")
    if not isinstance(document, dict):
        raise BoardGuardError(
            "NATIVE_PROBE_INVALID",
            f"{source_label}缺少有效的原理图页面信息（document），本次尚未写入，请重新读取工程。",
            details={"document_type": type(document).__name__},
            exit_code=2,
        )

    doc_type = document.get("documentType")
    if type(doc_type) is not int or doc_type != SCHEMATIC_DOCUMENT_TYPE:
        raise BoardGuardError(
            "NATIVE_PROBE_INVALID",
            f"{source_label}文档类型不是原理图页（documentType={doc_type!r}），为避免读取错误文档，已停止执行。",
            details={"expected_document_type": SCHEMATIC_DOCUMENT_TYPE, "actual_document_type": doc_type},
            exit_code=2,
        )

    doc_uuid = document.get("uuid")
    if not isinstance(doc_uuid, str) or not doc_uuid.strip():
        raise BoardGuardError(
            "NATIVE_PROBE_INVALID",
            f"{source_label}缺少有效的原理图页面标识（document.uuid），已停止执行。",
            details={"document_uuid": doc_uuid},
            exit_code=2,
        )
    if expected_sheet_uuid is not None and doc_uuid != expected_sheet_uuid:
        raise BoardGuardError(
            "NATIVE_PROBE_SHEET_MISMATCH",
            f"当前读取记录来自其他原理图页面（期望页面 {expected_sheet_uuid}，实际页面 {doc_uuid}），"
            "为避免修改错误的器件，已停止执行。",
            details={"expected_sheet_uuid": expected_sheet_uuid, "actual_sheet_uuid": doc_uuid},
            exit_code=2,
        )

    drc = probe.get("drc")
    if not isinstance(drc, list):
        raise BoardGuardError(
            "NATIVE_PROBE_INVALID",
            f"{source_label}缺少有效的原理图规则检查列表（drc），本次尚未写入，请重新读取工程。",
            details={"drc_type": type(drc).__name__},
            exit_code=2,
        )

    parts = _extract_native_schematic_parts(probe.get("netlist"), source_label=source_label)

    if designator is not None:
        if designator not in parts:
            raise BoardGuardError(
                "NATIVE_COMPONENT_MISSING",
                f"嘉立创原生网表中未找到器件 {designator}，本次尚未写入，请检查工程后重新生成计划。",
                details={"designator": designator, "sheet_uuid": doc_uuid},
                exit_code=2,
            )
        if field is not None:
            native_fields = parts[designator]["fields"]
            if field not in native_fields:
                raise BoardGuardError(
                    "NATIVE_FIELD_MISSING",
                    f"嘉立创原生网表中缺少器件 {designator} 的 {field} 字段，本次尚未写入，请检查工程后重新生成计划。",
                    details={
                        "designator": designator,
                        "field": field,
                        "native_available_fields": sorted(native_fields),
                    },
                    exit_code=2,
                )
    return document, parts


def validate_schematic_probe_file(
    probe_file,
    *,
    expected_sheet_uuid=None,
    designator=None,
    field=None,
):
    """统一校验磁盘上的嘉立创 CLI 原理图原生响应文件（顶层响应信封 + 载荷结构）。"""
    path = Path(probe_file)
    target_hint = f" {designator} 的" if designator else ""
    if not path.is_file():
        raise BoardGuardError(
            "NATIVE_PROBE_MISSING",
            f"无法确认{target_hint}原始说明。嘉立创读取记录（{path.name}）缺失，本次尚未写入，请重新生成修改计划。",
            details={"probe_file": str(path), "designator": designator, "field": field},
            exit_code=2,
        )
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise BoardGuardError(
            "NATIVE_PROBE_INVALID",
            f"无法读取嘉立创原生读取记录（{path.name}）：{exc}。本次尚未写入，请重新读取工程。",
            details={"probe_file": str(path), "reason": str(exc)},
            exit_code=2,
        ) from exc
    if not raw_text.strip():
        raise BoardGuardError(
            "NATIVE_PROBE_INVALID",
            f"嘉立创原生读取记录（{path.name}）为空文件，本次尚未写入，请重新读取工程。",
            details={"probe_file": str(path)},
            exit_code=2,
        )
    try:
        envelope = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise BoardGuardError(
            "NATIVE_PROBE_INVALID",
            f"嘉立创原生读取记录（{path.name}）JSON 格式损坏，本次尚未写入，请重新读取工程。",
            details={"probe_file": str(path), "reason": str(exc)},
            exit_code=2,
        ) from exc
    if not isinstance(envelope, dict):
        raise BoardGuardError(
            "NATIVE_PROBE_INVALID",
            f"嘉立创原生读取记录（{path.name}）顶层必须是 JSON 对象（实际为 {type(envelope).__name__}），本次尚未写入。",
            details={"probe_file": str(path), "top_type": type(envelope).__name__},
            exit_code=2,
        )
    if "ok" not in envelope:
        raise BoardGuardError(
            "NATIVE_PROBE_INVALID",
            f"嘉立创原生读取记录（{path.name}）缺少顶层执行状态 ok 字段，本次尚未写入，请重新读取工程。",
            details={"probe_file": str(path)},
            exit_code=2,
        )
    if envelope["ok"] is not True:
        raise BoardGuardError(
            "NATIVE_PROBE_FAILED",
            f"嘉立创原生读取记录显示读取失败（ok={envelope['ok']!r}），本次尚未写入，请重新读取工程。",
            details={"probe_file": str(path), "ok": envelope["ok"], "error": envelope.get("error")},
            exit_code=2,
        )
    if envelope.get("error") is not None:
        raise BoardGuardError(
            "NATIVE_PROBE_FAILED",
            f"嘉立创原生读取记录包含错误信息，本次尚未写入，请重新读取工程。",
            details={"probe_file": str(path), "error": envelope.get("error")},
            exit_code=2,
        )
    exit_file = path.with_suffix(".exit.txt")
    if exit_file.is_file():
        try:
            exit_lines = exit_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            raise BoardGuardError(
                "NATIVE_PROBE_INVALID",
                f"无法读取嘉立创原生读取退出状态文件（{exit_file.name}）：{exc}，本次尚未写入。",
                details={"exit_file": str(exit_file)},
                exit_code=2,
            ) from exc
        first_line = exit_lines[0].strip() if exit_lines else ""
        if first_line != "0":
            raise BoardGuardError(
                "NATIVE_PROBE_FAILED",
                f"嘉立创原生读取进程退出码异常（{first_line or '空'}），本次尚未写入，请重新读取工程。",
                details={"exit_file": str(exit_file), "exit_code_line": first_line},
                exit_code=2,
            )
    payload = envelope.get("value")
    document, parts = validate_schematic_probe_payload(
        payload,
        expected_sheet_uuid=expected_sheet_uuid,
        designator=designator,
        field=field,
        source_label=f"嘉立创原生读取记录（{path.name}）",
    )
    return payload, document, parts


def compute_manifest(project_path):
    """计算工程目录下全部文件的 SHA-256 清单。"""
    root = Path(project_path).resolve()
    if not root.is_dir():
        raise BoardGuardError("PROJECT_NOT_FOUND", f"工程目录不存在: {root}", exit_code=2)
    return hashes(root)


def inspect_project(project_path):
    """校验工程为受支持的本地单板单页 .eprj3 工程并返回关键索引信息。"""
    root = Path(project_path).resolve()
    if not root.is_dir():
        raise BoardGuardError("PROJECT_NOT_FOUND", f"工程目录不存在: {root}", exit_code=2)
    indices = sorted(root.glob("*.eprj3"))
    if len(indices) != 1:
        raise BoardGuardError(
            "UNSUPPORTED_PROJECT",
            f"工程目录须包含且仅包含一个 .eprj3 索引文件，当前找到 {len(indices)} 个",
            details={"project_path": str(root), "index_count": len(indices)},
        )
    index_path = indices[0]
    try:
        index_data = read_json(index_path)
    except Exception as exc:
        raise BoardGuardError(
            "INVALID_PROJECT_INDEX",
            f"无法解析工程索引文件 {index_path.name}: {exc}",
            details={"index_path": str(index_path)},
            exit_code=2,
        ) from exc

    profile = index_data.get("profile")
    if not isinstance(profile, dict):
        raise BoardGuardError("UNSUPPORTED_PROJECT", "工程索引缺少 profile 结构")

    counts = {}
    for section in ("boards", "sheets", "schematics", "pcbs"):
        entries = profile.get(section)
        if not isinstance(entries, dict) or len(entries) != 1:
            counts[section] = len(entries) if isinstance(entries, dict) else None
    if counts:
        raise BoardGuardError(
            "UNSUPPORTED_PROJECT",
            "当前首版仅支持本地单板单页工程（boards/sheets/schematics/pcbs 须各为 1 项）",
            details={"project_path": str(root), "invalid_sections": counts},
        )

    esch_files = sorted(root.rglob("*.esch2"))
    if len(esch_files) != 1:
        raise BoardGuardError(
            "UNSUPPORTED_PROJECT",
            f"当前首版仅支持单个原理图文件（.esch2），当前找到 {len(esch_files)} 个",
            details={"project_path": str(root), "schematic_file_count": len(esch_files)},
        )

    sheet_uuid = next(iter(profile["sheets"]))
    return {
        "project_path": str(root),
        "index_path": index_path.relative_to(root).as_posix(),
        "schematic_path": esch_files[0].relative_to(root).as_posix(),
        "sheet_uuid": sheet_uuid,
    }


def _load_schematic_records(project_path):
    info = inspect_project(project_path)
    root = Path(info["project_path"])
    try:
        sch_path, lines, _, _, records = project_state(root, "schematic")
    except Exception as exc:
        raise BoardGuardError(
            "SCHEMATIC_PARSE_ERROR",
            f"解析原理图源记录失败: {exc}",
            details={"project_path": str(root)},
            exit_code=2,
        ) from exc
    return info, sch_path, lines, records


def list_component_designators(project_path):
    """只读读取原理图中全部有效器件实例的位号集合（仅用于本地校验，不得整表发送给模型）。"""
    return sorted(list_component_designator_counts(project_path))


def list_component_designator_counts(project_path):
    """只读统计原理图中各有效器件位号的出现次数（用于识别重复位号与工程身份不唯一）。"""
    _, _, _, records = _load_schematic_records(project_path)
    counts = {}
    for (kind, _), (_, body) in records.items():
        if kind != "ATTR" or body.get("key") != "Designator":
            continue
        val = body.get("value")
        parent_id = body.get("parentId")
        if isinstance(val, str) and val.strip() and ("COMPONENT", parent_id) in records:
            ref = val.strip()
            counts[ref] = counts.get(ref, 0) + 1
    return counts


def find_component(project_path, designator):
    """只读查询 1：按位号查找原理图器件。

    明确区分查不到位号与匹配多个器件，并且不直接返回目标属性的当前值，
    促使调用方继续凭 component_id 发起第二次属性查询。
    """
    if not isinstance(designator, str) or not designator.strip():
        raise BoardGuardError("INVALID_DESIGNATOR", "位号不能为空")
    target_ref = designator.strip()
    info, _, _, records = _load_schematic_records(project_path)

    matches = []
    case_suggestions = []
    for (kind, attr_id), (_, body) in records.items():
        if kind != "ATTR" or body.get("key") != "Designator":
            continue
        val = body.get("value")
        if not isinstance(val, str):
            continue
        parent_id = body.get("parentId")
        has_component = ("COMPONENT", parent_id) in records
        if val == target_ref:
            matches.append(
                {
                    "designator": val,
                    "component_id": parent_id,
                    "designator_attr_id": attr_id,
                    "has_live_component": has_component,
                    "sheet_uuid": info["sheet_uuid"],
                }
            )
        elif val.casefold() == target_ref.casefold() and has_component:
            case_suggestions.append(val)

    if not matches:
        details = {"designator": target_ref, "sheet_uuid": info["sheet_uuid"]}
        if case_suggestions:
            details["case_insensitive_suggestions"] = sorted(set(case_suggestions))
        raise BoardGuardError(
            "DESIGNATOR_NOT_FOUND",
            f"在原理图 {info['schematic_path']} 中未找到位号 {target_ref}",
            details=details,
        )

    valid_matches = [item for item in matches if item["has_live_component"]]
    if not valid_matches:
        raise BoardGuardError(
            "ORPHAN_DESIGNATOR",
            f"位号 {target_ref} 存在标注记录，但未关联有效器件实体",
            details={"designator": target_ref, "matches": matches},
        )

    if len(valid_matches) > 1:
        raise BoardGuardError(
            "AMBIGUOUS_DESIGNATOR",
            f"位号 {target_ref} 匹配到 {len(valid_matches)} 个器件，无法唯一确定目标",
            details={"designator": target_ref, "matches": valid_matches},
        )

    matched = valid_matches[0]
    component_id = matched["component_id"]
    available_fields = sorted(
        {
            body["key"]
            for (kind, _), (_, body) in records.items()
            if kind == "ATTR" and body.get("parentId") == component_id and isinstance(body.get("key"), str)
        }
    )
    return {
        "project_path": info["project_path"],
        "index_path": info["index_path"],
        "schematic_path": info["schematic_path"],
        "sheet_uuid": info["sheet_uuid"],
        "designator": matched["designator"],
        "component_id": component_id,
        "designator_attr_id": matched["designator_attr_id"],
        "available_fields": available_fields,
    }


def get_component_attribute(project_path, component_id, field, probe=None):
    """只读查询 2：根据器件 component_id 查询指定属性及其当前值。"""
    if not isinstance(component_id, str) or not component_id.strip():
        raise BoardGuardError("INVALID_COMPONENT_ID", "器件 ID 不能为空")
    if not isinstance(field, str) or not field.strip():
        raise BoardGuardError("INVALID_FIELD", "属性字段名不能为空")
    comp_id = component_id.strip()
    field_name = field.strip()
    info, _, _, records = _load_schematic_records(project_path)

    if ("COMPONENT", comp_id) not in records:
        raise BoardGuardError(
            "COMPONENT_NOT_FOUND",
            f"原理图中不存在器件 ID {comp_id}",
            details={"component_id": comp_id, "sheet_uuid": info["sheet_uuid"]},
        )

    designator_attrs = [
        body.get("value")
        for (kind, _), (_, body) in records.items()
        if kind == "ATTR" and body.get("parentId") == comp_id and body.get("key") == "Designator"
    ]
    if len(designator_attrs) != 1 or not isinstance(designator_attrs[0], str) or not designator_attrs[0].strip():
        raise BoardGuardError(
            "COMPONENT_DESIGNATOR_INVALID",
            f"器件 {comp_id} 缺少唯一的 Designator 属性",
            details={"component_id": comp_id, "designators": designator_attrs},
        )
    designator = designator_attrs[0]

    available_fields = sorted(
        {
            body["key"]
            for (kind, _), (_, body) in records.items()
            if kind == "ATTR" and body.get("parentId") == comp_id and isinstance(body.get("key"), str)
        }
    )

    attr_matches = [
        (attr_id, body)
        for (kind, attr_id), (_, body) in records.items()
        if kind == "ATTR" and body.get("parentId") == comp_id and body.get("key") == field_name
    ]
    if not attr_matches:
        raise BoardGuardError(
            "FIELD_MISSING",
            f"器件 {designator} ({comp_id}) 缺少属性字段 {field_name}",
            details={
                "designator": designator,
                "component_id": comp_id,
                "field": field_name,
                "available_fields": available_fields,
            },
        )
    if len(attr_matches) > 1:
        raise BoardGuardError(
            "AMBIGUOUS_FIELD",
            f"器件 {designator} ({comp_id}) 存在 {len(attr_matches)} 个同名属性字段 {field_name}",
            details={
                "designator": designator,
                "component_id": comp_id,
                "field": field_name,
                "attribute_ids": [attr_id for attr_id, _ in attr_matches],
            },
        )

    attr_id, body = attr_matches[0]
    source_has_value_key = "value" in body
    source_value = body["value"] if source_has_value_key else None
    native_field_present = None
    native_value = None
    value_source = "schematic_source_only"
    current_value = source_value

    if probe is not None:
        _, parts = validate_schematic_probe_payload(
            probe,
            expected_sheet_uuid=info["sheet_uuid"],
            designator=designator,
            field=field_name,
        )
        native_fields = parts[designator]["fields"]
        native_field_present = True
        native_value = native_fields[field_name]
        exact_string_match = (
            source_has_value_key
            and isinstance(source_value, str)
            and isinstance(native_value, str)
            and source_value == native_value
        )
        # 仅当源记录明确存在 value 键（值为 "" 或 null）且原生网表返回非空合法值时，才按库继承值处理。
        # 源记录完全缺少 value 键时，即使原生返回非空继承值，也不得视为可写属性状态。
        valid_inherited_value = (
            source_has_value_key
            and source_value in (None, "")
            and isinstance(native_value, str)
            and bool(native_value.strip())
        )
        source_null_without_inherited = (
            source_has_value_key
            and source_value is None
            and native_value in (None, "")
        )

        if not source_has_value_key:
            # 允许只读查询返回完整诊断（保留 source_has_value_key=False 与原生值），但 current_value 固定为 None 阻止写入。
            current_value = None
        elif exact_string_match or valid_inherited_value:
            current_value = native_value
        elif source_null_without_inherited:
            # 源记录明确为 null 且无合法非空继承值时，即使原生值为 "" 也不得误判为已证实的明确空字符串。
            current_value = None
        else:
            raise BoardGuardError(
                "VALUE_MISMATCH",
                f"源文件与嘉立创原生网表读回的 {designator}.{field_name} 不一致",
                details={
                    "designator": designator,
                    "field": field_name,
                    "source_has_value_key": source_has_value_key,
                    "source_value": source_value,
                    "native_field_present": native_field_present,
                    "native_value": native_value,
                },
                exit_code=2,
            )
        value_source = "easyeda_native_and_source"

    return {
        "project_path": info["project_path"],
        "index_path": info["index_path"],
        "schematic_path": info["schematic_path"],
        "sheet_uuid": info["sheet_uuid"],
        "designator": designator,
        "component_id": comp_id,
        "field": field_name,
        "attribute_key": ["ATTR", attr_id],
        "attribute_id": attr_id,
        "source_has_value_key": source_has_value_key,
        "source_value": source_value,
        "native_field_present": native_field_present,
        "native_value": native_value,
        "current_value": current_value,
        "value_source": value_source,
        "z_index": body.get("zIndex"),
        "writable_by_whitelist": field_name in WHITELIST_FIELDS,
        "allowed_write_operation": FIELD_TO_OPERATION.get(field_name),
    }
