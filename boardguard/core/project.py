"""本地单板单页嘉立创EDA工程的只读检查与查询。"""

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
        parts = part_info(probe["netlist"])
        if designator not in parts:
            raise BoardGuardError(
                "NATIVE_COMPONENT_MISSING",
                f"嘉立创原生网表中未找到位号 {designator}",
                details={"designator": designator, "component_id": comp_id},
                exit_code=2,
            )
        native_fields = parts[designator]["fields"]
        native_field_present = field_name in native_fields
        if not native_field_present:
            raise BoardGuardError(
                "NATIVE_FIELD_MISSING",
                f"嘉立创原生网表中缺少器件 {designator} 的 {field_name} 字段",
                details={
                    "designator": designator,
                    "component_id": comp_id,
                    "field": field_name,
                    "native_available_fields": sorted(native_fields),
                },
                exit_code=2,
            )
        native_value = native_fields[field_name]
        exact_string_match = (
            source_has_value_key
            and isinstance(source_value, str)
            and isinstance(native_value, str)
            and source_value == native_value
        )
        valid_inherited_value = (
            source_value in (None, "")
            and isinstance(native_value, str)
            and bool(native_value.strip())
        )
        source_null_or_missing_without_inherited = source_value is None and native_value in (None, "")

        if exact_string_match or valid_inherited_value:
            current_value = native_value
        elif source_null_or_missing_without_inherited:
            # 源记录缺失 value 键或为 null 时，即使原生值为 "" 也不得误判为已证实的明确空字符串。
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
