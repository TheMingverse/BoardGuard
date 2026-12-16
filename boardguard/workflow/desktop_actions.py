"""B2 桌面端确认执行、独立验收交付门禁与结果格式化。"""

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

from boardguard.adapters.easyeda import open_project_in_gui
from boardguard.core.errors import BoardGuardError
from boardguard.core.paths import ensure_runtime_import_paths
from boardguard.core.project import REPO_ROOT, compute_manifest
from boardguard.workflow.session import confirm_plan_step, execute_and_verify_step

ensure_runtime_import_paths()

from 运行变更实验 import read_json, write_json  # noqa: E402


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def _notify(on_progress, stage, text):
    if on_progress is not None:
        on_progress(stage, text)


def _is_hash_manifest(obj):
    return (
        isinstance(obj, dict)
        and bool(obj)
        and all(isinstance(k, str) and bool(k) and isinstance(v, str) and bool(v.strip()) for k, v in obj.items())
    )


def _diff_manifest_keys(left, right):
    left_map = left if isinstance(left, dict) else {}
    right_map = right if isinstance(right, dict) else {}
    return sorted(path for path in left_map.keys() | right_map.keys() if left_map.get(path) != right_map.get(path))


def _append_delivery_interception(task_root, record):
    if task_root is None or not task_root.is_dir():
        return ""
    interception_path = task_root / "08_delivery_interceptions.json"
    existing = []
    if interception_path.is_file():
        try:
            loaded = read_json(interception_path)
            existing = loaded if isinstance(loaded, list) else [loaded]
        except Exception:
            existing = []
    existing.append(record)
    write_json(interception_path, existing)
    return str(interception_path)


def is_candidate_delivery_eligible(audit_summary):
    """按 A 阶段独立判定严格检查是否满足候选工程交付放行条件。"""
    if not isinstance(audit_summary, dict):
        return False
    verification = audit_summary.get("verification")
    if not isinstance(verification, dict):
        return False
    return (
        audit_summary.get("overall_status") == "PASS"
        and verification.get("status") == "PASS"
        and verification.get("exit_code") == 0
        and audit_summary.get("original_preserved") is True
        and audit_summary.get("candidate_matches_verified_report") is True
        and _is_hash_manifest(audit_summary.get("candidate_hashes"))
        and bool(audit_summary.get("candidate_path"))
        and bool(verification.get("report_path"))
    )


def run_desktop_confirm_and_execute(
    task_dir,
    expected_plan_sha256,
    *,
    cli=None,
    confirmed_by="desktop_user",
    note="通过 BoardGuard 桌面窗口点击「确认执行」按钮批准当前计划",
    on_progress=None,
    confirm_fn=confirm_plan_step,
    execute_fn=execute_and_verify_step,
):
    """由桌面按钮触发：先冻结用户批准的计划，再调用 A 阶段白名单执行与独立验收（不再调用模型）。"""
    if not task_dir or not str(task_dir).strip():
        raise BoardGuardError("TASK_NOT_FOUND", "缺少待确认的任务目录", details={"failed_stage": "confirm_plan"})
    if not isinstance(expected_plan_sha256, str) or not expected_plan_sha256.strip():
        raise BoardGuardError("PLAN_HASH_MISMATCH", "缺少屏幕对应计划的 plan_sha256", details={"failed_stage": "confirm_plan"})

    task_root = Path(task_dir).resolve()
    plan_sha = expected_plan_sha256.strip()

    _notify(on_progress, "confirming", "正在核对计划与原件指纹并冻结验收契约...")
    try:
        confirm_res = confirm_fn(
            task_dir=task_root,
            confirmed_by=confirmed_by,
            note=note,
            expected_plan_sha256=plan_sha,
        )
    except BoardGuardError as exc:
        raise BoardGuardError(
            exc.code,
            exc.message,
            details={**exc.details, "task_dir": str(task_root), "failed_stage": "confirm_plan"},
            exit_code=exc.exit_code,
        ) from exc

    _notify(on_progress, "executing", "正在调用嘉立创EDA修改独立副本、保存并独立重开验收...")
    try:
        exec_res = execute_fn(task_dir=task_root, cli=cli)
    except BoardGuardError as exc:
        raise BoardGuardError(
            exc.code,
            exc.message,
            details={**exc.details, "task_dir": str(task_root), "failed_stage": "execute_and_verify"},
            exit_code=exc.exit_code,
        ) from exc

    audit_summary = exec_res.get("summary") or {}
    delivery_eligible = is_candidate_delivery_eligible(audit_summary)
    overall = audit_summary.get("overall_status", exec_res.get("overall_status", "UNKNOWN"))

    if delivery_eligible:
        _notify(on_progress, "verified_pass", "独立验收通过，候选工程与原件指纹均已核验。")
    elif overall == "FAIL":
        _notify(on_progress, "verified_fail", "独立验收拒绝，已阻止交付候选工程。")
    else:
        _notify(on_progress, "verified_unknown", "证据不足或验收未完成，已阻止交付候选工程。")

    return {
        "ok": delivery_eligible,
        "overall_status": overall,
        "delivery_eligible": delivery_eligible,
        "task_dir": str(task_root),
        "plan_sha256": plan_sha,
        "confirmation": confirm_res.get("confirmation"),
        "candidate_path": exec_res.get("candidate_path") or audit_summary.get("candidate_path", ""),
        "verification_report": exec_res.get("verification_report")
        or (audit_summary.get("verification") or {}).get("report_path", ""),
        "audit_summary_path": exec_res.get("audit_summary") or str(task_root / "07_audit_summary.json"),
        "audit_summary": audit_summary,
    }


def verify_and_open_candidate(audit_summary, *, cli=None, open_fn=open_project_in_gui):
    """交付前以内存中验收记录为基准，核对验收时指纹、磁盘报告指纹与当前候选目录指纹三方一致后再调用嘉立创打开。"""
    if not is_candidate_delivery_eligible(audit_summary):
        raise BoardGuardError("DELIVERY_NOT_ELIGIBLE", "当前任务未通过独立验收或缺少验收指纹记录，不允许打开候选工程")

    task_dir_raw = audit_summary.get("task_dir", "")
    task_root = Path(task_dir_raw).resolve() if task_dir_raw else None
    verification = audit_summary.get("verification") or {}
    report_path = Path(verification["report_path"]).resolve()
    candidate_dir = Path(audit_summary["candidate_path"]).resolve()
    expected_hashes = dict(audit_summary["candidate_hashes"])

    live_hashes = None
    if candidate_dir.is_dir():
        try:
            live_hashes = compute_manifest(candidate_dir)
        except OSError:
            live_hashes = None

    # 1. 先核对磁盘独立验收报告有效、为 PASS，且 candidate_files 与内存中本次验收记录完全一致。
    report_problem = None
    report_data = None
    report_hashes = None
    if not report_path.is_file():
        report_problem = f"独立验收报告缺失：{report_path}"
    else:
        try:
            report_data = read_json(report_path)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            report_problem = f"独立验收报告无法解析为有效 JSON：{exc}"
        else:
            if not isinstance(report_data, dict):
                report_problem = "独立验收报告内容不是有效的 JSON 对象"
            elif report_data.get("status") != "PASS":
                report_problem = f"独立验收报告状态不是 PASS（当前为 {report_data.get('status')!r}）"
            elif not _is_hash_manifest(report_data.get("candidate_files")):
                report_problem = "独立验收报告缺少有效的 candidate_files 指纹清单"
            else:
                report_hashes = dict(report_data["candidate_files"])
                if report_hashes != expected_hashes:
                    report_problem = "独立验收报告中的 candidate_files 与本次验收记录的候选指纹不一致"

    if report_problem is not None:
        report_diff_files = _diff_manifest_keys(report_hashes, expected_hashes) if report_hashes is not None else []
        live_diff_files = _diff_manifest_keys(live_hashes, expected_hashes) if live_hashes is not None else []
        interception_record = {
            "intercepted_at": _utc_now(),
            "reason": "DELIVERY_REPORT_MISMATCH",
            "message": "验收报告无效或与本次验收记录不符，需要重新验收",
            "detail": report_problem,
            "candidate_path": str(candidate_dir),
            "report_path": str(report_path),
            "changed_files": report_diff_files,
            "live_diff_files": live_diff_files,
            "expected_hashes": expected_hashes,
            "report_hashes": report_hashes,
            "live_hashes": live_hashes,
            "eda_open_invoked": False,
        }
        interception_path = _append_delivery_interception(task_root, interception_record)
        raise BoardGuardError(
            "DELIVERY_REPORT_MISMATCH",
            f"验收报告与本次验收记录不符，需要重新验收（{report_problem}；已阻止打开，磁盘报告保留原样）",
            details={
                "detail": report_problem,
                "changed_files": report_diff_files,
                "live_diff_files": live_diff_files,
                "candidate_path": str(candidate_dir),
                "report_path": str(report_path),
                "interception_record": interception_path,
            },
        )

    # 2. 报告仍匹配验收记录；再核对当前候选目录全部文件指纹是否与验收基准一致。
    if live_hashes is None or live_hashes != expected_hashes:
        changed_files = (
            sorted(expected_hashes.keys()) if live_hashes is None else _diff_manifest_keys(live_hashes, expected_hashes)
        )
        detail_msg = "候选工程目录已不存在" if live_hashes is None else "候选工程目录文件内容已变化"
        interception_record = {
            "intercepted_at": _utc_now(),
            "reason": "CANDIDATE_TAMPERED",
            "message": "候选已变化，需要重新验收",
            "detail": detail_msg,
            "candidate_path": str(candidate_dir),
            "report_path": str(report_path),
            "changed_files": changed_files,
            "expected_hashes": expected_hashes,
            "verified_hashes": report_hashes,
            "live_hashes": live_hashes,
            "eda_open_invoked": False,
        }
        interception_path = _append_delivery_interception(task_root, interception_record)
        raise BoardGuardError(
            "CANDIDATE_TAMPERED",
            f"候选已变化，需要重新验收（{detail_msg}，已阻止打开，原验收报告已保留供追溯）",
            details={
                "detail": detail_msg,
                "changed_files": changed_files,
                "candidate_path": str(candidate_dir),
                "report_path": str(report_path),
                "interception_record": interception_path,
            },
        )

    evidence_dir = (task_root / "08_delivery_open_evidence") if (task_root is not None and task_root.is_dir()) else None
    open_result = open_fn(cli=cli or audit_summary.get("eda_cli"), project_dir=candidate_dir, evidence_dir=evidence_dir)
    return {
        "ok": True,
        "candidate_path": str(candidate_dir),
        "report_path": str(report_path),
        "verified_file_count": len(live_hashes),
        "open_result": open_result,
    }


def format_verification_result_text(audit_summary):
    """将独立验收结果整理为窗口可读文本（覆盖通过、拒绝与证据不足）。"""
    overall = audit_summary.get("overall_status", "UNKNOWN")
    verification = audit_summary.get("verification") or {}
    v_status = verification.get("status", "UNKNOWN")
    exit_code = verification.get("exit_code")
    target = verification.get("target") or {}
    findings = verification.get("findings") or []
    unapproved = verification.get("unapproved_native_changes") or {}
    protected_files = verification.get("changed_protected_files") or []
    new_drc = verification.get("new_schematic_drc_issues") or []
    save_meta = verification.get("target_save_metadata") or {}
    orig_ok = audit_summary.get("original_preserved")
    cand_ok = audit_summary.get("candidate_matches_verified_report")
    orig_count = len(audit_summary.get("original_hashes_before") or {})

    lines = []
    if is_candidate_delivery_eligible(audit_summary):
        lines.append(
            f"验收结论：通过（overall={overall}，独立验收={v_status}，退出码={exit_code}） | "
            f"原件校验：通过（全部 {orig_count} 个文件一致）"
        )
        lines.append(f"实际改动：{target.get('designator', '-')} · {target.get('field', '-')}")
        lines.append(f"嘉立创重开读回值：{target.get('actual', '-')}")
        if save_meta:
            lines.append(f"原生保存层级记录：{save_meta}")
        lines.append("候选指纹：与独立验收报告一致，可点击「打开候选工程」在嘉立创中打开。")
        return "\n".join(lines)

    if overall == "FAIL" or v_status == "FAIL":
        lines.append(f"验收结论：拒绝（overall={overall}，独立验收={v_status}，退出码={exit_code}，已禁用交付候选）")
    else:
        lines.append(f"验收结论：证据不足 / 未完成（overall={overall}，独立验收={v_status}，退出码={exit_code}，已禁用交付候选）")

    if findings:
        lines.append(f"拒绝原因：{'；'.join(findings)}")
    if target and target.get("actual") != target.get("expected"):
        actual_val = target.get("actual")
        actual_display = '原说明为空（""）' if actual_val == "" else ("（未读到）" if actual_val is None else actual_val)
        lines.append(f"目标核对：期望值={target.get('expected')}；重开实际值={actual_display}")
    if unapproved:
        parts = []
        if unapproved.get("removed"):
            parts.append(f"额外删除器件={', '.join(unapproved['removed'])}")
        if unapproved.get("added"):
            parts.append(f"额外新增器件={', '.join(unapproved['added'])}")
        if unapproved.get("fields"):
            parts.append(f"未授权字段变化={unapproved['fields']}")
        if unapproved.get("pins"):
            parts.append(f"未授权引脚/网络变化={unapproved['pins']}")
        if parts:
            lines.append("未授权设计变更：" + "；".join(parts))
    if protected_files:
        lines.append(f"受保护文件变化：{', '.join(protected_files)}")
    if new_drc:
        issue_tags = [
            f"{item.get('rule', 'DRC')}({(item.get('primitives') or [{}])[0].get('name', '-')})" for item in new_drc
        ]
        lines.append(f"新增原理图规则告警：{', '.join(issue_tags)}")

    lines.append(
        f"原件校验：{'通过（文件指纹一致）' if orig_ok else '异常（原件指纹不一致）'}"
        f"；候选报告指纹匹配：{'一致' if cand_ok else '不一致'}"
    )
    return "\n".join(lines)
