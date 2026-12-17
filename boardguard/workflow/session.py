"""有状态、可审计的改版任务工作流，供 A 阶段 Skill 与 B 阶段桌面端共用。"""

from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sys

from boardguard.adapters.easyeda import (
    execute_whitelisted_edit,
    query_doctor,
    read_schematic_probe,
    resolve_cli,
    run_independent_verifier,
)
from boardguard.core.contract import (
    OPERATION_WHITELIST,
    build_plan,
    canonical_sha256,
    freeze_contract,
    verify_frozen_contract,
)
from boardguard.core.errors import BoardGuardError
from boardguard.core.paths import ensure_runtime_import_paths, get_default_archive_root
from boardguard.core.project import (
    REPO_ROOT,
    compute_manifest,
    find_component,
    get_component_attribute,
    inspect_project,
    validate_schematic_probe_file,
    validate_schematic_probe_payload,
)

ensure_runtime_import_paths()

from 运行变更实验 import read_json, write_json  # noqa: E402

DEFAULT_ARCHIVE_ROOT = get_default_archive_root()
BASELINE_PROBE_RELATIVE_PATH = "evidence/baseline-probe/baseline-schematic.json"
_MODERN_QUERY_EVIDENCE_KEYS = (
    "baseline_manifest_sha256",
    "native_probe_file",
    "native_probe_sha256",
)


def _has_modern_query_markers(q2, approved_target=None):
    """判断属性查询或计划记录是否带有新版证据格式特征（仅依据结构字段，不依赖日期、路径或工程名）。"""
    return any(key in q2 for key in _MODERN_QUERY_EVIDENCE_KEYS) or (
        isinstance(approved_target, dict) and "native_probe_sha256" in approved_target
    )


def _verify_native_probe_bindings(q2, probe_file, *, q2_ref, approved_target=None):
    """核对新版任务记录与已批准计划绑定的嘉立创原生读取路径及文件指纹，防止删改证据或指纹字段。"""
    actual_probe_sha = sha256(probe_file.read_bytes()).hexdigest()
    has_q2_probe_file = "native_probe_file" in q2
    has_q2_probe_sha = "native_probe_sha256" in q2
    has_plan_probe_sha = isinstance(approved_target, dict) and "native_probe_sha256" in approved_target
    recorded_q2_probe_file = q2.get("native_probe_file")
    recorded_q2_probe_sha = q2.get("native_probe_sha256")
    recorded_plan_probe_sha = approved_target.get("native_probe_sha256") if isinstance(approved_target, dict) else None

    if has_q2_probe_file and _norm_rel_path(recorded_q2_probe_file) != BASELINE_PROBE_RELATIVE_PATH:
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            f"无法确认 {q2_ref} 的原始说明。属性查询记录中的嘉立创读取证据路径（native_probe_file）无效，本次尚未写入，请重新读取工程。",
            details={"designator": q2_ref, "native_probe_file": recorded_q2_probe_file},
            exit_code=2,
        )
    if has_q2_probe_file and (not isinstance(recorded_q2_probe_sha, str) or not recorded_q2_probe_sha.strip()):
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            f"无法确认 {q2_ref} 的原始说明。属性查询记录缺少绑定的嘉立创读取证据指纹（native_probe_sha256），本次尚未写入，请重新读取工程。",
            details={"designator": q2_ref, "native_probe_file": recorded_q2_probe_file},
            exit_code=2,
        )
    if has_q2_probe_sha and not has_q2_probe_file:
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            f"无法确认 {q2_ref} 的原始说明。属性查询记录缺少嘉立创读取证据路径声明（native_probe_file），本次尚未写入，请重新读取工程。",
            details={"designator": q2_ref},
            exit_code=2,
        )
    if (
        "baseline_manifest_sha256" in q2
        and q2.get("value_source") == "easyeda_native_and_source"
        and (not has_q2_probe_file or not has_q2_probe_sha)
    ):
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            f"无法确认 {q2_ref} 的原始说明。新版属性查询记录缺少绑定的嘉立创读取证据路径或指纹，本次尚未写入，请重新读取工程。",
            details={
                "designator": q2_ref,
                "has_native_probe_file": has_q2_probe_file,
                "has_native_probe_sha256": has_q2_probe_sha,
            },
            exit_code=2,
        )
    if has_q2_probe_sha and (not isinstance(recorded_q2_probe_sha, str) or recorded_q2_probe_sha != actual_probe_sha):
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            f"无法确认 {q2_ref} 的原始说明。嘉立创读取记录指纹与查询时记录不一致，本次尚未写入，请重新生成修改计划。",
            details={"expected_probe_sha256": recorded_q2_probe_sha, "actual_probe_sha256": actual_probe_sha},
            exit_code=2,
        )
    if has_plan_probe_sha and (
        not isinstance(recorded_plan_probe_sha, str)
        or recorded_plan_probe_sha != actual_probe_sha
        or recorded_q2_probe_sha != recorded_plan_probe_sha
    ):
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            f"无法确认 {q2_ref} 的原始说明。嘉立创读取记录与已批准计划绑定的证据指纹不一致，本次尚未写入，请重新生成修改计划。",
            details={
                "expected_probe_sha256": recorded_plan_probe_sha,
                "q2_probe_sha256": recorded_q2_probe_sha,
                "actual_probe_sha256": actual_probe_sha,
            },
            exit_code=2,
        )
    return actual_probe_sha


def _verify_auxiliary_flags(q2, live_attr, *, requires_native_probe, approved_target=None):
    """核对 source_has_value_key 与 native_field_present，并按真实工程事实处理旧版非空记录兼容。

    返回 (mismatched_fields, used_legacy_compat)：
    - 仅当两个历史新增辅助标志同时缺失、无新版证据特征（baseline_manifest_sha256 / native_probe_*）、
      且经真实工程源记录与（必要时）有效原生读取证实为非空说明时，才允许在内存中依据 live_attr 推导核对；
    - 禁止修改磁盘历史文件，禁止对空字符串首次填写启用旧版兼容，禁止用 Python 宽松真值放行非法类型。
    """
    has_src_flag = "source_has_value_key" in q2
    has_nat_flag = "native_field_present" in q2
    expected_src_flag = live_attr["source_has_value_key"]
    expected_nat_flag = live_attr["native_field_present"]

    live_is_verified_nonempty = (
        expected_src_flag is True
        and isinstance(live_attr.get("current_value"), str)
        and bool(live_attr["current_value"].strip())
        and (not requires_native_probe or expected_nat_flag is True)
    )
    has_modern_markers = _has_modern_query_markers(q2, approved_target)

    if not has_src_flag and not has_nat_flag:
        if live_is_verified_nonempty and not has_modern_markers:
            # 基于真实工程源记录和有效原生证据在内存中推导历史记录缺失的辅助标志，绝不写回磁盘。
            return [], True
        missing = ["source_has_value_key"]
        if requires_native_probe or has_modern_markers:
            missing.append("native_field_present")
        return missing, False

    mismatched = []
    if not has_src_flag or type(q2["source_has_value_key"]) is not bool or q2["source_has_value_key"] is not expected_src_flag:
        mismatched.append("source_has_value_key")

    if requires_native_probe:
        if not has_nat_flag or type(q2["native_field_present"]) is not bool or q2["native_field_present"] is not True:
            mismatched.append("native_field_present")
    else:
        if not has_nat_flag or q2["native_field_present"] is not None:
            mismatched.append("native_field_present")

    return mismatched, False


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def _read_json_dict(path, *, error_code, role_label, missing_code=None, exit_code=2):
    """安全读取要求为 JSON 对象的证据文件，对缺失、空文件、损坏 JSON 和非对象类型返回结构化错误。"""
    target = Path(path)
    if not target.is_file():
        raise BoardGuardError(
            missing_code or error_code,
            f"缺少{role_label}（{target.name}），本次尚未写入，请重新生成修改计划。",
            details={"path": str(target)},
            exit_code=exit_code,
        )
    try:
        raw_text = target.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise BoardGuardError(
            error_code,
            f"无法读取{role_label}（{target.name}）：{exc}。本次尚未写入，请重新生成修改计划。",
            details={"path": str(target), "reason": str(exc)},
            exit_code=exit_code,
        ) from exc
    if not raw_text.strip():
        raise BoardGuardError(
            error_code,
            f"{role_label}（{target.name}）为空文件，本次尚未写入，请重新生成修改计划。",
            details={"path": str(target)},
            exit_code=exit_code,
        )
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise BoardGuardError(
            error_code,
            f"{role_label}（{target.name}）JSON 格式损坏，本次尚未写入，请重新生成修改计划。",
            details={"path": str(target), "reason": str(exc)},
            exit_code=exit_code,
        ) from exc
    if not isinstance(data, dict):
        raise BoardGuardError(
            error_code,
            f"{role_label}（{target.name}）格式异常（应为 JSON 对象，实际为 {type(data).__name__}），本次尚未写入，请重新生成修改计划。",
            details={"path": str(target), "actual_type": type(data).__name__},
            exit_code=exit_code,
        )
    return data


def _load_task(task_dir):
    root = Path(task_dir).resolve()
    task_file = root / "00_task.json"
    if not task_file.is_file():
        raise BoardGuardError("TASK_NOT_FOUND", f"任务目录未初始化（缺少 00_task.json）: {root}", exit_code=2)
    task = _read_json_dict(task_file, error_code="TASK_INVALID", role_label="任务元数据文件", exit_code=2)
    if not isinstance(task.get("project_path"), str) or not task["project_path"].strip():
        raise BoardGuardError("TASK_INVALID", "任务元数据缺少有效的原工程路径（project_path）", exit_code=2)
    return root, task


def _append_tool_call(task_root, step, arguments, ok, output_artifact=None, summary=None, error=None):
    log_path = task_root / "tool_calls.json"
    entries = []
    if log_path.is_file():
        try:
            loaded = read_json(log_path)
            if isinstance(loaded, list):
                entries = loaded
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            entries = []
    record = {
        "seq": len(entries) + 1,
        "timestamp": _utc_now(),
        "step": step,
        "arguments": arguments,
        "ok": ok,
    }
    if output_artifact is not None:
        record["output_artifact"] = output_artifact
    if summary is not None:
        record["summary"] = summary
    if error is not None:
        record["error"] = error
    entries.append(record)
    write_json(log_path, entries)
    return record


def _same_path(left, right):
    if not isinstance(left, str) or not isinstance(right, str) or not left.strip() or not right.strip():
        return False
    try:
        return os.path.normcase(str(Path(left).resolve())) == os.path.normcase(str(Path(right).resolve()))
    except (OSError, ValueError):
        return False


def _norm_rel_path(value):
    if not isinstance(value, str):
        return ""
    return value.strip().replace("\\", "/")


def _invalidate_executable_plan_artifacts(task_root, *, reason):
    """在未执行任务重新查询或重新规划时，将旧的可执行计划/确认/契约移入历史归档，防止失败后沿用旧状态。"""
    if (task_root / "05_execution.json").is_file():
        return
    existing = [name for name in ("03_plan.json", "04_confirmation.json", "04_contract.json") if (task_root / name).is_file()]
    if not existing:
        return
    history_dir = task_root / "superseded_history"
    history_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    for name in existing:
        src = task_root / name
        dst = history_dir / f"{stamp}_{reason}_{name}"
        shutil.move(str(src), str(dst))


def _require_record_str(mapping, key, *, role_label, stage_label, error_code="INVALID_QUERY_EVIDENCE", designator=None):
    target_hint = f"器件 {designator} 的" if isinstance(designator, str) and designator.strip() else ""
    if key not in mapping:
        raise BoardGuardError(
            error_code,
            f"{stage_label}失败：{role_label}缺少必要字段（{key}），当前无法确认{target_hint}修改对象，本次尚未写入，请重新读取工程。",
            details={"missing_field": key, "role": role_label, "stage": stage_label, "designator": designator},
            exit_code=2,
        )
    value = mapping[key]
    if not isinstance(value, str) or not value.strip():
        raise BoardGuardError(
            error_code,
            f"{stage_label}失败：{role_label}中的字段 {key} 无效，当前无法确认{target_hint}修改对象，本次尚未写入，请重新读取工程。",
            details={"invalid_field": key, "value": value, "role": role_label, "stage": stage_label, "designator": designator},
            exit_code=2,
        )
    return value


def _validate_record_attribute_identity(mapping, *, role_label, stage_label, error_code="INVALID_QUERY_EVIDENCE", designator=None):
    attr_id = _require_record_str(
        mapping, "attribute_id", role_label=role_label, stage_label=stage_label, error_code=error_code, designator=designator
    )
    target_hint = f"器件 {designator} 的" if isinstance(designator, str) and designator.strip() else ""
    if "attribute_key" not in mapping:
        raise BoardGuardError(
            error_code,
            f"{stage_label}失败：{role_label}缺少必要的目标编号（attribute_key），当前无法确认{target_hint}修改对象，本次尚未写入，请重新读取工程。",
            details={"missing_field": "attribute_key", "role": role_label, "stage": stage_label, "designator": designator},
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
            f"{stage_label}失败：{role_label}中的属性记录编号（attribute_key）格式无效，当前无法确认{target_hint}修改对象，本次尚未写入，请重新读取工程。",
            details={"attribute_key": attr_key, "role": role_label, "stage": stage_label, "designator": designator},
            exit_code=2,
        )
    if attr_key[1] != attr_id:
        raise BoardGuardError(
            "QUERY_IDENTITY_MISMATCH" if error_code == "INVALID_QUERY_EVIDENCE" else error_code,
            f"{stage_label}失败：{target_hint}属性编号（attribute_id={attr_id}）与属性记录编号（attribute_key={list(attr_key)}）不一致，"
            "本次尚未写入，请重新读取工程并生成修改计划。",
            details={"designator": designator, "attribute_id": attr_id, "attribute_key": list(attr_key), "stage": stage_label},
            exit_code=2,
        )
    return attr_id, [attr_key[0], attr_key[1]]


def _verify_task_attribute_evidence(
    task_root,
    task,
    current_manifest,
    *,
    stage,
    operation="update_schematic_description",
    q1=None,
    q2=None,
    approved_target=None,
):
    """统一核对工程源数据、有效原生读取证据、查询记录与目标身份（覆盖计划前、确认前、执行前三个阶段）。"""
    stage_labels = {"plan": "生成计划", "confirm": "确认计划", "execute": "执行写入前核对"}
    stage_label = stage_labels.get(stage, stage)
    is_plan_stage = stage == "plan"
    evidence_error_code = "INVALID_QUERY_EVIDENCE" if is_plan_stage else "EMPTY_VALUE_EVIDENCE_INVALID"

    if not isinstance(operation, str) or operation not in OPERATION_WHITELIST:
        raise BoardGuardError(
            "UNSUPPORTED_OPERATION",
            f"不支持的写入操作 {operation}；当前白名单仅允许: {sorted(OPERATION_WHITELIST)}",
            details={"operation": operation, "allowed_operations": sorted(OPERATION_WHITELIST)},
        )
    expected_field = OPERATION_WHITELIST[operation]["field"]

    # 1. 从真实工程重新核对项目路径、索引、原理图路径与页面 UUID，不盲信缓存元数据。
    live_info = inspect_project(task["project_path"])
    task_info = task.get("project_info")
    if isinstance(task_info, dict):
        if (
            (isinstance(task_info.get("project_path"), str) and not _same_path(task_info["project_path"], live_info["project_path"]))
            or (isinstance(task_info.get("index_path"), str) and _norm_rel_path(task_info["index_path"]) != live_info["index_path"])
            or (isinstance(task_info.get("schematic_path"), str) and _norm_rel_path(task_info["schematic_path"]) != live_info["schematic_path"])
            or (isinstance(task_info.get("sheet_uuid"), str) and task_info["sheet_uuid"] != live_info["sheet_uuid"])
        ):
            raise BoardGuardError(
                "EMPTY_VALUE_EVIDENCE_INVALID" if not is_plan_stage else "QUERY_IDENTITY_MISMATCH",
                f"{stage_label}失败：任务初始化记录中的工程或页面信息与当前实际工程不一致，为避免修改错误对象，本次尚未写入，请重新初始化任务。",
                details={"task_project_info": task_info, "live_project_info": live_info},
                exit_code=2,
            )

    # 2. 若已存在批准目标（confirm / execute 阶段），先校验目标身份结构并与实时工程比对。
    if approved_target is not None:
        if not isinstance(approved_target, dict):
            raise BoardGuardError(
                "PLAN_TAMPERED",
                f"{stage_label}失败：批准目标结构无效，本次尚未写入，请重新生成修改计划。",
                exit_code=2,
            )
        target_ref = _require_record_str(
            approved_target, "designator", role_label="批准目标", stage_label=stage_label, error_code="PLAN_TAMPERED"
        )
        target_comp_id = _require_record_str(
            approved_target, "component_id", role_label="批准目标", stage_label=stage_label, error_code="PLAN_TAMPERED", designator=target_ref
        )
        target_sheet = _require_record_str(
            approved_target, "sheet_uuid", role_label="批准目标", stage_label=stage_label, error_code="PLAN_TAMPERED", designator=target_ref
        )
        target_sch = _require_record_str(
            approved_target, "schematic_path", role_label="批准目标", stage_label=stage_label, error_code="PLAN_TAMPERED", designator=target_ref
        )
        target_field = _require_record_str(
            approved_target, "field", role_label="批准目标", stage_label=stage_label, error_code="PLAN_TAMPERED", designator=target_ref
        )
        target_attr_id, target_attr_key = _validate_record_attribute_identity(
            approved_target, role_label="批准目标", stage_label=stage_label, error_code="PLAN_TAMPERED", designator=target_ref
        )
        if target_field != expected_field:
            raise BoardGuardError(
                "UNSUPPORTED_WRITE_FIELD",
                f"操作 {operation} 仅允许修改 {expected_field} 字段，批准目标字段为 {target_field}",
                details={"operation": operation, "expected_field": expected_field, "actual_field": target_field},
            )
        if target_sheet != live_info["sheet_uuid"] or _norm_rel_path(target_sch) != live_info["schematic_path"]:
            raise BoardGuardError(
                "EMPTY_VALUE_EVIDENCE_INVALID",
                f"批准目标所属原理图页面（{target_sheet} / {target_sch}）与当前实际工程页面（{live_info['sheet_uuid']} / {live_info['schematic_path']}）不一致，"
                "为避免修改错误的器件，本次尚未写入，请重新生成修改计划。",
                details={"target_sheet_uuid": target_sheet, "live_sheet_uuid": live_info["sheet_uuid"]},
                exit_code=2,
            )

    # 3. 确定本阶段需要读取与核对的 01/02 查询记录。
    probe_file = task_root / "evidence" / "baseline-probe" / "baseline-schematic.json"
    q1_path = task_root / "01_find_component.json"
    q2_path = task_root / "02_get_attribute.json"

    if is_plan_stage:
        if q1 is None:
            if not q1_path.is_file():
                raise BoardGuardError("MISSING_PREREQUISITE", "生成计划前必须先执行 find-component 查询器件")
            q1 = _read_json_dict(q1_path, error_code="INVALID_QUERY_EVIDENCE", role_label="器件查找记录", exit_code=2)
        if q2 is None:
            if not q2_path.is_file():
                raise BoardGuardError("MISSING_PREREQUISITE", "生成计划前必须先执行 get-attribute 查询目标属性与当前值")
            q2 = _read_json_dict(q2_path, error_code="INVALID_QUERY_EVIDENCE", role_label="属性查询记录", exit_code=2)
    else:
        if q1 is None and q1_path.is_file():
            q1 = _read_json_dict(q1_path, error_code="EMPTY_VALUE_EVIDENCE_INVALID", role_label="器件查找记录", exit_code=2)
        # 在 confirm/execute 阶段，先从真实工程读取批准目标的源属性，以决定是否强制需要 02 与原生证据。
        live_target_comp = find_component(live_info["project_path"], target_ref)
        if live_target_comp["component_id"] != target_comp_id:
            raise BoardGuardError(
                "EMPTY_VALUE_EVIDENCE_INVALID",
                f"批准目标器件 {target_ref} 的内部编号（{target_comp_id}）与工程实际器件编号（{live_target_comp['component_id']}）不一致，"
                "本次尚未写入，请重新生成修改计划。",
                exit_code=2,
            )
        live_target_source = get_component_attribute(live_info["project_path"], target_comp_id, target_field, probe=None)
        if (
            live_target_source["attribute_id"] != target_attr_id
            or list(live_target_source["attribute_key"]) != target_attr_key
            or live_target_source["designator"] != target_ref
        ):
            raise BoardGuardError(
                "EMPTY_VALUE_EVIDENCE_INVALID",
                f"批准目标器件 {target_ref} 的属性编号与工程实际属性记录不一致，本次尚未写入，请重新生成修改计划。",
                details={
                    "approved_attribute_id": target_attr_id,
                    "live_attribute_id": live_target_source["attribute_id"],
                },
                exit_code=2,
            )
        if live_target_source["source_has_value_key"] is not True:
            raise BoardGuardError(
                "MISSING_ATTRIBUTE_VALUE_KEY",
                f"器件 {target_ref} 的 {target_field} 源属性记录缺少 value 键，不支持执行写入，本次尚未写入。",
                exit_code=2,
            )
        must_check_q2 = (
            q2 is not None
            or q2_path.is_file()
            or live_target_source["source_value"] in (None, "")
            or approved_target.get("current_value") == ""
            or approved_target.get("value_source") == "easyeda_native_and_source"
            or "native_probe_sha256" in approved_target
            or probe_file.is_file()
        )
        if not must_check_q2:
            # 兼容仅含 03/04 且源码明确非空的历史非空计划：仍须确认批准原值与真实工程一致。
            if approved_target.get("current_value") != live_target_source["source_value"]:
                raise BoardGuardError(
                    "QUERY_VALUE_CONFLICT",
                    f"器件 {target_ref} 的计划原值与工程实际原值不一致，本次尚未写入，请重新生成修改计划。",
                    exit_code=2,
                )
            return live_target_source
        if q2 is None:
            q2 = _read_json_dict(
                q2_path,
                error_code="EMPTY_VALUE_EVIDENCE_INVALID",
                role_label=f"器件 {target_ref} 的属性查询记录",
                exit_code=2,
            )

    # 4. 在任何字典下标或分支判断之前，校验 q2 与 q1 的全部必要字段及类型。
    if "field" not in q2:
        raise BoardGuardError(
            evidence_error_code,
            f"{stage_label}失败：属性查询记录缺少必要字段（field），当前无法确认修改对象，本次尚未写入，请重新读取工程。",
            details={"missing_field": "field"},
            exit_code=2,
        )
    q2_field = q2.get("field")
    if not isinstance(q2_field, str) or q2_field != expected_field:
        raise BoardGuardError(
            "UNSUPPORTED_WRITE_FIELD",
            f"操作 {operation} 仅允许修改 {expected_field} 字段，当前查询字段为 {q2_field}",
            details={"operation": operation, "expected_field": expected_field, "actual_field": q2_field},
        )

    if q1 is not None:
        q1_comp_id = q1.get("component_id")
        q2_comp_id_raw = q2.get("component_id")
        if (
            isinstance(q1_comp_id, str)
            and q1_comp_id.strip()
            and isinstance(q2_comp_id_raw, str)
            and q2_comp_id_raw.strip()
            and q1_comp_id != q2_comp_id_raw
        ):
            raise BoardGuardError(
                "QUERY_CHAIN_MISMATCH" if is_plan_stage else "EMPTY_VALUE_EVIDENCE_INVALID",
                "第二次属性查询的 component_id 与第一次器件查找结果不一致",
                details={"find_component_id": q1_comp_id, "get_attribute_component_id": q2_comp_id_raw},
                exit_code=2 if not is_plan_stage else 1,
            )

    q2_ref_hint = q2.get("designator") if isinstance(q2.get("designator"), str) and q2.get("designator").strip() else None
    q2_ref = _require_record_str(q2, "designator", role_label="属性查询记录", stage_label=stage_label, error_code=evidence_error_code)
    q2_comp_id = _require_record_str(
        q2, "component_id", role_label="属性查询记录", stage_label=stage_label, error_code=evidence_error_code, designator=q2_ref
    )
    q2_sheet = _require_record_str(
        q2, "sheet_uuid", role_label="属性查询记录", stage_label=stage_label, error_code=evidence_error_code, designator=q2_ref
    )
    q2_sch = _require_record_str(
        q2, "schematic_path", role_label="属性查询记录", stage_label=stage_label, error_code=evidence_error_code, designator=q2_ref
    )
    q2_index = _require_record_str(
        q2, "index_path", role_label="属性查询记录", stage_label=stage_label, error_code=evidence_error_code, designator=q2_ref
    )
    q2_proj = _require_record_str(
        q2, "project_path", role_label="属性查询记录", stage_label=stage_label, error_code=evidence_error_code, designator=q2_ref
    )
    q2_attr_id, q2_attr_key = _validate_record_attribute_identity(
        q2, role_label="属性查询记录", stage_label=stage_label, error_code=evidence_error_code, designator=q2_ref
    )
    if "current_value" not in q2:
        raise BoardGuardError(
            evidence_error_code,
            f"{stage_label}失败：器件 {q2_ref} 的属性查询记录缺少当前说明值（current_value），本次尚未写入，请重新读取工程。",
            details={"missing_field": "current_value", "designator": q2_ref},
            exit_code=2,
        )

    # 校验 q1 的必要字段与 q2 / live_info 一致。
    if q1 is not None:
        q1_ref = _require_record_str(q1, "designator", role_label="器件查找记录", stage_label=stage_label, error_code=evidence_error_code)
        q1_comp_id = _require_record_str(
            q1, "component_id", role_label="器件查找记录", stage_label=stage_label, error_code=evidence_error_code, designator=q1_ref
        )
        q1_sheet = _require_record_str(
            q1, "sheet_uuid", role_label="器件查找记录", stage_label=stage_label, error_code=evidence_error_code, designator=q1_ref
        )
        q1_sch = _require_record_str(
            q1, "schematic_path", role_label="器件查找记录", stage_label=stage_label, error_code=evidence_error_code, designator=q1_ref
        )
        q1_index = _require_record_str(
            q1, "index_path", role_label="器件查找记录", stage_label=stage_label, error_code=evidence_error_code, designator=q1_ref
        )
        q1_proj = _require_record_str(
            q1, "project_path", role_label="器件查找记录", stage_label=stage_label, error_code=evidence_error_code, designator=q1_ref
        )
        if q1_comp_id != q2_comp_id:
            raise BoardGuardError(
                "QUERY_CHAIN_MISMATCH" if is_plan_stage else "EMPTY_VALUE_EVIDENCE_INVALID",
                "第二次属性查询的 component_id 与第一次器件查找结果不一致",
                details={"find_component_id": q1_comp_id, "get_attribute_component_id": q2_comp_id},
                exit_code=2 if not is_plan_stage else 1,
            )
        if (
            q1_ref != q2_ref
            or q1_sheet != live_info["sheet_uuid"]
            or _norm_rel_path(q1_sch) != live_info["schematic_path"]
            or _norm_rel_path(q1_index) != live_info["index_path"]
            or not _same_path(q1_proj, live_info["project_path"])
        ):
            raise BoardGuardError(
                "QUERY_IDENTITY_MISMATCH" if is_plan_stage else "EMPTY_VALUE_EVIDENCE_INVALID",
                f"{stage_label}失败：器件查找记录（{q1_ref}）与属性查询记录或当前工程信息不一致，本次尚未写入，请重新读取工程并生成修改计划。",
                details={"find_designator": q1_ref, "attr_designator": q2_ref},
                exit_code=2,
            )

    # 校验 q2 的工程路径、索引路径、原理图路径、页面 UUID 与当前实际工程一致。
    proj_mismatches = []
    if not _same_path(q2_proj, live_info["project_path"]):
        proj_mismatches.append("project_path")
    if _norm_rel_path(q2_index) != live_info["index_path"]:
        proj_mismatches.append("index_path")
    if _norm_rel_path(q2_sch) != live_info["schematic_path"]:
        proj_mismatches.append("schematic_path")
    if q2_sheet != live_info["sheet_uuid"]:
        proj_mismatches.append("sheet_uuid")
    if proj_mismatches:
        if "sheet_uuid" in proj_mismatches:
            msg = (
                f"属性查询记录来自其他原理图页面（期望页面 {live_info['sheet_uuid']}，记录页面 {q2_sheet}），"
                "为避免修改错误的器件，本次尚未写入，请重新读取工程并生成修改计划。"
            )
        else:
            msg = (
                f"{stage_label}失败：器件 {q2_ref} 的属性查询记录与当前工程信息不一致（差异项: {', '.join(proj_mismatches)}），"
                "本次尚未写入，请重新读取工程并生成修改计划。"
            )
        raise BoardGuardError(
            "QUERY_IDENTITY_MISMATCH" if is_plan_stage else "EMPTY_VALUE_EVIDENCE_INVALID",
            msg,
            details={"mismatched_fields": proj_mismatches, "designator": q2_ref},
            exit_code=2,
        )

    # 校验 q2 与批准目标（confirm / execute 阶段）逐项一致。
    if approved_target is not None:
        target_mismatches = []
        if q2_ref != target_ref:
            target_mismatches.append("designator")
        if q2_comp_id != target_comp_id:
            target_mismatches.append("component_id")
        if q2_attr_id != target_attr_id:
            target_mismatches.append("attribute_id")
        if q2_attr_key != target_attr_key:
            target_mismatches.append("attribute_key")
        if q2_field != target_field:
            target_mismatches.append("field")
        if q2_sheet != target_sheet:
            target_mismatches.append("sheet_uuid")
        if _norm_rel_path(q2_sch) != _norm_rel_path(target_sch):
            target_mismatches.append("schematic_path")
        if target_mismatches:
            raise BoardGuardError(
                "EMPTY_VALUE_EVIDENCE_INVALID",
                f"无法确认 {target_ref} 的原始说明。属性查询记录与批准目标不一致（差异项: {', '.join(target_mismatches)}），"
                "本次尚未写入，请重新生成修改计划。",
                details={"mismatched_fields": target_mismatches, "designator": target_ref},
                exit_code=2,
            )

    # 5. 从当前实际工程重新解析器件与属性，核对全部对象身份（防位号/器件ID/属性ID/属性键同时造假或跨件挪用）。
    live_comp = find_component(live_info["project_path"], q2_ref)
    if live_comp["component_id"] != q2_comp_id:
        raise BoardGuardError(
            "QUERY_IDENTITY_MISMATCH" if is_plan_stage else "EMPTY_VALUE_EVIDENCE_INVALID",
            f"{stage_label}失败：器件 {q2_ref} 的查询编号（{q2_comp_id}）与工程实际器件编号（{live_comp['component_id']}）不一致，"
            "本次尚未写入，请重新读取工程并生成修改计划。",
            details={"designator": q2_ref, "recorded_component_id": q2_comp_id, "live_component_id": live_comp["component_id"]},
            exit_code=2,
        )
    live_source_attr = get_component_attribute(live_info["project_path"], q2_comp_id, q2_field, probe=None)
    if (
        live_source_attr["designator"] != q2_ref
        or live_source_attr["attribute_id"] != q2_attr_id
        or list(live_source_attr["attribute_key"]) != q2_attr_key
    ):
        raise BoardGuardError(
            "QUERY_IDENTITY_MISMATCH" if is_plan_stage else "EMPTY_VALUE_EVIDENCE_INVALID",
            f"{stage_label}失败：器件 {q2_ref} 的属性查询记录与工程实际属性记录不一致，本次尚未写入，请重新读取工程并生成修改计划。",
            details={
                "designator": q2_ref,
                "recorded_attribute_id": q2_attr_id,
                "recorded_attribute_key": q2_attr_key,
                "live_attribute_id": live_source_attr["attribute_id"],
                "live_attribute_key": live_source_attr["attribute_key"],
            },
            exit_code=2,
        )
    if live_source_attr["source_has_value_key"] is not True:
        raise BoardGuardError(
            "MISSING_ATTRIBUTE_VALUE_KEY",
            f"器件 {q2_ref} 的 {q2_field} 源属性记录缺少 value 键，不支持生成可执行修改计划，本次尚未写入，请先检查工程属性结构。",
            details={"designator": q2_ref, "field": q2_field, "source_has_value_key": False},
        )

    # 校验基线清单指纹（若查询记录中携带 baseline_manifest_sha256 则必须为有效字符串且匹配当前工程基线）。
    current_manifest_sha = canonical_sha256(current_manifest)
    if "baseline_manifest_sha256" in q2 and (
        not isinstance(q2.get("baseline_manifest_sha256"), str)
        or q2.get("baseline_manifest_sha256") != current_manifest_sha
    ):
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            f"无法确认 {q2_ref} 的原始说明。属性查询记录与当前原工程基线指纹不一致，本次尚未写入，请重新生成修改计划。",
            details={
                "expected_manifest_sha256": current_manifest_sha,
                "actual_manifest_sha256": q2.get("baseline_manifest_sha256"),
            },
            exit_code=2,
        )

    # 6. 依据真实工程源状态与证据存在性决定是否必须校验原生读回，绝不以未经校验的 current_value 绕过核验。
    requires_native_probe = (
        live_source_attr["source_value"] in (None, "")
        or q2.get("value_source") == "easyeda_native_and_source"
        or "native_probe_sha256" in q2
        or "native_probe_file" in q2
        or (approved_target is not None and (
            approved_target.get("current_value") == ""
            or approved_target.get("value_source") == "easyeda_native_and_source"
            or "native_probe_sha256" in approved_target
        ))
        or probe_file.is_file()
    )

    if requires_native_probe:
        if not probe_file.is_file():
            # 区分「确实未走原生查询（仅源码读取）」与「本应存在但缺失的原生证据」。
            if (
                is_plan_stage
                and q2.get("value_source") != "easyeda_native_and_source"
                and "native_probe_sha256" not in q2
                and "native_probe_file" not in q2
            ):
                if live_source_attr["source_value"] is None and q2.get("current_value") is None:
                    raise BoardGuardError(
                        "NULL_CURRENT_VALUE",
                        f"器件 {q2_ref} 的 {q2_field} 当前值为空对象（None/null），不能当作已证实的空字符串执行首次填写",
                        details={"current_value": None, "source_value": None},
                    )
                if live_source_attr["source_value"] == "" and q2.get("current_value") == "":
                    raise BoardGuardError(
                        "MISSING_NATIVE_EMPTY_EVIDENCE",
                        f"器件 {q2_ref} 的 {q2_field} 缺少嘉立创原生读回核对证据，禁止仅凭源文件执行首次填写",
                        details={"value_source": q2.get("value_source"), "current_value": ""},
                        exit_code=2,
                    )
                raise BoardGuardError(
                    "QUERY_VALUE_CONFLICT",
                    f"器件 {q2_ref} 的属性查询记录与工程实际源值不一致且缺少嘉立创原生读取记录，本次尚未写入，请重新读取工程并生成修改计划。",
                    details={"source_value": live_source_attr["source_value"], "current_value": q2.get("current_value")},
                    exit_code=2,
                )
            raise BoardGuardError(
                "EMPTY_VALUE_EVIDENCE_INVALID",
                f"无法确认 {q2_ref} 的原始说明。嘉立创读取记录缺失，本次尚未写入，请重新生成修改计划。",
                details={"probe_file": str(probe_file), "designator": q2_ref, "field": q2_field},
                exit_code=2,
            )

        # 先校验原生响应文件的完整协议、文档类型、页面 UUID、网表结构与目标字段，再重算真实属性状态。
        probe_payload, _, _ = validate_schematic_probe_file(
            probe_file,
            expected_sheet_uuid=live_info["sheet_uuid"],
            designator=q2_ref,
            field=q2_field,
        )
        live_attr = get_component_attribute(live_info["project_path"], q2_comp_id, q2_field, probe=probe_payload)

        # 核对新版任务绑定的原生证据路径与字节指纹，防止删除或替换证据文件。
        _verify_native_probe_bindings(q2, probe_file, q2_ref=q2_ref, approved_target=approved_target)
    else:
        live_attr = live_source_attr

    # 7. 将 02_get_attribute.json 中辅助标志与值字段与实时可信状态逐项比对（禁止静默纠正冲突值）。
    value_mismatches = []
    if "value_source" not in q2 or q2.get("value_source") != live_attr["value_source"]:
        value_mismatches.append("value_source")
    aux_mismatches, _ = _verify_auxiliary_flags(
        q2,
        live_attr,
        requires_native_probe=requires_native_probe,
        approved_target=approved_target,
    )
    value_mismatches.extend(aux_mismatches)
    if (
        "source_value" not in q2
        or q2.get("source_value") != live_attr["source_value"]
        or type(q2.get("source_value")) is not type(live_attr["source_value"])
    ):
        value_mismatches.append("source_value")
    if requires_native_probe:
        if (
            "native_value" not in q2
            or q2.get("native_value") != live_attr["native_value"]
            or type(q2.get("native_value")) is not type(live_attr["native_value"])
        ):
            value_mismatches.append("native_value")
    elif "native_value" in q2 and q2.get("native_value") is not None:
        value_mismatches.append("native_value")
    if q2.get("current_value") != live_attr["current_value"] or type(q2.get("current_value")) is not type(live_attr["current_value"]):
        value_mismatches.append("current_value")

    if value_mismatches:
        conflict_code = "EMPTY_VALUE_EVIDENCE_INVALID" if (live_attr["current_value"] == "" or not is_plan_stage) else "QUERY_VALUE_CONFLICT"
        raise BoardGuardError(
            conflict_code,
            f"无法确认 {q2_ref} 的原始说明。属性查询记录与工程及嘉立创实际读回存在冲突（差异项: {', '.join(value_mismatches)}），"
            "本次尚未写入，请重新读取工程并生成修改计划。",
            details={
                "designator": q2_ref,
                "mismatched_fields": value_mismatches,
                "live_source_value": live_attr["source_value"],
                "live_native_value": live_attr["native_value"],
                "live_current_value": live_attr["current_value"],
                "recorded_current_value": q2.get("current_value"),
            },
            exit_code=2,
        )

    # 首次填写时，进一步确保基线指纹字段必然存在且已绑定，且批准目标（若有）的原值与可信真实原值一致。
    if live_attr["current_value"] == "" and q2.get("baseline_manifest_sha256") != current_manifest_sha:
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            f"无法确认 {q2_ref} 的原始说明。属性查询记录缺少或未匹配当前原工程基线指纹，本次尚未写入，请重新生成修改计划。",
            exit_code=2,
        )
    if approved_target is not None:
        if approved_target.get("current_value") != live_attr["current_value"] or type(approved_target.get("current_value")) is not type(live_attr["current_value"]):
            raise BoardGuardError(
                "EMPTY_VALUE_EVIDENCE_INVALID" if live_attr["current_value"] == "" else "QUERY_VALUE_CONFLICT",
                f"无法确认 {q2_ref} 的原始说明。已批准计划中的原值与当前工程实际原值不一致，本次尚未写入，请重新生成修改计划。",
                details={"approved_current_value": approved_target.get("current_value"), "live_current_value": live_attr["current_value"]},
                exit_code=2,
            )
    return live_attr


def _assert_original_unchanged(task):
    current = compute_manifest(task["project_path"])
    if current != task["original_hashes_before"]:
        raise BoardGuardError(
            "BASELINE_CHANGED",
            "原工程文件内容相对任务初始化时已发生变化，请使用新任务重新读取工程",
        )
    return current


def init_task(project_path, user_task, model_id=None, task_dir=None, cli=None):
    """初始化一次独立任务目录，锁存原工程路径、用户原始要求和原件文件指纹。"""
    if not isinstance(user_task, str) or not user_task.strip():
        raise BoardGuardError("INVALID_USER_TASK", "必须提供非空的原始用户任务描述")

    info = inspect_project(project_path)
    project_root = Path(info["project_path"])
    original_hashes = compute_manifest(project_root)

    if task_dir is not None:
        target_dir = Path(task_dir).resolve()
    else:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        target_dir = (DEFAULT_ARCHIVE_ROOT / f"A阶段任务-{stamp}").resolve()

    if target_dir.is_relative_to(project_root):
        raise BoardGuardError("INVALID_TASK_DIR", "任务证据目录必须位于原工程目录之外", exit_code=2)
    if (target_dir / "00_task.json").exists():
        raise BoardGuardError("TASK_ALREADY_EXISTS", f"任务目录已初始化: {target_dir}", exit_code=2)
    target_dir.mkdir(parents=True, exist_ok=True)

    task = {
        "task_version": 1,
        "created_at": _utc_now(),
        "model_id": (model_id or "unspecified").strip(),
        "user_task": user_task.strip(),
        "project_path": str(project_root),
        "project_info": info,
        "cli": cli,
        "original_hashes_before": original_hashes,
    }
    write_json(target_dir / "00_task.json", task)
    _append_tool_call(
        target_dir,
        step="init-task",
        arguments={"project": str(project_root), "user_task": task["user_task"], "model_id": task["model_id"]},
        ok=True,
        output_artifact="00_task.json",
        summary={"file_count": len(original_hashes), "sheet_uuid": info["sheet_uuid"]},
    )
    return {
        "ok": True,
        "task_dir": str(target_dir),
        "project_path": str(project_root),
        "project_info": info,
        "model_id": task["model_id"],
        "user_task": task["user_task"],
        "original_file_count": len(original_hashes),
        "artifact": "00_task.json",
    }


def find_component_step(task_dir, designator):
    """步骤 1（只读查询）：按位号查找原理图器件并留存工具调用记录。"""
    task_root, task = _load_task(task_dir)
    args_record = {"designator": designator}
    _invalidate_executable_plan_artifacts(task_root, reason="re_find_component")
    try:
        _assert_original_unchanged(task)
        result = find_component(task["project_path"], designator)
    except BoardGuardError as exc:
        _append_tool_call(task_root, "find-component", args_record, ok=False, error=exc.to_dict())
        raise
    write_json(task_root / "01_find_component.json", result)
    _append_tool_call(
        task_root,
        step="find-component",
        arguments=args_record,
        ok=True,
        output_artifact="01_find_component.json",
        summary={
            "designator": result["designator"],
            "component_id": result["component_id"],
            "sheet_uuid": result["sheet_uuid"],
        },
    )
    return {
        "ok": True,
        "task_dir": str(task_root),
        "result": result,
        "artifact": "01_find_component.json",
    }


def get_attribute_step(task_dir, component_id, field, cli=None, use_eda_probe=True):
    """步骤 2（只读查询）：根据器件 ID 查询目标属性和当前值，并与嘉立创原生网表核对。"""
    task_root, task = _load_task(task_dir)
    args_record = {"component_id": component_id, "field": field, "use_eda_probe": use_eda_probe}
    _invalidate_executable_plan_artifacts(task_root, reason="re_get_attribute")
    q1_path = task_root / "01_find_component.json"
    try:
        if not q1_path.is_file():
            raise BoardGuardError(
                "MISSING_PREREQUISITE",
                "查询属性前必须先在当前任务中完成 find-component 器件查找",
            )
        q1 = _read_json_dict(
            q1_path,
            error_code="MISSING_PREREQUISITE",
            role_label="器件查找记录",
            exit_code=2,
        )
        expected_component_id = q1.get("component_id")
        if not isinstance(expected_component_id, str) or not expected_component_id.strip():
            raise BoardGuardError(
                "MISSING_PREREQUISITE",
                "当前任务的 find-component 结果缺少有效 component_id，请重新查找器件",
            )
        requested_component_id = component_id.strip() if isinstance(component_id, str) else ""
        if requested_component_id != expected_component_id:
            raise BoardGuardError(
                "QUERY_CHAIN_MISMATCH",
                f"传入的 component_id（{requested_component_id or component_id}）与最近一次 find-component 返回的器件 ID（{expected_component_id}）不一致",
                details={
                    "find_component_id": expected_component_id,
                    "find_designator": q1.get("designator"),
                    "requested_component_id": requested_component_id or component_id,
                },
            )
        current_manifest = _assert_original_unchanged(task)
        # 先在源码快速校验器件 ID 与字段存在性，缺件或缺字段立即返回明确原因。
        source_result = get_component_attribute(task["project_path"], requested_component_id, field, probe=None)
        if use_eda_probe:
            probe_dir = task_root / "evidence" / "baseline-probe"
            probe_file = probe_dir / "baseline-schematic.json"
            probe = None
            if probe_file.is_file():
                try:
                    probe, _, _ = validate_schematic_probe_file(
                        probe_file,
                        expected_sheet_uuid=source_result["sheet_uuid"],
                    )
                except BoardGuardError:
                    # 已有缓存损坏、失败或来自错误页面：清理失效缓存后重新向嘉立创获取有效原生数据。
                    probe_file.unlink(missing_ok=True)
                    probe_file.with_suffix(".exit.txt").unlink(missing_ok=True)
                    probe = None
            if probe is None:
                resolved_cli = resolve_cli(cli or task.get("cli"))
                try:
                    probe = read_schematic_probe(resolved_cli, task["project_path"], probe_dir, label="baseline")
                except BoardGuardError:
                    raise
                except Exception as exc:
                    raise BoardGuardError(
                        "EDA_READ_FAILED",
                        f"重新调用嘉立创读取原理图失败：{exc}",
                        details={"project_path": task["project_path"]},
                        exit_code=2,
                    ) from exc
                validate_schematic_probe_payload(
                    probe,
                    expected_sheet_uuid=source_result["sheet_uuid"],
                )
                if not probe_file.is_file():
                    probe_dir.mkdir(parents=True, exist_ok=True)
                    write_json(probe_file, {"ok": True, "value": probe})
                probe, _, _ = validate_schematic_probe_file(
                    probe_file,
                    expected_sheet_uuid=source_result["sheet_uuid"],
                )
            native_probe_sha256 = sha256(probe_file.read_bytes()).hexdigest()
            result = get_component_attribute(task["project_path"], requested_component_id, field, probe=probe)
            result = {
                **result,
                "native_probe_file": BASELINE_PROBE_RELATIVE_PATH,
                "native_probe_sha256": native_probe_sha256,
            }
        else:
            result = source_result
        result = {**result, "baseline_manifest_sha256": canonical_sha256(current_manifest)}
    except BoardGuardError as exc:
        _append_tool_call(task_root, "get-attribute", args_record, ok=False, error=exc.to_dict())
        raise
    write_json(task_root / "02_get_attribute.json", result)
    _append_tool_call(
        task_root,
        step="get-attribute",
        arguments=args_record,
        ok=True,
        output_artifact="02_get_attribute.json",
        summary={
            "designator": result["designator"],
            "component_id": result["component_id"],
            "field": result["field"],
            "attribute_id": result["attribute_id"],
            "current_value": result["current_value"],
            "value_source": result["value_source"],
            "writable_by_whitelist": result["writable_by_whitelist"],
        },
    )
    return {
        "ok": True,
        "task_dir": str(task_root),
        "result": result,
        "artifact": "02_get_attribute.json",
    }


def create_plan_step(task_dir, new_value=None, operation="update_schematic_description", *, append_text=None):
    """步骤 3：根据两次只读查询结果生成结构化修改计划，等待用户确认。

    传入 `new_value` 表示替换整条说明；仅限关键字传入 `append_text` 表示由本地在原值末尾原样拼接。
    """
    task_root, task = _load_task(task_dir)
    args_record = {"operation": operation}
    if new_value is not None:
        args_record["new_value"] = new_value
    if append_text is not None:
        args_record["append_text"] = append_text
    if (task_root / "05_execution.json").is_file():
        raise BoardGuardError("ALREADY_EXECUTED", "该任务已执行写入，请初始化新任务重新规划")

    # 重新规划前立即归档旧的可执行计划/确认/契约，避免本次规划失败后残留旧可执行状态。
    _invalidate_executable_plan_artifacts(task_root, reason="re_create_plan")

    q1_path = task_root / "01_find_component.json"
    q2_path = task_root / "02_get_attribute.json"
    try:
        if not q1_path.is_file():
            raise BoardGuardError("MISSING_PREREQUISITE", "生成计划前必须先执行 find-component 查询器件")
        if not q2_path.is_file():
            raise BoardGuardError("MISSING_PREREQUISITE", "生成计划前必须先执行 get-attribute 查询目标属性与当前值")
        baseline_manifest = _assert_original_unchanged(task)
        q1 = _read_json_dict(q1_path, error_code="INVALID_QUERY_EVIDENCE", role_label="器件查找记录", exit_code=2)
        q2 = _read_json_dict(q2_path, error_code="INVALID_QUERY_EVIDENCE", role_label="属性查询记录", exit_code=2)
        # 在构建计划和选择分支前，先基于真实工程与有效原生证据复核对象身份、必要字段及真实原值。
        _verify_task_attribute_evidence(
            task_root,
            task,
            baseline_manifest,
            stage="plan",
            operation=operation,
            q1=q1,
            q2=q2,
        )
        plan = build_plan(
            user_task=task["user_task"],
            baseline_manifest=baseline_manifest,
            query1_result=q1,
            query2_result=q2,
            new_value=new_value,
            operation=operation,
            append_text=append_text,
        )
    except BoardGuardError as exc:
        _append_tool_call(task_root, "create-plan", args_record, ok=False, error=exc.to_dict())
        raise

    write_json(task_root / "03_plan.json", plan)
    call_summary = {
        "plan_sha256": plan["plan_sha256"],
        "designator": plan["target"]["designator"],
        "field": plan["target"]["field"],
        "edit_mode": plan["target"]["edit_mode"],
        "current_value": plan["target"]["current_value"],
        "new_value": plan["target"]["new_value"],
    }
    if "append_text" in plan["target"]:
        call_summary["append_text"] = plan["target"]["append_text"]
    _append_tool_call(
        task_root,
        step="create-plan",
        arguments=args_record,
        ok=True,
        output_artifact="03_plan.json",
        summary=call_summary,
    )
    return {
        "ok": True,
        "task_dir": str(task_root),
        "plan": plan,
        "artifact": "03_plan.json",
    }


def confirm_plan_step(task_dir, confirmed_by, note="", expected_plan_sha256=None):
    """步骤 4：记录用户确认并冻结独立验收契约。"""
    task_root, task = _load_task(task_dir)
    args_record = {
        "confirmed_by": confirmed_by,
        "note": note,
        "expected_plan_sha256": expected_plan_sha256,
    }
    if (task_root / "05_execution.json").is_file():
        raise BoardGuardError("ALREADY_EXECUTED", "该任务已执行写入，不可再次修改确认记录")

    plan_path = task_root / "03_plan.json"
    try:
        if not plan_path.is_file():
            raise BoardGuardError("MISSING_PLAN", "尚未生成修改计划（缺少 03_plan.json）")
        plan = _read_json_dict(plan_path, error_code="PLAN_TAMPERED", role_label="修改计划文件", exit_code=2)
        current_manifest = compute_manifest(task["project_path"])
        contract, confirmation = freeze_contract(
            plan=plan,
            current_baseline_manifest=current_manifest,
            confirmed_by=confirmed_by,
            note=note,
            expected_plan_sha256=expected_plan_sha256,
        )
        _verify_task_attribute_evidence(
            task_root,
            task,
            current_manifest,
            stage="confirm",
            operation=plan["operation"],
            approved_target=plan["target"],
        )
    except BoardGuardError as exc:
        _append_tool_call(task_root, "confirm-plan", args_record, ok=False, error=exc.to_dict())
        raise

    write_json(task_root / "04_contract.json", contract)
    write_json(task_root / "04_confirmation.json", confirmation)
    _append_tool_call(
        task_root,
        step="confirm-plan",
        arguments=args_record,
        ok=True,
        output_artifact="04_confirmation.json",
        summary={
            "plan_sha256": confirmation["plan_sha256"],
            "contract_sha256": confirmation["contract_sha256"],
            "confirmed_by": confirmation["confirmed_by"],
        },
    )
    return {
        "ok": True,
        "task_dir": str(task_root),
        "confirmation": confirmation,
        "contract": contract,
        "artifacts": ["04_contract.json", "04_confirmation.json"],
    }


def execute_and_verify_step(task_dir, cli=None):
    """步骤 5：执行前核对基线与契约，在独立副本执行白名单写入，随后调用独立验收器重开复验。"""
    task_root, task = _load_task(task_dir)
    args_record = {"cli": cli}
    if (task_root / "05_execution.json").is_file():
        raise BoardGuardError("ALREADY_EXECUTED", "该任务已执行过写入与验收；如需重试，请初始化新任务")

    plan_path = task_root / "03_plan.json"
    confirm_path = task_root / "04_confirmation.json"
    contract_path = task_root / "04_contract.json"
    try:
        if not plan_path.is_file():
            raise BoardGuardError("MISSING_PLAN", "缺少修改计划 03_plan.json")
        if not confirm_path.is_file() or not contract_path.is_file():
            raise BoardGuardError("PLAN_NOT_CONFIRMED", "计划尚未确认并冻结，请先执行 confirm-plan")
        plan = _read_json_dict(plan_path, error_code="PLAN_TAMPERED", role_label="修改计划文件", exit_code=2)
        confirmation = _read_json_dict(confirm_path, error_code="CONFIRMATION_MISMATCH", role_label="用户确认记录", exit_code=2)
        contract = _read_json_dict(contract_path, error_code="CONTRACT_TAMPERED", role_label="冻结验收契约", exit_code=2)
        if plan.get("project_path") != task["project_path"]:
            raise BoardGuardError(
                "PLAN_TAMPERED",
                "计划中的工程路径与任务记录的原工程路径不一致",
                details={"task_project_path": task["project_path"], "plan_project_path": plan.get("project_path")},
            )
        current_manifest = compute_manifest(task["project_path"])
        _, verified_contract_sha = verify_frozen_contract(plan, confirmation, contract, current_manifest)
        approved_operation = plan["operation"]
        approved_target = plan["target"]
        _verify_task_attribute_evidence(
            task_root,
            task,
            current_manifest,
            stage="execute",
            operation=approved_operation,
            approved_target=approved_target,
        )
        resolved_cli = resolve_cli(cli or task.get("cli"))
    except BoardGuardError as exc:
        _append_tool_call(task_root, "execute-and-verify", args_record, ok=False, error=exc.to_dict())
        raise

    project_root = Path(task["project_path"])
    write_evidence_dir = task_root / "05_native_write_evidence"
    baseline_snapshot = task_root / "05_baseline_snapshot"
    candidate_copy = task_root / "05_candidate_copy"
    verification_dir = task_root / "06_verification"

    try:
        doctor_info = query_doctor(resolved_cli, write_evidence_dir)
        shutil.copytree(project_root, baseline_snapshot)
        shutil.copytree(project_root, candidate_copy)
        if compute_manifest(baseline_snapshot) != current_manifest or compute_manifest(candidate_copy) != current_manifest:
            raise BoardGuardError("COPY_INTEGRITY_ERROR", "创建基线快照或独立副本后文件指纹不一致", exit_code=2)

        native_write = execute_whitelisted_edit(
            cli=resolved_cli,
            candidate_copy=candidate_copy,
            operation=approved_operation,
            target=approved_target,
            evidence_dir=write_evidence_dir,
        )
        execution_record = {
            "executed_at": _utc_now(),
            "cli": resolved_cli,
            "eda_doctor": doctor_info,
            "operation": approved_operation,
            "baseline_snapshot": str(baseline_snapshot),
            "candidate_copy": str(candidate_copy),
            "native_write": native_write,
        }
        write_json(task_root / "05_execution.json", execution_record)

        verifier_exit_code, verification_report, verification_report_path = run_independent_verifier(
            cli=resolved_cli,
            baseline_dir=baseline_snapshot,
            candidate_dir=candidate_copy,
            contract_path=contract_path,
            output_dir=verification_dir,
        )
    except BoardGuardError as exc:
        _append_tool_call(task_root, "execute-and-verify", args_record, ok=False, error=exc.to_dict())
        raise

    original_hashes_after = compute_manifest(project_root)
    original_preserved = original_hashes_after == task["original_hashes_before"]
    candidate_hashes = compute_manifest(candidate_copy)
    candidate_matches_verified_report = candidate_hashes == verification_report.get("candidate_files")

    verdict = verification_report.get("status", "UNKNOWN")
    if verdict == "PASS" and verifier_exit_code == 0 and original_preserved and candidate_matches_verified_report:
        overall_status = "PASS"
    elif verdict == "FAIL" or not original_preserved or not candidate_matches_verified_report:
        overall_status = "FAIL"
    else:
        overall_status = "UNKNOWN"

    _append_tool_call(
        task_root,
        step="execute-and-verify",
        arguments={"cli": resolved_cli, "operation": approved_operation},
        ok=(overall_status == "PASS"),
        output_artifact="07_audit_summary.json",
        summary={
            "overall_status": overall_status,
            "verification_status": verdict,
            "verifier_exit_code": verifier_exit_code,
            "original_preserved": original_preserved,
            "candidate_matches_verified_report": candidate_matches_verified_report,
        },
    )

    audit_summary = {
        "overall_status": overall_status,
        "completed_at": _utc_now(),
        "model_id": task["model_id"],
        "user_task": task["user_task"],
        "project_path": task["project_path"],
        "task_dir": str(task_root),
        "eda_cli": resolved_cli,
        "eda_doctor": doctor_info,
        "tool_calls": read_json(task_root / "tool_calls.json"),
        "query_1_find_component": read_json(task_root / "01_find_component.json"),
        "query_2_get_attribute": read_json(task_root / "02_get_attribute.json"),
        "plan": plan,
        "confirmation": confirmation,
        "frozen_contract": contract,
        "contract_sha256": verified_contract_sha,
        "native_write": native_write,
        "verification": {
            "status": verdict,
            "exit_code": verifier_exit_code,
            "report_path": str(verification_report_path),
            "findings": verification_report.get("findings"),
            "target": verification_report.get("target"),
            "native_changes": verification_report.get("native_changes"),
            "unapproved_native_changes": verification_report.get("unapproved_native_changes"),
            "changed_files": verification_report.get("changed_files"),
            "changed_protected_files": verification_report.get("changed_protected_files"),
            "target_save_metadata": verification_report.get("target_save_metadata"),
            "new_schematic_drc_issues": verification_report.get("new_schematic_drc_issues"),
            "inputs_preserved": verification_report.get("inputs_preserved"),
        },
        "original_hashes_before": task["original_hashes_before"],
        "original_hashes_after": original_hashes_after,
        "original_preserved": original_preserved,
        "candidate_path": str(candidate_copy),
        "candidate_hashes": candidate_hashes,
        "candidate_matches_verified_report": candidate_matches_verified_report,
    }
    write_json(task_root / "07_audit_summary.json", audit_summary)
    return {
        "ok": overall_status == "PASS",
        "overall_status": overall_status,
        "task_dir": str(task_root),
        "candidate_path": str(candidate_copy),
        "verification_report": str(verification_report_path),
        "audit_summary": str(task_root / "07_audit_summary.json"),
        "summary": audit_summary,
    }


def get_task_status(task_dir):
    """查看任务目录当前已完成步骤与证据文件清单。"""
    task_root, task = _load_task(task_dir)
    artifacts = [
        name
        for name in (
            "00_task.json",
            "01_find_component.json",
            "02_get_attribute.json",
            "03_plan.json",
            "04_contract.json",
            "04_confirmation.json",
            "05_execution.json",
            "06_verification/验收报告.json",
            "07_audit_summary.json",
        )
        if (task_root / name).is_file()
    ]
    tool_calls = read_json(task_root / "tool_calls.json") if (task_root / "tool_calls.json").is_file() else []
    return {
        "ok": True,
        "task_dir": str(task_root),
        "project_path": task["project_path"],
        "user_task": task["user_task"],
        "model_id": task["model_id"],
        "artifacts": artifacts,
        "tool_call_count": len(tool_calls),
    }
