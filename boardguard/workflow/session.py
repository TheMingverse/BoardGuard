"""有状态、可审计的改版任务工作流，供 A 阶段 Skill 与 B 阶段桌面端共用。"""

from datetime import datetime, timezone
from hashlib import sha256
import json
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


def _verify_initial_fill_native_evidence(task_root, task, approved_target, current_manifest):
    """首次填写空白说明写入前复核：确认属性查询记录与嘉立创原生响应文件完整、有效且彼此一致。"""
    if not isinstance(approved_target, dict):
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            "批准目标结构无效，无法确认首次填写前提，本次尚未写入，请重新生成修改计划。",
            exit_code=2,
        )
    ref = approved_target.get("designator")
    fld = approved_target.get("field")
    expected_sheet = approved_target.get("sheet_uuid")
    target_label = f"器件 {ref}" if isinstance(ref, str) and ref else "目标器件"
    target_prefix = f"{ref} " if isinstance(ref, str) and ref else "目标器件"

    task_info = task.get("project_info")
    if isinstance(task_info, dict) and isinstance(task_info.get("sheet_uuid"), str):
        if expected_sheet != task_info["sheet_uuid"]:
            raise BoardGuardError(
                "EMPTY_VALUE_EVIDENCE_INVALID",
                f"批准目标所属原理图页面（{expected_sheet}）与任务初始化页面（{task_info['sheet_uuid']}）不一致，"
                "为避免修改错误的器件，已停止执行。",
                details={"task_sheet_uuid": task_info["sheet_uuid"], "target_sheet_uuid": expected_sheet},
                exit_code=2,
            )

    q2_path = task_root / "02_get_attribute.json"
    q2 = _read_json_dict(
        q2_path,
        error_code="EMPTY_VALUE_EVIDENCE_INVALID",
        role_label=f"{target_label} 的属性查询记录",
        exit_code=2,
    )

    expected_pairs = [
        ("project_path", task["project_path"]),
        ("designator", ref),
        ("component_id", approved_target.get("component_id")),
        ("attribute_id", approved_target.get("attribute_id")),
        ("field", fld),
        ("sheet_uuid", expected_sheet),
    ]
    if "schematic_path" in approved_target:
        expected_pairs.append(("schematic_path", approved_target.get("schematic_path")))

    mismatched = [k for k, expected in expected_pairs if q2.get(k) != expected]
    if "attribute_key" in approved_target:
        q2_attr_key = q2.get("attribute_key")
        approved_attr_key = approved_target.get("attribute_key")
        if (
            not isinstance(q2_attr_key, (list, tuple))
            or not isinstance(approved_attr_key, (list, tuple))
            or list(q2_attr_key) != list(approved_attr_key)
        ):
            mismatched.append("attribute_key")

    if mismatched:
        if "sheet_uuid" in mismatched:
            msg = (
                f"属性查询记录来自其他原理图页面（期望页面 {expected_sheet}，记录页面 {q2.get('sheet_uuid')}），"
                "为避免修改错误的器件，本次尚未写入，请重新生成修改计划。"
            )
        else:
            msg = (
                f"无法确认 {target_prefix}的原始说明。属性查询记录与当前工程或批准目标不一致"
                f"（差异项: {', '.join(mismatched)}），本次尚未写入，请重新生成修改计划。"
            )
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            msg,
            details={"mismatched_fields": mismatched},
            exit_code=2,
        )

    if (
        fld != "Description"
        or q2.get("value_source") != "easyeda_native_and_source"
        or q2.get("source_has_value_key") is not True
        or not isinstance(q2.get("source_value"), str)
        or q2.get("source_value") != ""
        or q2.get("native_field_present") is not True
        or not isinstance(q2.get("native_value"), str)
        or q2.get("native_value") != ""
        or not isinstance(q2.get("current_value"), str)
        or q2.get("current_value") != ""
    ):
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            f"无法确认 {target_prefix}的原始说明。属性查询记录中的 current_value、source_value 与 native_value "
            "未同时证实为严格空字符串或存在内部冲突，本次尚未写入，请重新生成修改计划。",
            details={
                "field": fld,
                "value_source": q2.get("value_source"),
                "source_has_value_key": q2.get("source_has_value_key"),
                "source_value": q2.get("source_value"),
                "native_field_present": q2.get("native_field_present"),
                "native_value": q2.get("native_value"),
                "current_value": q2.get("current_value"),
            },
            exit_code=2,
        )

    current_manifest_sha = canonical_sha256(current_manifest)
    if q2.get("baseline_manifest_sha256") != current_manifest_sha:
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            f"无法确认 {target_prefix}的原始说明。属性查询记录与当前原工程基线指纹不一致，本次尚未写入，请重新生成修改计划。",
            details={
                "expected_manifest_sha256": current_manifest_sha,
                "actual_manifest_sha256": q2.get("baseline_manifest_sha256"),
            },
            exit_code=2,
        )

    # 严格要求原生读回证据文件存在且通过顶层 CLI 信封、文档类型、页面 UUID、网表结构与目标值全量核验。
    probe_file = task_root / "evidence" / "baseline-probe" / "baseline-schematic.json"
    if not probe_file.is_file():
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            f"无法确认 {ref} 的原始说明。嘉立创读取记录缺失，本次尚未写入，请重新生成修改计划。",
            details={"probe_file": str(probe_file), "designator": ref, "field": fld},
            exit_code=2,
        )

    # 先执行完整语义与结构核验以给出精准诊断，再核对原生证据字节指纹防止隐蔽替换。
    _, _, parts = validate_schematic_probe_file(
        probe_file,
        expected_sheet_uuid=expected_sheet,
        designator=ref,
        field=fld,
    )
    native_val = parts[ref]["fields"][fld]
    if not isinstance(native_val, str) or native_val != "":
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            f"无法确认 {ref} 的原始说明。嘉立创原生网表中的 {ref}.{fld} 不是严格空字符串，本次尚未写入，请重新生成修改计划。",
            details={"designator": ref, "field": fld, "native_value": native_val},
            exit_code=2,
        )

    actual_probe_sha = sha256(probe_file.read_bytes()).hexdigest()
    recorded_q2_probe_sha = q2.get("native_probe_sha256")
    recorded_plan_probe_sha = approved_target.get("native_probe_sha256")
    if recorded_q2_probe_sha is not None and recorded_q2_probe_sha != actual_probe_sha:
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            f"无法确认 {ref} 的原始说明。嘉立创读取记录指纹与查询时记录不一致，本次尚未写入，请重新生成修改计划。",
            details={"expected_probe_sha256": recorded_q2_probe_sha, "actual_probe_sha256": actual_probe_sha},
            exit_code=2,
        )
    if recorded_plan_probe_sha is not None and recorded_plan_probe_sha != actual_probe_sha:
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            f"无法确认 {ref} 的原始说明。嘉立创读取记录与已批准计划绑定的证据指纹不一致，本次尚未写入，请重新生成修改计划。",
            details={"expected_probe_sha256": recorded_plan_probe_sha, "actual_probe_sha256": actual_probe_sha},
            exit_code=2,
        )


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
        plan = build_plan(
            user_task=task["user_task"],
            baseline_manifest=baseline_manifest,
            query1_result=q1,
            query2_result=q2,
            new_value=new_value,
            operation=operation,
            append_text=append_text,
        )
        if plan["target"].get("current_value") == "":
            _verify_initial_fill_native_evidence(task_root, task, plan["target"], baseline_manifest)
    except BoardGuardError as exc:
        _append_tool_call(task_root, "create-plan", args_record, ok=False, error=exc.to_dict())
        raise

    # 若重新生成计划，清除旧的确认与契约文件，强制用户重新确认最新计划。
    for stale in ("04_confirmation.json", "04_contract.json"):
        stale_path = task_root / stale
        if stale_path.is_file():
            stale_path.unlink()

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
        if isinstance(plan.get("target"), dict) and plan["target"].get("current_value") == "":
            _verify_initial_fill_native_evidence(task_root, task, plan["target"], current_manifest)
        contract, confirmation = freeze_contract(
            plan=plan,
            current_baseline_manifest=current_manifest,
            confirmed_by=confirmed_by,
            note=note,
            expected_plan_sha256=expected_plan_sha256,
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
        if approved_target.get("current_value") == "":
            _verify_initial_fill_native_evidence(task_root, task, approved_target, current_manifest)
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
