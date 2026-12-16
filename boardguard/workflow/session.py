"""有状态、可审计的改版任务工作流，供 A 阶段 Skill 与 B 阶段桌面端共用。"""

from datetime import datetime, timezone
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
)

ensure_runtime_import_paths()

from 运行变更实验 import part_info, read_json, write_json  # noqa: E402

DEFAULT_ARCHIVE_ROOT = get_default_archive_root()


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def _load_task(task_dir):
    root = Path(task_dir).resolve()
    task_file = root / "00_task.json"
    if not task_file.is_file():
        raise BoardGuardError("TASK_NOT_FOUND", f"任务目录未初始化（缺少 00_task.json）: {root}", exit_code=2)
    return root, read_json(task_file)


def _append_tool_call(task_root, step, arguments, ok, output_artifact=None, summary=None, error=None):
    log_path = task_root / "tool_calls.json"
    entries = read_json(log_path) if log_path.is_file() else []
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
    """首次填写空白说明分支写入前复核：确认原生空值证据完整且绑定当前工程基线。"""
    q2_path = task_root / "02_get_attribute.json"
    if not q2_path.is_file():
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            "首次填写空白说明缺少属性查询证据 02_get_attribute.json，已中止写入",
            exit_code=2,
        )
    q2 = read_json(q2_path)
    expected_pairs = (
        ("project_path", task["project_path"]),
        ("designator", approved_target["designator"]),
        ("component_id", approved_target["component_id"]),
        ("attribute_id", approved_target["attribute_id"]),
        ("field", approved_target["field"]),
        ("sheet_uuid", approved_target["sheet_uuid"]),
    )
    mismatched = [k for k, expected in expected_pairs if q2.get(k) != expected]
    if mismatched:
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            f"属性查询证据与当前工程或批准目标不匹配（差异项: {', '.join(mismatched)}）",
            details={"mismatched_fields": mismatched},
            exit_code=2,
        )
    if (
        q2.get("value_source") != "easyeda_native_and_source"
        or q2.get("source_has_value_key") is not True
        or not isinstance(q2.get("source_value"), str)
        or q2.get("source_value") != ""
        or q2.get("native_field_present") is not True
        or not isinstance(q2.get("native_value"), str)
        or q2.get("native_value") != ""
    ):
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            "02_get_attribute.json 未能证明源文件与嘉立创原生读回均为严格空字符串，禁止写入",
            details={
                "value_source": q2.get("value_source"),
                "source_has_value_key": q2.get("source_has_value_key"),
                "source_value": q2.get("source_value"),
                "native_field_present": q2.get("native_field_present"),
                "native_value": q2.get("native_value"),
            },
            exit_code=2,
        )
    current_manifest_sha = canonical_sha256(current_manifest)
    if q2.get("baseline_manifest_sha256") != current_manifest_sha:
        raise BoardGuardError(
            "EMPTY_VALUE_EVIDENCE_INVALID",
            "原生空值查询证据与当前原工程基线指纹不一致，已中止写入",
            details={
                "expected_manifest_sha256": current_manifest_sha,
                "actual_manifest_sha256": q2.get("baseline_manifest_sha256"),
            },
            exit_code=2,
        )
    probe_file = task_root / "evidence" / "baseline-probe" / "baseline-schematic.json"
    if probe_file.is_file():
        probe_payload = read_json(probe_file).get("value")
        parts = part_info(probe_payload["netlist"]) if isinstance(probe_payload, dict) and "netlist" in probe_payload else {}
        ref = approved_target["designator"]
        fld = approved_target["field"]
        native_fields = parts.get(ref, {}).get("fields", {})
        if ref not in parts or fld not in native_fields or not isinstance(native_fields[fld], str) or native_fields[fld] != "":
            raise BoardGuardError(
                "EMPTY_VALUE_EVIDENCE_INVALID",
                f"嘉立创原生网表证据未确认 {ref}.{fld} 为严格空字符串，禁止写入",
                details={"designator": ref, "field": fld, "native_value": native_fields.get(fld)},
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
        q1 = read_json(q1_path)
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
            if probe_file.is_file():
                probe = read_json(probe_file)["value"]
            else:
                resolved_cli = resolve_cli(cli or task.get("cli"))
                probe = read_schematic_probe(resolved_cli, task["project_path"], probe_dir, label="baseline")
            result = get_component_attribute(task["project_path"], requested_component_id, field, probe=probe)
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
        q1 = read_json(q1_path)
        q2 = read_json(q2_path)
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
        plan = read_json(plan_path)
        current_manifest = compute_manifest(task["project_path"])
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
        plan = read_json(plan_path)
        confirmation = read_json(confirm_path)
        contract = read_json(contract_path)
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
