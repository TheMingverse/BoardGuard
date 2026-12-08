"""BoardGuard 桌面独立审查（第一轮 + 规则快照加固）真实嘉立创EDA验收脚本。

执行两项真实嘉立创EDA桌面审查验证：
1. 规则中途变更实机验证：初始临时规则把目标设为候选尚未达到的值；快照落盘后立即改写原规则文件为
   候选已达到的值；真实嘉立创EDA重开读回后仍按最初快照判定「目标未达成」（FAIL，退出码 1）。
2. C1 越权负例实机验证：使用公开电子徽章基线、U2说明字段验收规则.json 与「目标达成但额外删除 C1」
   候选副本，确认窗口显示「审查未通过」「U2 的说明已达到目标」「额外删除了 C1」，双工程指纹全部一致。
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

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
CORE_TOOLS = REPO_ROOT / "核心工具"
if str(CORE_TOOLS) not in sys.path:
    sys.path.insert(0, str(CORE_TOOLS))

from boardguard.adapters.easyeda import resolve_cli  # noqa: E402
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

    run_dir = ARCHIVE / ("桌面独立审查验收-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    baseline_dir = run_dir / "公开样例基线"
    compliant_candidate_dir = run_dir / "候选_U2说明已达标"
    c1_deleted_candidate_dir = run_dir / "错误候选_目标达成但额外删除C1"
    rule_swap_review_dir = run_dir / "实机1_规则中途变更审查"
    c1_review_dir = run_dir / "实机2_C1越权审查"
    screenshot_dir = run_dir / "实机截图"
    run_dir.mkdir(parents=True)
    print(run_dir, flush=True)

    # 准备经校验的基线及两份测试候选（均在脚本中动态定位内部 ID）。
    baseline_hashes_before = materialize_sample(baseline_dir, loaded, expected_files)
    _, _, target_attr, _ = resolve_attribute(baseline_dir, base_contract["designator"], base_contract["field"])
    c1_component = resolve_component(baseline_dir, "C1")

    shutil.copytree(baseline_dir, compliant_candidate_dir)
    inject(compliant_candidate_dir, {"kind": "schematic", "edit": [*target_attr, {"value": base_contract["after"]}]})
    compliant_hashes_before = compute_manifest(compliant_candidate_dir)

    shutil.copytree(compliant_candidate_dir, c1_deleted_candidate_dir)
    inject(c1_deleted_candidate_dir, {"kind": "schematic", "edit": [*c1_component, None], "remove_children": True})
    c1_deleted_hashes_before = compute_manifest(c1_deleted_candidate_dir)

    baseline_eprj = next(baseline_dir.glob("*.eprj3"))
    compliant_eprj = next(compliant_candidate_dir.glob("*.eprj3"))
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
        # 清空环境变量：验证独立审查不依赖 DeepSeek API 密钥。
        app = BoardGuardDesktopApp(root, cli=cli, env={})
        root.update_idletasks()
        root.update()

        # =====================================================================
        # 实机 1：规则中途变更（启动并落盘快照后改写原规则，真实嘉立创仍按快照判 FAIL）
        # =====================================================================
        mutated_info = {"done": False, "mutated_sha": ""}

        def _mutate_original_rule_after_snapshot(snapshot_path, snapshot_sha):
            assert snapshot_sha == initial_rule_sha
            assert snapshot_path.is_file()
            write_json(temp_rule_path, base_contract)
            mutated_info["done"] = True
            mutated_info["mutated_sha"] = sha256(temp_rule_path.read_bytes()).hexdigest()

        dlg = app.open_review_dialog(
            initial_baseline=str(baseline_eprj),
            initial_candidate=str(compliant_eprj),
            initial_rule=str(temp_rule_path),
        )
        dlg.review_fn = lambda **kw: run_standalone_review(
            output_dir=rule_swap_review_dir,
            on_snapshot_written=_mutate_original_rule_after_snapshot,
            **kw,
        )
        assert dlg.start_review(), "未能启动实机 1（规则中途变更）"
        assert not dlg.start_review(), "运行中应禁止重复提交"
        _wait_dialog_idle(root, dlg)

        res_swap = dlg._last_result
        report_swap_path = Path(res_swap["report_path"])
        report_swap = read_json(report_swap_path)
        swap_window_text = dlg.result_text.get("1.0", tk.END)
        baseline_after_swap = compute_manifest(baseline_dir)
        compliant_after_swap = compute_manifest(compliant_candidate_dir)

        # =====================================================================
        # 实机 2：C1 越权负例（公开电子徽章基线 + U2 规则 + 额外删除 C1 候选）
        # =====================================================================
        dlg.review_fn = lambda **kw: run_standalone_review(output_dir=c1_review_dir, **kw)
        dlg.candidate_var.set(str(c1_deleted_eprj))
        dlg.rule_var.set(str(RULE_PATH))
        root.update_idletasks()
        root.update()
        # 切换输入后旧结果必须已自动清空。
        cleared_after_switch = (
            dlg.verdict_var.get() == "待重新审查"
            and dlg.report_dir_var.get() == "-"
            and str(dlg.view_report_btn.cget("state")) == "disabled"
            and str(dlg.open_dir_btn.cget("state")) == "disabled"
        )

        assert dlg.start_review(), "未能启动实机 2（C1 越权负例）"
        _wait_dialog_idle(root, dlg)

        if options.capture_screenshots:
            dlg.window.deiconify()
            dlg.window.lift()
            screenshots["review_fail_c1_removed"] = _capture_tk_window_png(
                dlg.window, screenshot_dir / "01_桌面独立审查_额外删除C1.png"
            )

        res_c1 = dlg._last_result
        report_c1_path = Path(res_c1["report_path"])
        report_c1 = read_json(report_c1_path)
        c1_window_text = dlg.result_text.get("1.0", tk.END)
        baseline_after_c1 = compute_manifest(baseline_dir)
        c1_deleted_after_c1 = compute_manifest(c1_deleted_candidate_dir)

        # 附带验证模拟嘉立创读回失败 -> 窗口显示「证据不足」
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

        checks = {
            # 实机 1：规则中途变更
            "swap_original_rule_mutated_mid_flight": mutated_info["done"]
            and mutated_info["mutated_sha"] != initial_rule_sha,
            "swap_exit_code_is_one": res_swap["exit_code"] == 1,
            "swap_report_status_fail": report_swap.get("status") == "FAIL",
            "swap_findings_target_not_reached": "目标未达成" in (report_swap.get("findings") or []),
            "swap_report_sha_matches_initial_snapshot": report_swap.get("contract_sha256")
            == initial_rule_sha
            == res_swap["contract_snapshot_sha256"],
            "swap_window_shows_unreached": "审查未通过" in swap_window_text and "U2 的说明未达到目标" in swap_window_text,
            "swap_baseline_and_candidate_preserved": baseline_after_swap == baseline_hashes_before == expected_files
            and compliant_after_swap == compliant_hashes_before,
            # 输入变更自动清空
            "input_change_cleared_old_result": cleared_after_switch,
            # 实机 2：C1 越权
            "c1_exit_code_is_one": res_c1["exit_code"] == 1,
            "c1_report_status_fail": report_c1.get("status") == "FAIL",
            "c1_target_reached": report_c1.get("target", {}).get("actual")
            == report_c1.get("target", {}).get("expected")
            == base_contract["after"],
            "c1_overreach_contains_c1": "C1" in (report_c1.get("unapproved_native_changes") or {}).get("removed", []),
            "c1_window_shows_all_required_phrases": "审查未通过" in c1_window_text
            and "U2 的说明已达到目标" in c1_window_text
            and "额外删除了 C1" in c1_window_text,
            "c1_baseline_and_candidate_preserved": baseline_after_c1 == baseline_hashes_before == expected_files
            and c1_deleted_after_c1 == c1_deleted_hashes_before
            and len(baseline_after_c1) == 5
            and len(c1_deleted_after_c1) == 5,
            "simulated_readback_failure_shows_unknown": readback_fail_ok,
        }
        passed = all(checks.values())
        summary_path = run_dir / "桌面独立审查验收汇总.json"
        write_json(
            summary_path,
            {
                "passed": passed,
                "case_1_rule_mutated_mid_flight": {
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
                    "candidate_preserved": compliant_after_swap == compliant_hashes_before,
                },
                "case_2_c1_overreach": {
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
