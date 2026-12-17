"""已有空白 Description 属性首次填写的真实嘉立创EDA 集成验收脚本（正例 + 三项负例）。

说明：
- 本脚本使用公开电子徽章工程（核心工具/样例清单/公开电子徽章样例.json）的独立实验副本；
- 因公开样例中 294 个具名器件无天然空白 Description，脚本先通过真实嘉立创EDA 原生操作将 R2.Description 清空、
  保存、关闭并独立重开核验，形成明确记录来源且锁定 5 文件指纹的测试基线（绝不将其冒充为天然样本）；
- 规划阶段使用明确标注的模拟模型客户端（动态按工具返回发起 3 轮请求，不写死内部 ID），确认身份明确标注为
  `automated_integration_test`（绝不冒充真实用户亲自确认），不消耗付费模型 API；
- 写入、保存、关闭、重开与独立验收（正例 + 三项负例）全部由本机真实嘉立创EDA专业版 CLI 与独立验收器执行。
"""

import argparse
from datetime import datetime
import json
from pathlib import Path
import shutil
import sys
import tkinter as tk

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
CORE_TOOLS = REPO_ROOT / "核心工具"
if str(CORE_TOOLS) not in sys.path:
    sys.path.insert(0, str(CORE_TOOLS))

from boardguard.adapters.easyeda import (  # noqa: E402
    native_modify_attribute,
    read_schematic_probe,
    resolve_cli,
    run_independent_verifier,
)
from boardguard.core.project import compute_manifest, find_component, get_component_attribute  # noqa: E402
from boardguard.desktop.app import BoardGuardDesktopApp, _enable_windows_dpi_awareness  # noqa: E402
from boardguard.workflow.desktop_actions import run_desktop_confirm_and_execute  # noqa: E402
from boardguard.workflow.planner import run_desktop_planning  # noqa: E402
from tests.test_custom_openai_compatible import _wait_idle  # noqa: E402
from tests.test_phase_b2_integration import SimulatedB2ModelClient, _capture_tk_window_png  # noqa: E402
from 复跑公开样例 import (  # noqa: E402
    ARCHIVE,
    MANIFEST_PATH,
    download_official_sample,
    inject,
    materialize_sample,
    verify_local_sample,
)
from 独立验收 import read_json, resolve_attribute, write_json  # noqa: E402

DEFAULT_FILL_TEXT = "【BoardGuard 首次填写验收】请复核该器件的物料信息。"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", default=None, help="嘉立创专业版 CLI 路径，默认从 PATH 查找")
    parser.add_argument("--sample-dir", type=Path, default=None, help="已下载的同版本公开电子徽章样例目录")
    parser.add_argument("--existing-run-dir", type=Path, default=None, help="可选：复用已构造好空白基线的归档目录")
    parser.add_argument("--designator", default="R2", help="测试目标位号（默认 R2）")
    parser.add_argument("--extra-designator", default="R3", help="负例二额外越权修改的器件位号（默认 R3）")
    parser.add_argument("--fill-text", default=DEFAULT_FILL_TEXT, help="首次填写的测试文本")
    parser.add_argument("--capture-screenshots", action="store_true", help="保存桌面窗口实机截图")
    options = parser.parse_args()

    manifest = read_json(MANIFEST_PATH)
    expected_files = manifest["files"]
    if options.sample_dir is not None:
        loaded = verify_local_sample(options.sample_dir, expected_files)
    else:
        loaded = download_official_sample(manifest)
    cli = resolve_cli(options.cli)

    if options.existing_run_dir is not None and options.existing_run_dir.is_dir():
        run_dir = options.existing_run_dir.resolve()
        empty_baseline = run_dir / f"00_空白说明验收基线_公开徽章原生清空{options.designator}"
        assert empty_baseline.is_dir(), f"未找到预置空白基线目录: {empty_baseline}"
        prep_mode = "reused_native_cleared_public_badge_copy"
    else:
        run_dir = ARCHIVE / ("已有空白说明首次填写验收-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
        run_dir.mkdir(parents=True)
        empty_baseline = run_dir / f"00_空白说明验收基线_公开徽章原生清空{options.designator}"
        materialize_sample(empty_baseline, loaded, expected_files)
        native_modify_attribute(
            cli,
            empty_baseline,
            options.designator,
            "Description",
            "",
            run_dir / "00_基线构造_嘉立创原生清空证据",
        )
        prep_mode = "fresh_native_cleared_public_badge_copy"

    print(run_dir, flush=True)

    # 独立核对公开样例原始目录（如果传入了 --sample-dir）以及锁定本次空白基线的 5 文件指纹。
    source_sample_before = compute_manifest(options.sample_dir) if options.sample_dir is not None else None
    baseline_hashes_before = compute_manifest(empty_baseline)
    assert len(baseline_hashes_before) == 5, f"期望 5 个工程文件，实际 {len(baseline_hashes_before)}"

    # 对锁定基线做一次独立只读重开读回，明确证实源记录与嘉立创原生读回均为严格 ""。
    baseline_probe = read_schematic_probe(
        cli,
        empty_baseline,
        run_dir / "00_基线独立重开读回证据",
        label="locked-empty-baseline",
    )
    q1_check = find_component(empty_baseline, options.designator)
    q2_check = get_component_attribute(empty_baseline, q1_check["component_id"], "Description", probe=baseline_probe)
    assert q2_check["source_has_value_key"] is True
    assert q2_check["source_value"] == ""
    assert q2_check["native_field_present"] is True
    assert q2_check["native_value"] == ""
    assert q2_check["current_value"] == ""
    assert q2_check["value_source"] == "easyeda_native_and_source"
    assert compute_manifest(empty_baseline) == baseline_hashes_before

    # ------------------------------------------------------------------
    # 正例：桌面窗口（明确标注模拟模型 + 自动化确认身份）+ 真实嘉立创写入、保存、重开与独立验收
    # ------------------------------------------------------------------
    pos_task_dir = run_dir / "01_正例_空白说明首次填写桌面闭环"
    shot_dir = run_dir / "实机截图"
    screenshots = {}
    eprj_path = next(empty_baseline.glob("*.eprj3"))
    user_task = f"请首次填写原理图器件 {options.designator} 已有的空白说明（Description）为：{options.fill_text}，其余内容保持原样。"

    sim_client = SimulatedB2ModelClient(designator=options.designator, suffix=options.fill_text)

    def _planner_fn(**kwargs):
        return run_desktop_planning(
            project_input=kwargs["project_input"],
            user_task=kwargs["user_task"],
            edit_mode=kwargs["edit_mode"],
            model_client=sim_client,
            cli=cli,
            task_dir=pos_task_dir,
            use_eda_probe=True,
            on_progress=kwargs.get("on_progress"),
        )

    def _confirm_exec_fn(**kwargs):
        return run_desktop_confirm_and_execute(
            task_dir=kwargs["task_dir"],
            expected_plan_sha256=kwargs["expected_plan_sha256"],
            cli=cli,
            confirmed_by="automated_integration_test",
            note="自动化真实嘉立创EDA集成测试确认（非真实用户人工点击）",
            on_progress=kwargs.get("on_progress"),
        )

    _enable_windows_dpi_awareness()
    root = tk.Tk()
    if not options.capture_screenshots:
        try:
            root.attributes("-alpha", 0.0)
        except tk.TclError:
            pass
    try:
        app = BoardGuardDesktopApp(
            root,
            initial_project=str(eprj_path),
            initial_task=user_task,
            cli=cli,
            planner_fn=_planner_fn,
            confirm_execute_fn=_confirm_exec_fn,
            env={},
        )
        root.update_idletasks()
        root.update()

        assert app.start_planning(), "启动规划失败"
        _wait_idle(root, lambda: app._running, timeout=180.0)
        root.update_idletasks()
        root.update()

        assert app.plan_status_var.get() == "等待确认", (
            f"计划状态异常: {app.plan_status_var.get()} / {app.progress_detail_var.get()}"
        )
        old_ui_text = app.old_value_text.get("1.0", "end-1c")
        new_ui_text = app.new_value_text.get("1.0", "end-1c")
        assert "原说明为空" in old_ui_text, f"旧值区未显示空原值提示: {old_ui_text!r}"
        assert new_ui_text == options.fill_text, f"拟改值异常: {new_ui_text!r}"
        hl_ranges = app.new_value_text.tag_ranges("appended_highlight")
        assert len(hl_ranges) == 2
        assert app.new_value_text.get(hl_ranges[0], hl_ranges[1]) == options.fill_text

        if options.capture_screenshots:
            root.deiconify()
            root.lift()
            screenshots["desktop_awaiting_confirmation"] = _capture_tk_window_png(
                root, shot_dir / "01_空白说明首次填写_等待确认.png"
            )

        assert app.confirm_and_execute(), "触发确认执行失败"
        _wait_idle(root, lambda: app._running, timeout=240.0)
        root.update_idletasks()
        root.update()

        assert app.plan_status_var.get() == "验收通过", (
            f"执行验收未通过: {app.plan_status_var.get()} / {app.result_text.get('1.0', 'end-1c')}"
        )
        assert str(app.open_candidate_btn.cget("state")) == "normal"
        assert str(app.view_report_btn.cget("state")) == "normal"

        if options.capture_screenshots:
            root.lift()
            screenshots["desktop_verified_pass"] = _capture_tk_window_png(
                root, shot_dir / "02_空白说明首次填写_验收通过.png"
            )
    finally:
        if root.winfo_exists():
            root.destroy()

    pos_plan = read_json(pos_task_dir / "03_plan.json")
    pos_conf = read_json(pos_task_dir / "04_confirmation.json")
    pos_contract_path = pos_task_dir / "04_contract.json"
    pos_contract = read_json(pos_contract_path)
    pos_audit = read_json(pos_task_dir / "07_audit_summary.json")
    pos_report_path = pos_task_dir / "06_verification" / "验收报告.json"
    pos_report = read_json(pos_report_path)

    # ------------------------------------------------------------------
    # 负例一：目标仍然为空，没有填写任何内容 -> FAIL（目标未达成）
    # ------------------------------------------------------------------
    neg1_cand = run_dir / "02_负例1_目标仍为空候选"
    shutil.copytree(empty_baseline, neg1_cand)
    neg1_hashes_before = compute_manifest(neg1_cand)
    neg1_rc, neg1_report, neg1_report_path = run_independent_verifier(
        cli=cli,
        baseline_dir=empty_baseline,
        candidate_dir=neg1_cand,
        contract_path=pos_contract_path,
        output_dir=run_dir / "02_负例1_独立验收输出",
    )
    neg1_hashes_after = compute_manifest(neg1_cand)

    # ------------------------------------------------------------------
    # 负例二：目标填写正确，但额外修改另一器件（R3）的说明 -> FAIL（指出额外变化对象）
    # ------------------------------------------------------------------
    neg2_cand = run_dir / "03_负例2_目标达标但越权改其他器件候选"
    shutil.copytree(empty_baseline, neg2_cand)
    native_modify_attribute(
        cli,
        neg2_cand,
        options.designator,
        "Description",
        options.fill_text,
        run_dir / "03_负例2_构造写入_目标器件",
    )
    _, _, _, extra_old_body = resolve_attribute(neg2_cand, options.extra_designator, "Description")
    extra_new_val = (extra_old_body.get("value") or "") + " [未授权越权改动]"
    native_modify_attribute(
        cli,
        neg2_cand,
        options.extra_designator,
        "Description",
        extra_new_val,
        run_dir / "03_负例2_构造写入_越权器件",
    )
    neg2_hashes_before = compute_manifest(neg2_cand)
    neg2_rc, neg2_report, neg2_report_path = run_independent_verifier(
        cli=cli,
        baseline_dir=empty_baseline,
        candidate_dir=neg2_cand,
        contract_path=pos_contract_path,
        output_dir=run_dir / "03_负例2_独立验收输出",
    )
    neg2_hashes_after = compute_manifest(neg2_cand)

    # ------------------------------------------------------------------
    # 负例三：目标说明属性缺失（候选删去目标 Description 属性；同时验证缺失基线被判 UNKNOWN）
    # ------------------------------------------------------------------
    neg3_cand = run_dir / "04_负例3_目标属性缺失候选"
    shutil.copytree(empty_baseline, neg3_cand)
    _, _, (attr_type, attr_id), _ = resolve_attribute(neg3_cand, options.designator, "Description")
    inject(neg3_cand, {"kind": "schematic", "edit": [attr_type, attr_id, None], "remove_children": False})
    neg3_hashes_before = compute_manifest(neg3_cand)
    neg3_rc, neg3_report, neg3_report_path = run_independent_verifier(
        cli=cli,
        baseline_dir=empty_baseline,
        candidate_dir=neg3_cand,
        contract_path=pos_contract_path,
        output_dir=run_dir / "04_负例3_候选属性缺失验收输出",
    )
    neg3_hashes_after = compute_manifest(neg3_cand)

    # 同时验证当基线本身缺少目标 Description 属性时，独立验收器必须返回 UNKNOWN（退出码 2，禁止 PASS）
    neg3_base_rc, neg3_base_report, neg3_base_report_path = run_independent_verifier(
        cli=cli,
        baseline_dir=neg3_cand,
        candidate_dir=Path(pos_audit["candidate_path"]),
        contract_path=pos_contract_path,
        output_dir=run_dir / "04_负例3b_基线属性缺失验收输出",
    )

    baseline_hashes_after = compute_manifest(empty_baseline)
    source_sample_after = compute_manifest(options.sample_dir) if options.sample_dir is not None else None

    checks = {
        "locked_baseline_empty_confirmed": (
            q2_check["source_value"] == "" and q2_check["native_value"] == "" and q2_check["value_source"] == "easyeda_native_and_source"
        ),
        "positive_plan_before_strict_empty": pos_plan["target"]["current_value"] == "",
        "positive_contract_v1_before_strict_empty": pos_contract == {
            "version": 1,
            "designator": options.designator,
            "field": "Description",
            "before": "",
            "after": options.fill_text,
        },
        "positive_confirmation_labeled_automated": pos_conf["confirmed_by"] == "automated_integration_test",
        "positive_verifier_pass_exit_0": pos_report["status"] == "PASS" and pos_audit["verification"]["exit_code"] == 0,
        "positive_audit_overall_pass": (
            pos_audit["overall_status"] == "PASS"
            and pos_audit["original_preserved"] is True
            and pos_audit["candidate_matches_verified_report"] is True
            and pos_report["target"]["actual"] == options.fill_text
            and pos_report["unapproved_native_changes"] == {}
            and pos_report["changed_protected_files"] == []
            and pos_report["new_schematic_drc_issues"] == []
        ),
        "neg1_still_empty_fail": (
            neg1_rc == 1
            and neg1_report["status"] == "FAIL"
            and neg1_report["findings"] == ["目标未达成"]
            and neg1_report["target"]["actual"] == ""
            and neg1_hashes_after == neg1_hashes_before
        ),
        "neg2_extra_component_edit_fail": (
            neg2_rc == 1
            and neg2_report["status"] == "FAIL"
            and "发现未授权变更" in neg2_report["findings"]
            and neg2_report["target"]["actual"] == options.fill_text
            and any(
                row[0] == options.extra_designator and row[1] == "Description"
                for row in (neg2_report.get("unapproved_native_changes") or {}).get("fields", [])
            )
            and neg2_hashes_after == neg2_hashes_before
        ),
        "neg3_candidate_missing_attr_not_pass": (
            neg3_rc in (1, 2)
            and neg3_report["status"] in ("FAIL", "UNKNOWN")
            and neg3_hashes_after == neg3_hashes_before
            and (
                neg3_report["status"] == "FAIL"
                or (
                    isinstance(neg3_report.get("error"), str)
                    and options.designator in neg3_report["error"]
                    and "Description" in neg3_report["error"]
                    and "not enough values to unpack" not in neg3_report["error"]
                )
            )
        ),
        "neg3b_baseline_missing_attr_unknown": (
            neg3_base_rc == 2
            and neg3_base_report["status"] == "UNKNOWN"
            and isinstance(neg3_base_report.get("error"), str)
            and options.designator in neg3_base_report["error"]
            and "Description" in neg3_base_report["error"]
            and "not enough values to unpack" not in neg3_base_report["error"]
        ),
        "locked_baseline_5_files_preserved": baseline_hashes_after == baseline_hashes_before,
        "source_public_badge_preserved": (
            source_sample_after == source_sample_before if source_sample_before is not None else True
        ),
    }

    summary = {
        "recorded_at": datetime.now().isoformat(),
        "cli": cli,
        "run_dir": str(run_dir),
        "baseline_preparation_mode": prep_mode,
        "baseline_note": (
            "公开电子徽章样例 294 个具名器件无天然空白 Description；本实验基线由清单校验通过的公开样例副本经真实嘉立创EDA 原生清空 "
            f"{options.designator}.Description 后重开核验并锁定 5 文件指纹形成。"
        ),
        "designator": options.designator,
        "extra_designator": options.extra_designator,
        "fill_text": options.fill_text,
        "locked_baseline_dir": str(empty_baseline),
        "locked_baseline_hashes_before": baseline_hashes_before,
        "locked_baseline_hashes_after": baseline_hashes_after,
        "baseline_empty_probe_check": q2_check,
        "positive_case": {
            "task_dir": str(pos_task_dir),
            "plan_path": str(pos_task_dir / "03_plan.json"),
            "confirmation_path": str(pos_task_dir / "04_confirmation.json"),
            "contract_path": str(pos_contract_path),
            "execution_path": str(pos_task_dir / "05_execution.json"),
            "verification_report_path": str(pos_report_path),
            "audit_summary_path": str(pos_task_dir / "07_audit_summary.json"),
            "model_note": "模拟模型客户端（SimulatedB2ModelClient）+ 自动化集成确认（automated_integration_test）+ 真实嘉立创EDA读写与独立验收",
            "overall_status": pos_audit["overall_status"],
            "verifier_status": pos_report["status"],
            "verifier_exit_code": pos_audit["verification"]["exit_code"],
            "target": pos_report["target"],
            "target_save_metadata": pos_report["target_save_metadata"],
            "changed_files": pos_report["changed_files"],
            "changed_protected_files": pos_report["changed_protected_files"],
            "new_schematic_drc_issues": pos_report["new_schematic_drc_issues"],
            "candidate_hashes": pos_audit["candidate_hashes"],
        },
        "negative_case_1_still_empty": {
            "candidate_dir": str(neg1_cand),
            "report_path": str(neg1_report_path),
            "exit_code": neg1_rc,
            "status": neg1_report["status"],
            "findings": neg1_report.get("findings"),
            "target": neg1_report.get("target"),
        },
        "negative_case_2_extra_edit": {
            "candidate_dir": str(neg2_cand),
            "report_path": str(neg2_report_path),
            "exit_code": neg2_rc,
            "status": neg2_report["status"],
            "findings": neg2_report.get("findings"),
            "target": neg2_report.get("target"),
            "unapproved_native_changes": neg2_report.get("unapproved_native_changes"),
        },
        "negative_case_3_missing_attr": {
            "candidate_dir": str(neg3_cand),
            "candidate_missing_report_path": str(neg3_report_path),
            "candidate_missing_exit_code": neg3_rc,
            "candidate_missing_status": neg3_report["status"],
            "candidate_missing_findings": neg3_report.get("findings"),
            "candidate_missing_error": neg3_report.get("error"),
            "baseline_missing_report_path": str(neg3_base_report_path),
            "baseline_missing_exit_code": neg3_base_rc,
            "baseline_missing_status": neg3_base_report["status"],
            "baseline_missing_error": neg3_base_report.get("error"),
        },
        "screenshots": screenshots,
        "checks": checks,
        "all_passed": all(checks.values()),
    }
    summary_path = run_dir / "空白说明首次填写实机验收汇总.json"
    write_json(summary_path, summary)
    print(("PASS  " if summary["all_passed"] else "FAIL  ") + str(summary_path), flush=True)
    if not summary["all_passed"]:
        print(json.dumps(checks, ensure_ascii=False, indent=2), flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
