"""B2 桌面端确认执行、独立验收交付门禁与结果格式化。"""

from datetime import datetime, timezone
from pathlib import Path
import sys

from boardguard.adapters.easyeda import open_project_in_gui
from boardguard.core.errors import BoardGuardError
from boardguard.core.project import REPO_ROOT, compute_manifest
from boardguard.workflow.session import confirm_plan_step, execute_and_verify_step

_PHASE0_SCRIPTS = REPO_ROOT / "阶段零技术验证" / "实验脚本"
if str(_PHASE0_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_PHASE0_SCRIPTS))

from 运行变更实验 import read_json, write_json  # noqa: E402


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def _notify(on_progress, stage, text):
    if on_progress is not None:
        on_progress(stage, text)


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
    """交付前再次重算候选目录全部文件指纹，与独立验收报告核对一致后再调用嘉立创打开。"""
    if not is_candidate_delivery_eligible(audit_summary):
        raise BoardGuardError("DELIVERY_NOT_ELIGIBLE", "当前任务未通过独立验收，不允许打开候选工程")

    task_dir_raw = audit_summary.get("task_dir", "")
    task_root = Path(task_dir_raw).resolve() if task_dir_raw else None
    verification = audit_summary.get("verification") or {}
    report_path = Path(verification["report_path"]).resolve()
    candidate_dir = Path(audit_summary["candidate_path"]).resolve()

    if not report_path.is_file():
        raise BoardGuardError(
            "VERIFIER_NO_REPORT",
            f"独立验收报告缺失，无法校验候选指纹：{report_path}",
            details={"report_path": str(report_path)},
            exit_code=2,
        )

    report_data = read_json(report_path)
    verified_hashes = report_data.get("candidate_files")
    if report_data.get("status") != "PASS" or not isinstance(verified_hashes, dict):
        raise BoardGuardError(
            "DELIVERY_NOT_ELIGIBLE",
            "独立验收报告未处于 PASS 状态或缺少候选文件指纹清单，禁止打开候选工程",
            details={"report_path": str(report_path), "report_status": report_data.get("status")},
        )

    if not candidate_dir.is_dir():
        raise BoardGuardError(
            "CANDIDATE_TAMPERED",
            "候选已变化，需要重新验收（候选工程目录已不存在，已阻止打开）",
            details={"candidate_path": str(candidate_dir), "report_path": str(report_path)},
        )

    live_hashes = compute_manifest(candidate_dir)
    if live_hashes != verified_hashes:
        changed_files = sorted(
            path
            for path in live_hashes.keys() | verified_hashes.keys()
            if live_hashes.get(path) != verified_hashes.get(path)
        )
        interception_record = {
            "intercepted_at": _utc_now(),
            "reason": "CANDIDATE_TAMPERED",
            "message": "候选已变化，需要重新验收",
            "candidate_path": str(candidate_dir),
            "report_path": str(report_path),
            "changed_files": changed_files,
            "verified_hashes": verified_hashes,
            "live_hashes": live_hashes,
            "eda_open_invoked": False,
        }
        interception_path = None
        if task_root is not None and task_root.is_dir():
            interception_path = task_root / "08_delivery_interceptions.json"
            existing = read_json(interception_path) if interception_path.is_file() else []
            if not isinstance(existing, list):
                existing = [existing]
            existing.append(interception_record)
            write_json(interception_path, existing)
        raise BoardGuardError(
            "CANDIDATE_TAMPERED",
            "候选已变化，需要重新验收（已阻止打开，原验收报告已保留供追溯）",
            details={
                "changed_files": changed_files,
                "candidate_path": str(candidate_dir),
                "report_path": str(report_path),
                "interception_record": str(interception_path) if interception_path else "",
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
        lines.append(f"目标核对：期望值={target.get('expected')}；重开实际值={target.get('actual')}")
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
