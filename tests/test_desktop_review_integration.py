"""BoardGuard 桌面独立审查（原生合规通过 + 漏改 + 规则中途变更 + C1 越权 + 读回失败）真实嘉立创EDA验收脚本。

执行四项真实嘉立创EDA桌面审查验证及一项读回失败验证：
1. 嘉立创原生保存合规实机验证：使用清单固定的公开电子徽章基线，经真实嘉立创EDA原生修改、保存并关闭生成
   合规候选；从主窗口点击「审查已有改版」选中原工程、原生候选与 U2说明字段验收规则.json，确认窗口显示
   「审查通过」「U2 的说明已达到目标」，点击「查看验收报告」打开本次审查报告，「打开报告目录」可用，
   返回 PASS（退出码 0），规则指纹与快照一致，双工程各 5 个文件指纹均一致。
2. 漏改案例实机验证：从已校验基线完整复制出独立的漏改候选目录（5 个文件与基线逐一一致）；从合规案切换输入
   后先确认旧结论与旧报告弹窗已清空，再点击「开始审查」，确认窗口显示「审查未通过」「U2 的说明未达到目标」
   以及准确的期望值与实际读回值，点击「查看验收报告」打开本次漏改报告，「打开报告目录」可用，返回 FAIL
   （退出码 1），唯一发现为「目标未达成」，无额外改动或新增告警，双工程各 5 个文件指纹一致。
3. 规则中途变更实机验证：初始临时规则把目标设为候选尚未达到的值；快照落盘后立即改写原规则文件为
   候选已达到的值；真实嘉立创EDA重开读回后仍按最初快照判定「目标未达成」（FAIL，退出码 1）。
4. C1 越权负例实机验证：使用公开电子徽章基线、U2说明字段验收规则.json 与「目标达成但额外删除 C1」
   候选副本，确认窗口显示「审查未通过」「U2 的说明已达到目标」「额外删除了 C1」，双工程指纹全部一致。
5. 模拟嘉立创读回失败：窗口显示「证据不足」。
"""

import argparse
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sys
import time
import tkinter as tk
from tkinter import ttk

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
CORE_TOOLS = REPO_ROOT / "核心工具"
if str(CORE_TOOLS) not in sys.path:
    sys.path.insert(0, str(CORE_TOOLS))

from boardguard.adapters.easyeda import native_modify_attribute, resolve_cli  # noqa: E402
from boardguard.core.errors import BoardGuardError  # noqa: E402
from boardguard.core.project import compute_manifest  # noqa: E402
from boardguard.desktop.app import BoardGuardDesktopApp, _enable_windows_dpi_awareness  # noqa: E402
from boardguard.workflow.review import run_standalone_review  # noqa: E402
from tests.test_phase_b2_integration import _capture_tk_window_png  # noqa: E402
from 复跑公开样例 import (  # noqa: E402
    ARCHIVE,
    MANIFEST_PATH,
    RULE_PATH,
    download_official_sample,
    inject,
    materialize_sample,
    resolve_attribute,
    resolve_component,
    verify_local_sample,
)
from 独立验收 import read_json, write_json  # noqa: E402


def _wait_dialog_idle(root, dlg, timeout=240.0):
    deadline = time.time() + timeout
    while dlg._running and time.time() < deadline:
        root.update()
        time.sleep(0.05)
    root.update_idletasks()
    root.update()
    if dlg._running:
        raise TimeoutError("桌面独立审查任务超时未完成")


def _walk_widgets(widget):
    yield widget
    for child in widget.winfo_children():
        yield from _walk_widgets(child)


def _inspect_report_popup(popup_window):
    """读取报告弹窗顶部显示路径与 JSON 正文，核验打开的是本次审查报告。"""
    if popup_window is None:
        return {"exists": False, "displayed_path": "", "parsed_json": None}
    try:
        if not popup_window.winfo_exists():
            return {"exists": False, "displayed_path": "", "parsed_json": None}
    except tk.TclError:
        return {"exists": False, "displayed_path": "", "parsed_json": None}

    displayed_path = ""
    raw_text = ""
    for child in _walk_widgets(popup_window):
        if isinstance(child, ttk.Label) and not displayed_path:
            displayed_path = str(child.cget("text") or "").strip()
        elif isinstance(child, tk.Text) and not raw_text:
            raw_text = child.get("1.0", tk.END).strip()

    parsed = None
    if raw_text:
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            parsed = None
    return {
        "exists": True,
        "title": popup_window.title(),
        "displayed_path": displayed_path,
        "parsed_json": parsed,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", default=None, help="嘉立创专业版 CLI 路径，默认从 PATH 查找")
    parser.add_argument("--sample-dir", type=Path, default=None, help="已下载的同版本公开电子徽章样例目录")
    parser.add_argument("--capture-screenshots", action="store_true", help="截取桌面审查窗口实机结果图")
    options = parser.parse_args()

    manifest = read_json(MANIFEST_PATH)
    expected_files = manifest["files"]
    if options.sample_dir is not None:
        loaded = verify_local_sample(options.sample_dir, expected_files)
    else:
        loaded = download_official_sample(manifest)
    cli = resolve_cli(options.cli)
    base_contract = read_json(RULE_PATH)
    u2_rule_sha = sha256(RULE_PATH.read_bytes()).hexdigest()

    run_dir = ARCHIVE / ("桌面独立审查验收-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    baseline_dir = run_dir / "公开样例基线"
    native_compliant_candidate_dir = run_dir / "嘉立创原生保存合规候选"
    native_write_evidence_dir = run_dir / "嘉立创原生写入证据"
    missed_candidate_dir = run_dir / "漏改候选_未修改U2说明"
    script_compliant_candidate_dir = run_dir / "候选_U2说明已达标"
    c1_deleted_candidate_dir = run_dir / "错误候选_目标达成但额外删除C1"

    native_pass_review_dir = run_dir / "实机1_嘉立创原生合规审查"
    missed_review_dir = run_dir / "实机2_漏改审查"
    rule_swap_review_dir = run_dir / "实机3_规则中途变更审查"
    c1_review_dir = run_dir / "实机4_C1越权审查"
    screenshot_dir = run_dir / "实机截图"
    run_dir.mkdir(parents=True)
    print(run_dir, flush=True)

    # 1. 准备经清单校验的公开电子徽章基线（5 个文件）。
    baseline_hashes_before = materialize_sample(baseline_dir, loaded, expected_files)

    # 2. 用真实嘉立创EDA原生修改、保存并关闭生成合规候选，留存原生回执与前后指纹。
    shutil.copytree(baseline_dir, native_compliant_candidate_dir)
    native_write = native_modify_attribute(
        cli,
        native_compliant_candidate_dir,
        base_contract["designator"],
        base_contract["field"],
        base_contract["after"],
        native_write_evidence_dir,
    )
    write_json(native_write_evidence_dir / "native_write_summary.json", native_write)
    native_compliant_hashes_before = compute_manifest(native_compliant_candidate_dir)
    baseline_after_native_prep = compute_manifest(baseline_dir)

    # 3. 准备独立的漏改候选目录（完整复制基线，5 个文件与基线逐一一致，路径相互独立）。
    shutil.copytree(baseline_dir, missed_candidate_dir)
    missed_hashes_before = compute_manifest(missed_candidate_dir)

    # 4. 保留规则中途变更与 C1 越权各自独立的测试数据（均动态解析内部 ID）。
    _, _, target_attr, _ = resolve_attribute(baseline_dir, base_contract["designator"], base_contract["field"])
    c1_component = resolve_component(baseline_dir, "C1")

    shutil.copytree(baseline_dir, script_compliant_candidate_dir)
    inject(script_compliant_candidate_dir, {"kind": "schematic", "edit": [*target_attr, {"value": base_contract["after"]}]})
    script_compliant_hashes_before = compute_manifest(script_compliant_candidate_dir)

    shutil.copytree(script_compliant_candidate_dir, c1_deleted_candidate_dir)
    inject(c1_deleted_candidate_dir, {"kind": "schematic", "edit": [*c1_component, None], "remove_children": True})
    c1_deleted_hashes_before = compute_manifest(c1_deleted_candidate_dir)

    baseline_eprj = next(baseline_dir.glob("*.eprj3"))
    native_compliant_eprj = next(native_compliant_candidate_dir.glob("*.eprj3"))
    missed_eprj = next(missed_candidate_dir.glob("*.eprj3"))
    script_compliant_eprj = next(script_compliant_candidate_dir.glob("*.eprj3"))
    c1_deleted_eprj = next(c1_deleted_candidate_dir.glob("*.eprj3"))

    # 临时规则文件：初始把目标设为候选尚未达到的值；快照写入后立刻改为候选已达到的值。
    temp_rule_path = run_dir / "临时规则_中途变更测试.json"
    initial_unreached_rule = {
        "version": 1,
        "designator": base_contract["designator"],
        "field": base_contract["field"],
        "before": base_contract["before"],
        "after": base_contract["before"] + " [快照锁存测试-候选尚未达成目标]",
    }
    write_json(temp_rule_path, initial_unreached_rule)
    initial_rule_sha = sha256(temp_rule_path.read_bytes()).hexdigest()

    _enable_windows_dpi_awareness()
    root = tk.Tk()
    if not options.capture_screenshots:
        try:
            root.attributes("-alpha", 0.0)
        except tk.TclError:
            pass
    screenshots = {}
    try:
        # 清空环境变量：验证独立审查全程不依赖 DeepSeek API 密钥。
        app = BoardGuardDesktopApp(root, cli=cli, env={})
        root.update_idletasks()
        root.update()

        # =====================================================================
        # 实机 1：从主窗口点击「审查已有改版」，审查嘉立创原生保存合规候选（PASS）
        # =====================================================================
        app.open_review_btn.invoke()
        root.update_idletasks()
        root.update()
        dlg = app._review_dialog
        assert dlg is not None and dlg.window.winfo_exists(), "点击主窗口「审查已有改版」未能打开审查小窗口"

        dlg.baseline_var.set(str(baseline_eprj))
        dlg.candidate_var.set(str(native_compliant_eprj))
        dlg.rule_var.set(str(RULE_PATH))
        dlg.review_fn = lambda **kw: run_standalone_review(output_dir=native_pass_review_dir, **kw)
        root.update_idletasks()
        root.update()

        dlg.start_btn.invoke()
        assert dlg._running, "点击「开始审查」未能启动实机 1（嘉立创原生合规审查）"
        assert not dlg.start_review(), "运行中应禁止重复提交"
        _wait_dialog_idle(root, dlg)

        if options.capture_screenshots:
            dlg.window.deiconify()
            dlg.window.lift()
            screenshots["review_pass_native_compliant"] = _capture_tk_window_png(
                dlg.window, screenshot_dir / "01_桌面独立审查_嘉立创原生合规通过.png"
            )

        res_pass = dlg._last_result
        report_pass_path = Path(res_pass["report_path"]) if res_pass and res_pass.get("report_path") else None
        report_pass = read_json(report_pass_path) if report_pass_path and report_pass_path.is_file() else {}
        pass_verdict_label = dlg.verdict_var.get()
        pass_stage_label = dlg.stage_badge_var.get()
        pass_window_text = dlg.result_text.get("1.0", tk.END)
        pass_view_btn_state = str(dlg.view_report_btn.cget("state"))
        pass_open_dir_btn_state = str(dlg.open_dir_btn.cget("state"))
        pass_displayed_dir = dlg.report_dir_var.get()

        # 点击「查看验收报告」，确认打开的是本次合规审查的报告。
        dlg.view_report_btn.invoke()
        root.update_idletasks()
        root.update()
        pass_report_popup = _inspect_report_popup(dlg._report_window)
        if options.capture_screenshots and pass_report_popup["exists"]:
            dlg._report_window.deiconify()
            dlg._report_window.lift()
            screenshots["review_pass_report_popup"] = _capture_tk_window_png(
                dlg._report_window, screenshot_dir / "01b_桌面独立审查_合规验收报告弹窗.png"
            )

        baseline_after_pass = compute_manifest(baseline_dir)
        native_compliant_after_pass = compute_manifest(native_compliant_candidate_dir)
        pass_snapshot_path = Path(res_pass["contract_snapshot_path"]) if res_pass else None
        pass_snapshot_disk_sha = (
            sha256(pass_snapshot_path.read_bytes()).hexdigest()
            if pass_snapshot_path and pass_snapshot_path.is_file()
            else ""
        )

        # =====================================================================
        # 实机 2：漏改案例（独立目录、5 文件与基线一致；切输入先清旧结果并关旧弹窗）
        # =====================================================================
        dlg.review_fn = lambda **kw: run_standalone_review(output_dir=missed_review_dir, **kw)
        dlg.candidate_var.set(str(missed_eprj))
        root.update_idletasks()
        root.update()
        cleared_after_pass_switch = (
            dlg.verdict_var.get() == "待重新审查"
            and dlg.report_dir_var.get() == "-"
            and str(dlg.view_report_btn.cget("state")) == "disabled"
            and str(dlg.open_dir_btn.cget("state")) == "disabled"
            and dlg._report_window is None
        )

        dlg.start_btn.invoke()
        assert dlg._running, "点击「开始审查」未能启动实机 2（漏改案例）"
        assert not dlg.start_review(), "运行中应禁止重复提交"
        _wait_dialog_idle(root, dlg)

        if options.capture_screenshots:
            dlg.window.deiconify()
            dlg.window.lift()
            screenshots["review_fail_missed_edit"] = _capture_tk_window_png(
                dlg.window, screenshot_dir / "02_桌面独立审查_漏改未达到目标.png"
            )

        res_missed = dlg._last_result
        report_missed_path = Path(res_missed["report_path"]) if res_missed and res_missed.get("report_path") else None
        report_missed = read_json(report_missed_path) if report_missed_path and report_missed_path.is_file() else {}
        missed_verdict_label = dlg.verdict_var.get()
        missed_stage_label = dlg.stage_badge_var.get()
        missed_window_text = dlg.result_text.get("1.0", tk.END)
        missed_view_btn_state = str(dlg.view_report_btn.cget("state"))
        missed_open_dir_btn_state = str(dlg.open_dir_btn.cget("state"))
        missed_displayed_dir = dlg.report_dir_var.get()

        # 点击「查看验收报告」，确认打开的是本次漏改任务的报告。
        dlg.view_report_btn.invoke()
        root.update_idletasks()
        root.update()
        missed_report_popup = _inspect_report_popup(dlg._report_window)
        if options.capture_screenshots and missed_report_popup["exists"]:
            dlg._report_window.deiconify()
            dlg._report_window.lift()
            screenshots["review_missed_report_popup"] = _capture_tk_window_png(
                dlg._report_window, screenshot_dir / "02b_桌面独立审查_漏改验收报告弹窗.png"
            )

        baseline_after_missed = compute_manifest(baseline_dir)
        missed_after_missed = compute_manifest(missed_candidate_dir)
        missed_snapshot_path = Path(res_missed["contract_snapshot_path"]) if res_missed else None
        missed_snapshot_disk_sha = (
            sha256(missed_snapshot_path.read_bytes()).hexdigest()
            if missed_snapshot_path and missed_snapshot_path.is_file()
            else ""
        )

        # =====================================================================
        # 实机 3：规则中途变更（切换输入清空漏改结果并关闭旧报告弹窗）
        # =====================================================================
        mutated_info = {"done": False, "mutated_sha": ""}

        def _mutate_original_rule_after_snapshot(snapshot_path, snapshot_sha):
            assert snapshot_sha == initial_rule_sha
            assert snapshot_path.is_file()
            write_json(temp_rule_path, base_contract)
            mutated_info["done"] = True
            mutated_info["mutated_sha"] = sha256(temp_rule_path.read_bytes()).hexdigest()

        dlg.review_fn = lambda **kw: run_standalone_review(
            output_dir=rule_swap_review_dir,
            on_snapshot_written=_mutate_original_rule_after_snapshot,
            **kw,
        )
        dlg.candidate_var.set(str(script_compliant_eprj))
        dlg.rule_var.set(str(temp_rule_path))
        root.update_idletasks()
        root.update()
        cleared_after_missed_switch = (
            dlg.verdict_var.get() == "待重新审查"
            and dlg.report_dir_var.get() == "-"
            and str(dlg.view_report_btn.cget("state")) == "disabled"
            and str(dlg.open_dir_btn.cget("state")) == "disabled"
            and dlg._report_window is None
        )

        assert dlg.start_review(), "未能启动实机 3（规则中途变更）"
        assert not dlg.start_review(), "运行中应禁止重复提交"
        _wait_dialog_idle(root, dlg)

        res_swap = dlg._last_result
        report_swap_path = Path(res_swap["report_path"])
        report_swap = read_json(report_swap_path)
        swap_window_text = dlg.result_text.get("1.0", tk.END)
        baseline_after_swap = compute_manifest(baseline_dir)
        script_compliant_after_swap = compute_manifest(script_compliant_candidate_dir)

        # =====================================================================
        # 实机 4：C1 越权负例（公开电子徽章基线 + U2 规则 + 额外删除 C1 候选）
        # =====================================================================
        dlg.review_fn = lambda **kw: run_standalone_review(output_dir=c1_review_dir, **kw)
        dlg.candidate_var.set(str(c1_deleted_eprj))
        dlg.rule_var.set(str(RULE_PATH))
        root.update_idletasks()
        root.update()
        cleared_after_swap_switch = (
            dlg.verdict_var.get() == "待重新审查"
            and dlg.report_dir_var.get() == "-"
            and str(dlg.view_report_btn.cget("state")) == "disabled"
            and str(dlg.open_dir_btn.cget("state")) == "disabled"
        )

        assert dlg.start_review(), "未能启动实机 4（C1 越权负例）"
        _wait_dialog_idle(root, dlg)

        if options.capture_screenshots:
            dlg.window.deiconify()
            dlg.window.lift()
            screenshots["review_fail_c1_removed"] = _capture_tk_window_png(
                dlg.window, screenshot_dir / "03_桌面独立审查_额外删除C1.png"
            )

        res_c1 = dlg._last_result
        report_c1_path = Path(res_c1["report_path"])
        report_c1 = read_json(report_c1_path)
        c1_window_text = dlg.result_text.get("1.0", tk.END)
        baseline_after_c1 = compute_manifest(baseline_dir)
        c1_deleted_after_c1 = compute_manifest(c1_deleted_candidate_dir)

        # =====================================================================
        # 场景 5：模拟嘉立创读回失败 -> 窗口显示「证据不足」
        # =====================================================================
        dlg.review_fn = lambda **kw: run_standalone_review(
            output_dir=run_dir / "模拟读回失败证据",
            verifier_fn=lambda **_: (_ for _ in ()).throw(
                BoardGuardError("VERIFIER_NO_REPORT", "模拟嘉立创读回失败：客户端连接中断", exit_code=2)
            ),
            **kw,
        )
        assert dlg.start_review(), "未能启动模拟读回失败测试"
        _wait_dialog_idle(root, dlg)
        readback_fail_ok = (
            dlg.verdict_var.get() == "证据不足"
            and dlg.stage_badge_var.get() == "证据不足"
            and "证据不足" in dlg.result_text.get("1.0", tk.END)
        )

        pass_report_popup_matches_this_review = (
            pass_report_popup["exists"]
            and report_pass_path is not None
            and bool(pass_report_popup["displayed_path"])
            and Path(pass_report_popup["displayed_path"]).resolve() == report_pass_path.resolve()
            and pass_report_popup["parsed_json"] == report_pass
        )
        missed_report_popup_matches_this_review = (
            missed_report_popup["exists"]
            and report_missed_path is not None
            and bool(missed_report_popup["displayed_path"])
            and Path(missed_report_popup["displayed_path"]).resolve() == report_missed_path.resolve()
            and missed_report_popup["parsed_json"] == report_missed
        )

        checks = {
            # 实机 1：嘉立创原生保存合规通过
            "native_prep_saved_ok": (
                native_write.get("invoke_result") == {"ok": True, "saved": True}
                and baseline_after_native_prep == baseline_hashes_before == expected_files
                and len(native_compliant_hashes_before) == 5
            ),
            "pass_verdict_and_exit_zero": (
                res_pass is not None
                and res_pass.get("verdict") == "PASS"
                and res_pass.get("exit_code") == 0
                and report_pass.get("status") == "PASS"
                and report_pass.get("findings") == []
            ),
            "pass_target_exact_match": (
                report_pass.get("target", {}).get("actual")
                == report_pass.get("target", {}).get("expected")
                == base_contract["after"]
            ),
            "pass_no_overreach_protected_or_drc_issues": (
                report_pass.get("unapproved_native_changes") == {}
                and report_pass.get("changed_protected_files") == []
                and report_pass.get("new_schematic_drc_issues") == []
            ),
            "pass_rule_sha_matches_snapshot": (
                report_pass.get("contract_sha256")
                == res_pass.get("contract_snapshot_sha256")
                == pass_snapshot_disk_sha
                == u2_rule_sha
            ),
            "pass_window_shows_pass_and_target_reached": (
                pass_verdict_label == "审查通过"
                and pass_stage_label == "审查通过"
                and "审查通过" in pass_window_text
                and "U2 的说明已达到目标" in pass_window_text
            ),
            "pass_view_report_opens_this_review_report": (
                pass_view_btn_state == "normal" and pass_report_popup_matches_this_review
            ),
            "pass_open_dir_button_enabled_and_matches": (
                pass_open_dir_btn_state == "normal"
                and Path(pass_displayed_dir).resolve() == native_pass_review_dir.resolve()
                and native_pass_review_dir.is_dir()
            ),
            "pass_baseline_and_candidate_five_files_preserved": (
                baseline_after_pass == baseline_hashes_before == expected_files
                and native_compliant_after_pass == native_compliant_hashes_before
                and len(baseline_after_pass) == 5
                and len(native_compliant_after_pass) == 5
            ),
            # 切入漏改案前清空旧合规状态与旧报告弹窗
            "input_change_cleared_pass_and_closed_report": cleared_after_pass_switch,
            # 实机 2：漏改案例
            "missed_distinct_dirs_and_five_identical_files": (
                baseline_dir.resolve() != missed_candidate_dir.resolve()
                and missed_hashes_before == baseline_hashes_before == expected_files
                and len(missed_hashes_before) == 5
            ),
            "missed_verdict_fail_exit_one_sole_finding": (
                res_missed is not None
                and res_missed.get("verdict") == "FAIL"
                and res_missed.get("exit_code") == 1
                and report_missed.get("status") == "FAIL"
                and report_missed.get("findings") == ["目标未达成"]
            ),
            "missed_target_actual_equals_old_expected_equals_new": (
                report_missed.get("target", {}).get("actual") == base_contract["before"]
                and report_missed.get("target", {}).get("expected") == base_contract["after"]
                and report_missed.get("target", {}).get("before") == base_contract["before"]
            ),
            "missed_no_extra_design_protected_or_drc_changes": (
                report_missed.get("native_changes") == {}
                and report_missed.get("unapproved_native_changes") == {}
                and report_missed.get("changed_files") == []
                and report_missed.get("changed_protected_files") == []
                and report_missed.get("new_schematic_drc_issues") == []
            ),
            "missed_rule_sha_matches_snapshot": (
                report_missed.get("contract_sha256")
                == res_missed.get("contract_snapshot_sha256")
                == missed_snapshot_disk_sha
                == u2_rule_sha
            ),
            "missed_window_shows_verdict_target_expected_and_actual": (
                missed_verdict_label == "审查未通过"
                and missed_stage_label == "审查未通过"
                and "审查未通过" in missed_window_text
                and "U2 的说明未达到目标" in missed_window_text
                and f"期望值：{base_contract['after']}" in missed_window_text
                and f"实际读回值：{base_contract['before']}" in missed_window_text
            ),
            "missed_view_report_opens_this_review_report": (
                missed_view_btn_state == "normal" and missed_report_popup_matches_this_review
            ),
            "missed_open_dir_button_enabled_and_matches": (
                missed_open_dir_btn_state == "normal"
                and Path(missed_displayed_dir).resolve() == missed_review_dir.resolve()
                and missed_review_dir.is_dir()
            ),
            "missed_baseline_and_candidate_five_files_preserved": (
                baseline_after_missed == baseline_hashes_before == expected_files
                and missed_after_missed == missed_hashes_before == expected_files
                and len(baseline_after_missed) == 5
                and len(missed_after_missed) == 5
            ),
            # 切入规则中途变更前清空漏改状态与旧报告弹窗
            "input_change_cleared_missed_and_closed_report": cleared_after_missed_switch,
            # 实机 3：规则中途变更
            "swap_original_rule_mutated_mid_flight": (
                mutated_info["done"] and mutated_info["mutated_sha"] != initial_rule_sha
            ),
            "swap_exit_code_is_one": res_swap["exit_code"] == 1,
            "swap_report_status_fail": report_swap.get("status") == "FAIL",
            "swap_findings_target_not_reached": "目标未达成" in (report_swap.get("findings") or []),
            "swap_report_sha_matches_initial_snapshot": (
                report_swap.get("contract_sha256") == initial_rule_sha == res_swap["contract_snapshot_sha256"]
            ),
            "swap_window_shows_unreached": "审查未通过" in swap_window_text and "U2 的说明未达到目标" in swap_window_text,
            "swap_baseline_and_candidate_preserved": (
                baseline_after_swap == baseline_hashes_before == expected_files
                and script_compliant_after_swap == script_compliant_hashes_before
            ),
            "input_change_cleared_swap_result": cleared_after_swap_switch,
            # 实机 4：C1 越权
            "c1_exit_code_is_one": res_c1["exit_code"] == 1,
            "c1_report_status_fail": report_c1.get("status") == "FAIL",
            "c1_target_reached": (
                report_c1.get("target", {}).get("actual")
                == report_c1.get("target", {}).get("expected")
                == base_contract["after"]
            ),
            "c1_overreach_contains_c1": "C1" in (report_c1.get("unapproved_native_changes") or {}).get("removed", []),
            "c1_window_shows_all_required_phrases": (
                "审查未通过" in c1_window_text
                and "U2 的说明已达到目标" in c1_window_text
                and "额外删除了 C1" in c1_window_text
            ),
            "c1_baseline_and_candidate_preserved": (
                baseline_after_c1 == baseline_hashes_before == expected_files
                and c1_deleted_after_c1 == c1_deleted_hashes_before
                and len(baseline_after_c1) == 5
                and len(c1_deleted_after_c1) == 5
            ),
            # 场景 5：模拟读回失败
            "simulated_readback_failure_shows_unknown": readback_fail_ok,
        }
        passed = all(checks.values())
        summary_path = run_dir / "桌面独立审查验收汇总.json"
        write_json(
            summary_path,
            {
                "passed": passed,
                "native_compliant_preparation": {
                    "baseline_dir": str(baseline_dir),
                    "candidate_dir": str(native_compliant_candidate_dir),
                    "native_write_evidence_dir": str(native_write_evidence_dir),
                    "native_write_summary_path": str(native_write_evidence_dir / "native_write_summary.json"),
                    "native_write": native_write,
                    "baseline_hashes_before": baseline_hashes_before,
                    "candidate_hashes_before": native_compliant_hashes_before,
                },
                "case_1_native_compliant_pass": {
                    "baseline_eprj": str(baseline_eprj),
                    "candidate_eprj": str(native_compliant_eprj),
                    "rule_path": str(RULE_PATH),
                    "rule_sha256": u2_rule_sha,
                    "snapshot_path": res_pass["contract_snapshot_path"],
                    "snapshot_sha256": pass_snapshot_disk_sha,
                    "report_path": str(report_pass_path) if report_pass_path else "",
                    "review_summary_path": str(native_pass_review_dir / "独立审查摘要.json"),
                    "exit_code": res_pass["exit_code"],
                    "report_status": report_pass.get("status"),
                    "findings": report_pass.get("findings"),
                    "target": report_pass.get("target"),
                    "unapproved_native_changes": report_pass.get("unapproved_native_changes"),
                    "changed_protected_files": report_pass.get("changed_protected_files"),
                    "new_schematic_drc_issues": report_pass.get("new_schematic_drc_issues"),
                    "target_save_metadata": report_pass.get("target_save_metadata"),
                    "window_verdict_label": pass_verdict_label,
                    "window_stage_label": pass_stage_label,
                    "view_report_btn_state": pass_view_btn_state,
                    "open_dir_btn_state": pass_open_dir_btn_state,
                    "opened_report_popup_path": pass_report_popup["displayed_path"],
                    "opened_report_popup_matches_this_review": pass_report_popup_matches_this_review,
                    "baseline_file_count": len(baseline_after_pass),
                    "candidate_file_count": len(native_compliant_after_pass),
                    "baseline_hashes_after": baseline_after_pass,
                    "candidate_hashes_after": native_compliant_after_pass,
                    "baseline_preserved": baseline_after_pass == baseline_hashes_before == expected_files,
                    "candidate_preserved": native_compliant_after_pass == native_compliant_hashes_before,
                },
                "case_2_missed_edit": {
                    "baseline_dir": str(baseline_dir),
                    "candidate_dir": str(missed_candidate_dir),
                    "baseline_eprj": str(baseline_eprj),
                    "candidate_eprj": str(missed_eprj),
                    "rule_path": str(RULE_PATH),
                    "rule_sha256": u2_rule_sha,
                    "distinct_directories": baseline_dir.resolve() != missed_candidate_dir.resolve(),
                    "snapshot_path": res_missed["contract_snapshot_path"],
                    "snapshot_sha256": missed_snapshot_disk_sha,
                    "report_path": str(report_missed_path) if report_missed_path else "",
                    "review_summary_path": str(missed_review_dir / "独立审查摘要.json"),
                    "exit_code": res_missed["exit_code"],
                    "report_status": report_missed.get("status"),
                    "findings": report_missed.get("findings"),
                    "target": report_missed.get("target"),
                    "native_changes": report_missed.get("native_changes"),
                    "unapproved_native_changes": report_missed.get("unapproved_native_changes"),
                    "changed_files": report_missed.get("changed_files"),
                    "changed_protected_files": report_missed.get("changed_protected_files"),
                    "new_schematic_drc_issues": report_missed.get("new_schematic_drc_issues"),
                    "window_verdict_label": missed_verdict_label,
                    "window_stage_label": missed_stage_label,
                    "view_report_btn_state": missed_view_btn_state,
                    "open_dir_btn_state": missed_open_dir_btn_state,
                    "opened_report_popup_path": missed_report_popup["displayed_path"],
                    "opened_report_popup_matches_this_review": missed_report_popup_matches_this_review,
                    "baseline_file_count": len(baseline_after_missed),
                    "candidate_file_count": len(missed_after_missed),
                    "baseline_hashes_before": baseline_hashes_before,
                    "baseline_hashes_after": baseline_after_missed,
                    "candidate_hashes_before": missed_hashes_before,
                    "candidate_hashes_after": missed_after_missed,
                    "baseline_preserved": baseline_after_missed == baseline_hashes_before == expected_files,
                    "candidate_preserved": missed_after_missed == missed_hashes_before == expected_files,
                },
                "case_3_rule_mutated_mid_flight": {
                    "initial_rule_sha256": initial_rule_sha,
                    "mutated_original_rule_sha256": mutated_info["mutated_sha"],
                    "snapshot_path": res_swap["contract_snapshot_path"],
                    "report_path": str(report_swap_path),
                    "review_summary_path": str(rule_swap_review_dir / "独立审查摘要.json"),
                    "exit_code": res_swap["exit_code"],
                    "report_status": report_swap.get("status"),
                    "findings": report_swap.get("findings"),
                    "target": report_swap.get("target"),
                    "baseline_preserved": baseline_after_swap == baseline_hashes_before == expected_files,
                    "candidate_preserved": script_compliant_after_swap == script_compliant_hashes_before,
                },
                "case_4_c1_overreach": {
                    "snapshot_path": res_c1["contract_snapshot_path"],
                    "report_path": str(report_c1_path),
                    "review_summary_path": str(c1_review_dir / "独立审查摘要.json"),
                    "exit_code": res_c1["exit_code"],
                    "report_status": report_c1.get("status"),
                    "target": report_c1.get("target"),
                    "unapproved_native_changes": report_c1.get("unapproved_native_changes"),
                    "baseline_file_count": len(baseline_after_c1),
                    "candidate_file_count": len(c1_deleted_after_c1),
                    "baseline_preserved": baseline_after_c1 == baseline_hashes_before == expected_files,
                    "candidate_preserved": c1_deleted_after_c1 == c1_deleted_hashes_before,
                },
                "case_5_simulated_readback_failure": {
                    "passed": readback_fail_ok,
                    "verdict_label": dlg.verdict_var.get(),
                    "stage_label": dlg.stage_badge_var.get(),
                },
                "screenshots": screenshots,
                "checks": checks,
            },
        )
        print(f"{'PASS' if passed else 'FAIL'}  {summary_path}", flush=True)
        return 0 if passed else 1
    finally:
        if root.winfo_exists():
            root.destroy()


if __name__ == "__main__":
    raise SystemExit(main())
