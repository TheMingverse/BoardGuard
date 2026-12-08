"""BoardGuard 桌面「审查已有改版」独立审查工作流（无需模型凭证，直接复用独立验收器）。"""

from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sys

from boardguard.adapters.easyeda import resolve_cli, run_independent_verifier
from boardguard.core.errors import BoardGuardError
from boardguard.core.project import REPO_ROOT, compute_manifest
from boardguard.workflow.session import DEFAULT_ARCHIVE_ROOT

_CORE_TOOLS = REPO_ROOT / "核心工具"
_PHASE0_SCRIPTS = REPO_ROOT / "阶段零技术验证" / "实验脚本"
for _dir in (_CORE_TOOLS, _PHASE0_SCRIPTS):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

from 独立验收 import read_contract  # noqa: E402
from 运行变更实验 import write_json  # noqa: E402

FIELD_DISPLAY_NAMES = {
    "Description": "说明",
    "Value": "参数值",
}

DEFAULT_RULES_DIR = _CORE_TOOLS / "规则样例"


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def _notify(on_progress, stage, text):
    if on_progress is not None:
        on_progress(stage, text)


def _field_label(field_name):
    return FIELD_DISPLAY_NAMES.get(field_name, str(field_name or "-"))


def _resolve_eprj_project_dir(input_path, *, role_label, error_code):
    """校验传入路径为存在的 .eprj3 文件（或其所在含唯一 .eprj3 的工程目录），返回工程目录 Path。"""
    if not input_path or not str(input_path).strip():
        raise BoardGuardError(error_code, f"请选择{role_label}的 .eprj3 索引文件")
    target = Path(str(input_path).strip()).expanduser().resolve()
    if target.is_file():
        if target.suffix.lower() != ".eprj3":
            raise BoardGuardError(
                error_code,
                f"{role_label}须选择 .eprj3 索引文件，当前文件为：{target.name}",
                details={"selected_path": str(target)},
            )
        project_dir = target.parent
    elif target.is_dir():
        project_dir = target
    else:
        raise BoardGuardError(
            error_code,
            f"{role_label}路径不存在：{target}",
            details={"selected_path": str(target)},
        )

    indices = sorted(project_dir.glob("*.eprj3"))
    if len(indices) != 1:
        raise BoardGuardError(
            error_code,
            f"{role_label}所在目录须包含且仅包含一个 .eprj3 文件，当前找到 {len(indices)} 个",
            details={"project_dir": str(project_dir), "index_count": len(indices)},
        )
    return project_dir, indices[0]


def _validate_rule_file(rule_input):
    """校验验收规则 JSON 文件存在且符合独立验收器 V1 契约规范。"""
    if not rule_input or not str(rule_input).strip():
        raise BoardGuardError("INVALID_RULE_FILE", "请选择验收规则 JSON 文件")
    rule_path = Path(str(rule_input).strip()).expanduser().resolve()
    if not rule_path.is_file():
        raise BoardGuardError(
            "INVALID_RULE_FILE",
            f"验收规则文件不存在：{rule_path}",
            details={"rule_path": str(rule_path)},
        )
    if rule_path.suffix.lower() != ".json":
        raise BoardGuardError(
            "INVALID_RULE_FILE",
            f"验收规则须为 .json 文件，当前文件为：{rule_path.name}",
            details={"rule_path": str(rule_path)},
        )
    try:
        raw = rule_path.read_bytes()
        contract = read_contract(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise BoardGuardError(
            "INVALID_RULE_FILE",
            f"验收规则文件内容无效：{exc}",
            details={"rule_path": str(rule_path)},
        ) from exc
    return rule_path, raw, contract, sha256(raw).hexdigest()


def format_standalone_review_result(review_result):
    """根据独立验收报告动态生成通俗可读的审查结论（完全按报告内容呈现，不写死特定器件）。"""
    verdict = review_result.get("verdict", "UNKNOWN")
    exit_code = review_result.get("exit_code")
    report = review_result.get("report") if isinstance(review_result.get("report"), dict) else {}
    target = report.get("target") if isinstance(report.get("target"), dict) else {}
    contract = report.get("contract") if isinstance(report.get("contract"), dict) else (review_result.get("contract") or {})

    designator = target.get("designator") or contract.get("designator") or "-"
    field_name = target.get("field") or contract.get("field") or "-"
    field_cn = _field_label(field_name)
    expected = target.get("expected") if "expected" in target else contract.get("after")
    actual = target.get("actual")

    baseline_preserved = review_result.get("baseline_preserved")
    candidate_preserved = review_result.get("candidate_preserved")
    baseline_count = review_result.get("baseline_file_count", 0)
    candidate_count = review_result.get("candidate_file_count", 0)

    if verdict == "UNKNOWN":
        reason = review_result.get("error_message") or report.get("error") or "独立验收器未能完成有效读回或缺少完整验收报告"
        lines = [
            f"审查结论：证据不足（退出码 {exit_code if exit_code is not None else '-'}，无法给出通过或未通过判定）",
            f"具体原因：{reason}",
            f"工程保护：原工程文件指纹{'一致' if baseline_preserved else '未确认/异常'}（{baseline_count} 个文件）；"
            f"改版工程文件指纹{'一致' if candidate_preserved else '未确认/异常'}（{candidate_count} 个文件）",
            "处理建议：请确认本机嘉立创EDA专业版状态正常、两份工程可读取且规则原值与原工程匹配后重新审查。",
        ]
        return "\n".join(lines)

    headline = "审查通过" if verdict == "PASS" else "审查未通过"
    lines = [f"审查结论：{headline}（退出码 {exit_code}，独立验收 {verdict}）"]

    target_reached = actual is not None and expected is not None and actual == expected
    if target_reached:
        lines.append(f"目标核对：{designator} 的{field_cn}已达到目标")
        lines.append(f"重开读回值：{actual}")
    else:
        lines.append(f"目标核对：{designator} 的{field_cn}未达到目标")
        lines.append(f"期望值：{expected if expected is not None else '-'}")
        lines.append(f"实际读回值：{actual if actual is not None else '（未读到）'}")

    issues = []
    unapproved = report.get("unapproved_native_changes") if isinstance(report.get("unapproved_native_changes"), dict) else {}
    removed = unapproved.get("removed") or []
    added = unapproved.get("added") or []
    extra_fields = unapproved.get("fields") or []
    extra_pins = unapproved.get("pins") or []
    protected_files = report.get("changed_protected_files") or []
    new_drc = report.get("new_schematic_drc_issues") or []
    findings = report.get("findings") or []

    if removed:
        issues.append(f"额外删除了 {'、'.join(map(str, removed))}")
    if added:
        issues.append(f"额外新增了 {'、'.join(map(str, added))}")
    for row in extra_fields:
        if isinstance(row, list) and len(row) == 4:
            ref, fld, old_v, new_v = row
            issues.append(f"额外修改了 {ref} 的{_field_label(fld)}（{old_v} → {new_v}）")
        else:
            issues.append(f"额外修改了字段：{row}")
    if extra_pins:
        issues.append(f"额外修改了引脚/网络连接：{extra_pins}")
    if protected_files:
        issues.append(f"受保护文件发生变化：{'、'.join(map(str, protected_files))}")
    if new_drc:
        tags = []
        for item in new_drc:
            rule = item.get("rule", "DRC") if isinstance(item, dict) else str(item)
            prims = (item.get("primitives") or [{}]) if isinstance(item, dict) else [{}]
            prim_name = prims[0].get("name", "-") if isinstance(prims[0], dict) else str(prims[0])
            tags.append(f"{rule}({prim_name})")
        issues.append(f"新增原理图规则告警：{'、'.join(tags)}")

    if verdict == "FAIL":
        if not issues:
            extra_findings = [f for f in findings if f != "目标未达成"]
            if extra_findings:
                issues.extend(extra_findings)
        for item in issues:
            lines.append(f"发现问题：{item}")
    else:
        lines.append("越权检查：未发现越权改动或新增原理图规则问题")
        save_meta = report.get("target_save_metadata")
        if save_meta:
            lines.append(f"保存元数据：{save_meta}")

    if baseline_preserved and candidate_preserved:
        lines.append(
            f"工程保护：原工程（{baseline_count} 个文件）与改版工程（{candidate_count} 个文件）审查前后文件指纹全部一致"
        )
    else:
        lines.append(
            f"工程保护：原工程指纹{'一致' if baseline_preserved else '异常'}，"
            f"改版工程指纹{'一致' if candidate_preserved else '异常'}"
        )
    return "\n".join(lines)


def run_standalone_review(
    baseline_input,
    candidate_input,
    contract_input,
    *,
    cli=None,
    output_dir=None,
    verifier_fn=run_independent_verifier,
    on_progress=None,
    on_snapshot_written=None,
):
    """在后台复用现有独立验收器审查两份本地工程（不依赖 DeepSeek 密钥，不修改原工程与改版工程）。"""
    _notify(on_progress, "validating", "正在校验原工程、改版工程路径与验收规则...")
    baseline_dir, baseline_eprj = _resolve_eprj_project_dir(
        baseline_input, role_label="原工程", error_code="INVALID_BASELINE_PATH"
    )
    candidate_dir, candidate_eprj = _resolve_eprj_project_dir(
        candidate_input, role_label="改版工程", error_code="INVALID_CANDIDATE_PATH"
    )
    contract_path, contract_raw_bytes, contract, snapshot_sha256 = _validate_rule_file(contract_input)

    if output_dir is None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        review_dir = (DEFAULT_ARCHIVE_ROOT / f"独立审查-{stamp}").resolve()
    else:
        review_dir = Path(output_dir).expanduser().resolve()

    if review_dir.is_relative_to(baseline_dir) or review_dir.is_relative_to(candidate_dir):
        raise BoardGuardError("INVALID_OUTPUT_DIR", "审查报告目录必须位于原工程与改版工程之外")

    baseline_hashes_before = compute_manifest(baseline_dir)
    candidate_hashes_before = compute_manifest(candidate_dir)

    # 将刚刚校验过的原始规则字节固定保存为本次审查目录中的快照，后续独立验收器始终读取此快照。
    review_dir.mkdir(parents=True, exist_ok=True)
    snapshot_path = review_dir / "验收规则快照.json"
    snapshot_path.write_bytes(contract_raw_bytes)
    if sha256(snapshot_path.read_bytes()).hexdigest() != snapshot_sha256:
        raise BoardGuardError("RULE_SNAPSHOT_INTEGRITY_ERROR", "写入验收规则快照后文件指纹不一致", exit_code=2)
    if on_snapshot_written is not None:
        on_snapshot_written(snapshot_path, snapshot_sha256)

    try:
        resolved_cli = resolve_cli(cli)
    except BoardGuardError as exc:
        result = {
            "verdict": "UNKNOWN",
            "exit_code": exc.exit_code,
            "evidence_insufficient": True,
            "report_view_allowed": False,
            "error_code": exc.code,
            "error_message": exc.message,
            "review_dir": str(review_dir),
            "report_path": "",
            "report": None,
            "contract": contract,
            "contract_path": str(contract_path),
            "contract_snapshot_path": str(snapshot_path),
            "contract_snapshot_sha256": snapshot_sha256,
            "report_contract_sha256": None,
            "baseline_dir": str(baseline_dir),
            "candidate_dir": str(candidate_dir),
            "baseline_eprj": str(baseline_eprj),
            "candidate_eprj": str(candidate_eprj),
            "baseline_hashes_before": baseline_hashes_before,
            "baseline_hashes_after": baseline_hashes_before,
            "candidate_hashes_before": candidate_hashes_before,
            "candidate_hashes_after": candidate_hashes_before,
            "baseline_preserved": True,
            "candidate_preserved": True,
            "baseline_file_count": len(baseline_hashes_before),
            "candidate_file_count": len(candidate_hashes_before),
            "completed_at": _utc_now(),
        }
        result["formatted_text"] = format_standalone_review_result(result)
        write_json(review_dir / "独立审查摘要.json", result)
        return result

    _notify(on_progress, "reviewing", "已固定规则快照，正在由嘉立创EDA只读重开临时副本并执行独立验收...")
    verifier_output_dir = review_dir / "独立验收结果"
    exit_code = 2
    report = None
    report_path_str = ""
    error_code = ""
    error_message = ""

    try:
        exit_code, report, report_path = verifier_fn(
            cli=resolved_cli,
            baseline_dir=baseline_dir,
            candidate_dir=candidate_dir,
            contract_path=snapshot_path,
            output_dir=verifier_output_dir,
        )
        report_path_str = str(Path(report_path).resolve()) if report_path else ""
    except BoardGuardError as exc:
        exit_code = exc.exit_code
        error_code = exc.code
        error_message = exc.message
    except Exception as exc:
        exit_code = 2
        error_code = "VERIFIER_EXECUTION_ERROR"
        error_message = f"独立验收器调用失败：{exc}"

    baseline_hashes_after = compute_manifest(baseline_dir)
    candidate_hashes_after = compute_manifest(candidate_dir)
    baseline_preserved = baseline_hashes_after == baseline_hashes_before
    candidate_preserved = candidate_hashes_after == candidate_hashes_before

    verdict = "UNKNOWN"
    report_view_allowed = False
    report_contract_sha = report.get("contract_sha256") if isinstance(report, dict) else None

    if not error_message:
        if not isinstance(report, dict) or report.get("status") not in {"PASS", "FAIL", "UNKNOWN"}:
            error_code = "INVALID_VERIFICATION_REPORT"
            error_message = "独立验收报告缺失有效状态字段，无法判定结果"
        else:
            raw_status = report["status"]
            if raw_status == "UNKNOWN" or exit_code == 2:
                error_code = "VERIFICATION_UNKNOWN"
                error_message = report.get("error") or "独立验收器读回失败或返回证据不足（UNKNOWN）"
                report_view_allowed = raw_status == "UNKNOWN" and bool(report_path_str)
            elif not isinstance(report_contract_sha, str) or not report_contract_sha.strip():
                error_code = "REPORT_CONTRACT_SHA_MISSING"
                error_message = "独立验收报告缺少规则快照指纹（contract_sha256），无法确认结论对应本次规则"
            elif report_contract_sha.strip() != snapshot_sha256:
                error_code = "REPORT_CONTRACT_SHA_MISMATCH"
                error_message = (
                    f"独立验收报告中的规则指纹（{report_contract_sha.strip()[:16]}...）"
                    f"与本次验收规则快照指纹（{snapshot_sha256[:16]}...）不一致"
                )
            elif report.get("contract") != contract:
                error_code = "REPORT_CONTRACT_CONTENT_MISMATCH"
                error_message = "独立验收报告中的规则内容（contract）与本次验收规则快照不一致"
            elif (raw_status == "PASS" and exit_code != 0) or (raw_status == "FAIL" and exit_code != 1):
                error_code = "EXIT_CODE_STATUS_MISMATCH"
                error_message = f"独立验收报告状态（{raw_status}）与退出码（{exit_code}）不一致"
            elif report.get("inputs_preserved") is not True or not baseline_preserved or not candidate_preserved:
                error_code = "INPUT_PRESERVATION_FAILED"
                error_message = "原工程或改版工程在审查期间文件指纹发生变化，本次审查证据不可信"
            elif not isinstance(report.get("target"), dict):
                error_code = "INVALID_VERIFICATION_REPORT"
                error_message = "独立验收报告缺少目标核对信息（target）"
            else:
                verdict = raw_status
                report_view_allowed = bool(report_path_str)

    result = {
        "verdict": verdict,
        "exit_code": exit_code,
        "evidence_insufficient": verdict == "UNKNOWN",
        "report_view_allowed": report_view_allowed,
        "error_code": error_code,
        "error_message": error_message,
        "cli": resolved_cli,
        "review_dir": str(review_dir),
        "report_path": report_path_str,
        "report": report,
        "contract": contract,
        "contract_path": str(contract_path),
        "contract_snapshot_path": str(snapshot_path),
        "contract_snapshot_sha256": snapshot_sha256,
        "report_contract_sha256": report_contract_sha,
        "baseline_dir": str(baseline_dir),
        "candidate_dir": str(candidate_dir),
        "baseline_eprj": str(baseline_eprj),
        "candidate_eprj": str(candidate_eprj),
        "baseline_hashes_before": baseline_hashes_before,
        "baseline_hashes_after": baseline_hashes_after,
        "candidate_hashes_before": candidate_hashes_before,
        "candidate_hashes_after": candidate_hashes_after,
        "baseline_preserved": baseline_preserved,
        "candidate_preserved": candidate_preserved,
        "baseline_file_count": len(baseline_hashes_before),
        "candidate_file_count": len(candidate_hashes_before),
        "completed_at": _utc_now(),
    }
    result["formatted_text"] = format_standalone_review_result(result)
    review_dir.mkdir(parents=True, exist_ok=True)
    write_json(review_dir / "独立审查摘要.json", result)

    if verdict == "PASS":
        _notify(on_progress, "review_pass", "审查通过，原工程与改版工程文件均未被修改。")
    elif verdict == "FAIL":
        _notify(on_progress, "review_fail", "审查未通过，请查看具体发现的问题或验收报告。")
    else:
        _notify(on_progress, "review_unknown", f"证据不足：{error_message}")

    return result
