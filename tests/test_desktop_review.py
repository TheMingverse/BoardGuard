"""BoardGuard 桌面「审查已有改版」独立审查离线单元测试。"""

from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
import tkinter as tk
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from boardguard.core.errors import BoardGuardError
from boardguard.core.project import compute_manifest
from boardguard.desktop.app import BoardGuardDesktopApp
from boardguard.workflow.review import run_standalone_review
from tests.test_phase_a_unit import _create_synthetic_project, _make_verified_cli_sentinel


def _wait_dialog_idle(root, dialog, timeout=8.0):
    deadline = time.time() + timeout
    while dialog._running and time.time() < deadline:
        root.update()
        time.sleep(0.02)
    root.update_idletasks()
    root.update()
    if dialog._running:
        raise AssertionError("独立审查后台任务超时未完成")


def _write_rule(path, *, designator="U2", field="Description", before="旧说明", after="新说明"):
    rule = {
        "version": 1,
        "designator": designator,
        "field": field,
        "before": before,
        "after": after,
    }
    path.write_text(json.dumps(rule, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def _attach_contract_snapshot_fields(report, contract_path):
    """按独立验收器真实格式为模拟报告补齐 contract 与 contract_sha256。"""
    raw = Path(contract_path).read_bytes()
    report["contract"] = json.loads(raw.decode("utf-8-sig"))
    report["contract_sha256"] = sha256(raw).hexdigest()
    return report


class DesktopStandaloneReviewTests(unittest.TestCase):
    def test_review_entry_no_deepseek_key_and_dynamic_report_rendering(self):
        with TemporaryDirectory(prefix="BoardGuard-独立审查动态展示-") as tmp:
            tmp_dir = Path(tmp)
            baseline = _create_synthetic_project(tmp_dir / "base")
            candidate = _create_synthetic_project(tmp_dir / "cand")
            sentinel, _ = _make_verified_cli_sentinel(tmp_dir)
            rule_u2 = _write_rule(tmp_dir / "rule_u2.json", designator="U2", before="原U2说明", after="新U2说明")
            rule_r6 = _write_rule(tmp_dir / "rule_r6.json", designator="R6", before="原R6说明", after="新R6说明")
            rule_r2 = _write_rule(tmp_dir / "rule_r2.json", designator="R2", before="原R2说明", after="新R2说明")
            rule_c2 = _write_rule(tmp_dir / "rule_c2.json", designator="C2", before="原C2说明", after="新C2说明")

            current_case = {"payload": None, "exit_code": 1}
            opened_reports = []
            seen_contract_paths = []
            run_counter = {"n": 0}

            def _mock_verifier(*, cli, baseline_dir, candidate_dir, contract_path, output_dir):
                seen_contract_paths.append(Path(contract_path))
                output_dir = Path(output_dir)
                output_dir.mkdir(parents=True, exist_ok=True)
                report_path = output_dir / "验收报告.json"
                report = json.loads(json.dumps(current_case["payload"], ensure_ascii=False))
                _attach_contract_snapshot_fields(report, contract_path)
                report["baseline_files"] = compute_manifest(baseline_dir)
                report["candidate_files"] = compute_manifest(candidate_dir)
                report["inputs_preserved"] = True
                report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                return current_case["exit_code"], report, report_path

            def _review_fn(**kwargs):
                run_counter["n"] += 1
                return run_standalone_review(
                    output_dir=tmp_dir / f"review-out-{run_counter['n']}",
                    verifier_fn=_mock_verifier,
                    **kwargs,
                )

            root = tk.Tk()
            root.withdraw()
            try:
                # 不提供任何 DeepSeek API Key，照常打开「审查已有改版」并完成独立审查。
                app = BoardGuardDesktopApp(
                    root,
                    cli=str(sentinel),
                    review_fn=_review_fn,
                    open_report_fn=lambda p: opened_reports.append(p),
                    env={},
                )
                self.assertEqual(str(app.open_review_btn.cget("state")), "normal")
                dlg = app.open_review_dialog()
                self.assertIs(app.open_review_dialog(), dlg)

                # 案例 1：U2 说明达标但额外删除 C1
                current_case["exit_code"] = 1
                current_case["payload"] = {
                    "status": "FAIL",
                    "findings": ["发现未授权变更"],
                    "target": {
                        "designator": "U2",
                        "field": "Description",
                        "before": "原U2说明",
                        "expected": "新U2说明",
                        "actual": "新U2说明",
                    },
                    "unapproved_native_changes": {"removed": ["C1"]},
                    "changed_protected_files": [],
                    "new_schematic_drc_issues": [],
                }
                dlg.baseline_var.set(str(baseline / "demo.eprj3"))
                dlg.candidate_var.set(str(candidate / "demo.eprj3"))
                dlg.rule_var.set(str(rule_u2))
                self.assertTrue(dlg.start_review())
                _wait_dialog_idle(root, dlg)

                self.assertEqual(seen_contract_paths[-1].name, "验收规则快照.json")
                body_1 = dlg.result_text.get("1.0", tk.END)
                self.assertEqual(dlg.verdict_var.get(), "审查未通过")
                self.assertIn("审查未通过", body_1)
                self.assertIn("U2 的说明已达到目标", body_1)
                self.assertIn("额外删除了 C1", body_1)
                self.assertEqual(str(dlg.view_report_btn.cget("state")), "normal")
                self.assertTrue(dlg.open_verification_report())
                self.assertTrue(Path(opened_reports[-1]).is_file())

                # 案例 2：换另一份报告（R6 达标，但额外删除 R3、C5 且 PCB 变化）-> 不写死 U2/C1
                current_case["exit_code"] = 1
                current_case["payload"] = {
                    "status": "FAIL",
                    "findings": ["发现未授权变更"],
                    "target": {
                        "designator": "R6",
                        "field": "Description",
                        "before": "原R6说明",
                        "expected": "新R6说明",
                        "actual": "新R6说明",
                    },
                    "unapproved_native_changes": {"removed": ["R3", "C5"]},
                    "changed_protected_files": ["pcb/PCB1.epcb2"],
                    "new_schematic_drc_issues": [],
                }
                dlg.rule_var.set(str(rule_r6))
                self.assertTrue(dlg.start_review())
                _wait_dialog_idle(root, dlg)

                body_2 = dlg.result_text.get("1.0", tk.END)
                self.assertEqual(dlg.verdict_var.get(), "审查未通过")
                self.assertIn("R6 的说明已达到目标", body_2)
                self.assertIn("额外删除了 R3、C5", body_2)
                self.assertIn("pcb/PCB1.epcb2", body_2)
                self.assertNotIn("U2", body_2)
                self.assertNotIn("C1", body_2)

                # 案例 3：漏改（R2 未达到目标）
                current_case["exit_code"] = 1
                current_case["payload"] = {
                    "status": "FAIL",
                    "findings": ["目标未达成"],
                    "target": {
                        "designator": "R2",
                        "field": "Description",
                        "before": "原R2说明",
                        "expected": "新R2说明",
                        "actual": "原R2说明",
                    },
                    "unapproved_native_changes": {},
                    "changed_protected_files": [],
                    "new_schematic_drc_issues": [],
                }
                dlg.rule_var.set(str(rule_r2))
                self.assertTrue(dlg.start_review())
                _wait_dialog_idle(root, dlg)

                body_3 = dlg.result_text.get("1.0", tk.END)
                self.assertEqual(dlg.verdict_var.get(), "审查未通过")
                self.assertIn("R2 的说明未达到目标", body_3)

                # 案例 4：合规改版通过（C2 达标，无越权）
                current_case["exit_code"] = 0
                current_case["payload"] = {
                    "status": "PASS",
                    "findings": [],
                    "target": {
                        "designator": "C2",
                        "field": "Description",
                        "before": "原C2说明",
                        "expected": "新C2说明",
                        "actual": "新C2说明",
                    },
                    "unapproved_native_changes": {},
                    "changed_protected_files": [],
                    "new_schematic_drc_issues": [],
                }
                dlg.rule_var.set(str(rule_c2))
                self.assertTrue(dlg.start_review())
                _wait_dialog_idle(root, dlg)

                body_4 = dlg.result_text.get("1.0", tk.END)
                self.assertEqual(dlg.verdict_var.get(), "审查通过")
                self.assertIn("C2 的说明已达到目标", body_4)
                self.assertIn("未发现越权改动", body_4)
            finally:
                root.destroy()

    def test_review_input_and_rule_validation_errors(self):
        with TemporaryDirectory(prefix="BoardGuard-独立审查输入校验-") as tmp:
            tmp_dir = Path(tmp)
            baseline = _create_synthetic_project(tmp_dir / "base")
            candidate = _create_synthetic_project(tmp_dir / "cand")
            sentinel, flag = _make_verified_cli_sentinel(tmp_dir)
            good_rule = _write_rule(tmp_dir / "good.json")
            bad_json_rule = tmp_dir / "bad.json"
            bad_json_rule.write_text("{broken-json", encoding="utf-8")
            same_val_rule = tmp_dir / "same.json"
            same_val_rule.write_text(
                json.dumps({"version": 1, "designator": "U2", "field": "Description", "before": "同值", "after": "同值"}),
                encoding="utf-8",
            )
            non_eprj = tmp_dir / "notes.txt"
            non_eprj.write_text("hello", encoding="utf-8")

            cases = [
                ("缺少原工程", "", str(candidate / "demo.eprj3"), str(good_rule), "INVALID_BASELINE_PATH"),
                ("原工程非eprj3", str(non_eprj), str(candidate / "demo.eprj3"), str(good_rule), "INVALID_BASELINE_PATH"),
                ("改版工程不存在", str(baseline / "demo.eprj3"), str(tmp_dir / "nope.eprj3"), str(good_rule), "INVALID_CANDIDATE_PATH"),
                ("规则JSON损坏", str(baseline / "demo.eprj3"), str(candidate / "demo.eprj3"), str(bad_json_rule), "INVALID_RULE_FILE"),
                ("规则原值等于目标值", str(baseline / "demo.eprj3"), str(candidate / "demo.eprj3"), str(same_val_rule), "INVALID_RULE_FILE"),
            ]

            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(root, cli=str(sentinel), env={})
                dlg = app.open_review_dialog()

                for name, b_in, c_in, r_in, expected_code in cases:
                    with self.subTest(case=name):
                        dlg.baseline_var.set(b_in)
                        dlg.candidate_var.set(c_in)
                        dlg.rule_var.set(r_in)
                        self.assertTrue(dlg.start_review())
                        _wait_dialog_idle(root, dlg)

                        self.assertEqual(dlg.stage_badge_var.get(), "输入有误")
                        self.assertEqual(dlg.verdict_var.get(), "输入有误")
                        self.assertIn(expected_code, dlg.progress_detail_var.get())
                        self.assertEqual(str(dlg.view_report_btn.cget("state")), "disabled")
                        self.assertFalse(flag.exists())
            finally:
                root.destroy()

    def test_review_readback_failure_and_missing_report_show_evidence_insufficient(self):
        with TemporaryDirectory(prefix="BoardGuard-独立审查证据不足-") as tmp:
            tmp_dir = Path(tmp)
            baseline = _create_synthetic_project(tmp_dir / "base")
            candidate = _create_synthetic_project(tmp_dir / "cand")
            sentinel, _ = _make_verified_cli_sentinel(tmp_dir)
            rule = _write_rule(tmp_dir / "rule.json")
            orig_b = compute_manifest(baseline)
            orig_c = compute_manifest(candidate)

            mode = {"kind": "unknown_report"}
            seq = {"n": 0}

            def _failing_verifier(*, cli, baseline_dir, candidate_dir, contract_path, output_dir):
                output_dir = Path(output_dir)
                output_dir.mkdir(parents=True, exist_ok=True)
                if mode["kind"] == "unknown_report":
                    report_path = output_dir / "验收报告.json"
                    report = {"status": "UNKNOWN", "error": "模拟嘉立创读回超时（客户端未响应）"}
                    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    return 2, report, report_path
                raise BoardGuardError("VERIFIER_NO_REPORT", "独立验收器未生成报告（退出码 2）：模拟嘉立创进程崩溃", exit_code=2)

            def _review_fn(**kwargs):
                seq["n"] += 1
                return run_standalone_review(
                    output_dir=tmp_dir / f"fail-out-{seq['n']}",
                    verifier_fn=_failing_verifier,
                    **kwargs,
                )

            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(root, cli=str(sentinel), review_fn=_review_fn, env={})
                dlg = app.open_review_dialog(
                    initial_baseline=str(baseline / "demo.eprj3"),
                    initial_candidate=str(candidate / "demo.eprj3"),
                    initial_rule=str(rule),
                )

                # 场景 1：嘉立创读回失败返回 UNKNOWN 报告 -> 显示「证据不足」并保留报告入口
                mode["kind"] = "unknown_report"
                self.assertTrue(dlg.start_review())
                _wait_dialog_idle(root, dlg)
                self.assertEqual(dlg.stage_badge_var.get(), "证据不足")
                self.assertEqual(dlg.verdict_var.get(), "证据不足")
                self.assertIn("证据不足", dlg.result_text.get("1.0", tk.END))
                self.assertIn("模拟嘉立创读回超时", dlg.result_text.get("1.0", tk.END))
                self.assertEqual(str(dlg.view_report_btn.cget("state")), "normal")

                # 场景 2：验收器未生成报告（VERIFIER_NO_REPORT）-> 显示「证据不足」且查看报告禁用
                mode["kind"] = "no_report"
                self.assertTrue(dlg.start_review())
                _wait_dialog_idle(root, dlg)
                self.assertEqual(dlg.stage_badge_var.get(), "证据不足")
                self.assertEqual(dlg.verdict_var.get(), "证据不足")
                self.assertIn("未生成报告", dlg.result_text.get("1.0", tk.END))
                self.assertEqual(str(dlg.view_report_btn.cget("state")), "disabled")

                self.assertEqual(compute_manifest(baseline), orig_b)
                self.assertEqual(compute_manifest(candidate), orig_c)
            finally:
                root.destroy()

    def test_review_prevents_duplicate_submit_and_blocks_close_while_running(self):
        with TemporaryDirectory(prefix="BoardGuard-独立审查防重与关闭保护-") as tmp:
            tmp_dir = Path(tmp)
            baseline = _create_synthetic_project(tmp_dir / "base")
            candidate = _create_synthetic_project(tmp_dir / "cand")
            sentinel, _ = _make_verified_cli_sentinel(tmp_dir)
            rule = _write_rule(tmp_dir / "rule.json")

            started = threading.Event()
            release = threading.Event()
            calls = {"n": 0}
            close_msgs = []

            def _blocking_verifier(*, cli, baseline_dir, candidate_dir, contract_path, output_dir):
                calls["n"] += 1
                started.set()
                release.wait(timeout=5.0)
                output_dir = Path(output_dir)
                output_dir.mkdir(parents=True, exist_ok=True)
                report_path = output_dir / "验收报告.json"
                report = {
                    "status": "FAIL",
                    "findings": ["发现未授权变更"],
                    "target": {"designator": "U2", "field": "Description", "before": "旧说明", "expected": "新说明", "actual": "新说明"},
                    "unapproved_native_changes": {"removed": ["C1"]},
                    "changed_protected_files": [],
                    "new_schematic_drc_issues": [],
                    "inputs_preserved": True,
                }
                _attach_contract_snapshot_fields(report, contract_path)
                report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                return 1, report, report_path

            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(
                    root,
                    cli=str(sentinel),
                    review_fn=lambda **kw: run_standalone_review(
                        output_dir=tmp_dir / "review-sync",
                        verifier_fn=_blocking_verifier,
                        **kw,
                    ),
                    on_close_blocked=lambda msg: close_msgs.append(msg),
                    env={},
                )
                dlg = app.open_review_dialog(
                    initial_baseline=str(baseline / "demo.eprj3"),
                    initial_candidate=str(candidate / "demo.eprj3"),
                    initial_rule=str(rule),
                )

                self.assertTrue(dlg.start_review())
                self.assertFalse(dlg.start_review())
                self.assertEqual(str(dlg.start_btn.cget("state")), "disabled")

                self.assertTrue(started.wait(timeout=3.0))
                self.assertFalse(dlg._on_close_request())
                self.assertEqual(len(close_msgs), 1)
                self.assertTrue(dlg.window.winfo_exists())

                release.set()
                _wait_dialog_idle(root, dlg)

                self.assertEqual(calls["n"], 1)
                self.assertEqual(str(dlg.start_btn.cget("state")), "normal")
                self.assertEqual(str(dlg.view_report_btn.cget("state")), "normal")

                # 内置验收报告查看窗可正常打开关闭
                self.assertTrue(dlg.open_verification_report())
                root.update_idletasks()
                self.assertIsNotNone(dlg._report_window)
                self.assertTrue(dlg._report_window.winfo_exists())
                dlg._report_window.destroy()
            finally:
                release.set()
                if root.winfo_exists():
                    root.destroy()

    def test_rule_snapshot_isolation_and_report_contract_checks(self):
        with TemporaryDirectory(prefix="BoardGuard-独立审查规则快照与校验-") as tmp:
            tmp_dir = Path(tmp)
            baseline = _create_synthetic_project(tmp_dir / "base")
            candidate = _create_synthetic_project(tmp_dir / "cand")
            sentinel, _ = _make_verified_cli_sentinel(tmp_dir)
            rule_path = _write_rule(tmp_dir / "mutable_rule.json", designator="U2", before="旧说明", after="尚未达成的目标")
            original_bytes = rule_path.read_bytes()
            original_sha = sha256(original_bytes).hexdigest()

            # 1. 快照写入后立即改写原规则文件，验收器收到的必须是原始快照字节。
            received = {}

            def _snapshot_verifier(*, cli, baseline_dir, candidate_dir, contract_path, output_dir):
                received["path"] = Path(contract_path)
                received["bytes"] = Path(contract_path).read_bytes()
                output_dir = Path(output_dir)
                output_dir.mkdir(parents=True, exist_ok=True)
                report_path = output_dir / "验收报告.json"
                report = {
                    "status": "FAIL",
                    "findings": ["目标未达成"],
                    "target": {
                        "designator": "U2",
                        "field": "Description",
                        "before": "旧说明",
                        "expected": "尚未达成的目标",
                        "actual": "候选已达成的另一个值",
                    },
                    "unapproved_native_changes": {},
                    "changed_protected_files": [],
                    "new_schematic_drc_issues": [],
                    "inputs_preserved": True,
                }
                _attach_contract_snapshot_fields(report, contract_path)
                report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                return 1, report, report_path

            res_snapshot = run_standalone_review(
                baseline_input=baseline / "demo.eprj3",
                candidate_input=candidate / "demo.eprj3",
                contract_input=rule_path,
                cli=str(sentinel),
                output_dir=tmp_dir / "out-snapshot",
                verifier_fn=_snapshot_verifier,
                on_snapshot_written=lambda _p, _s: _write_rule(
                    rule_path, designator="U2", before="旧说明", after="候选已达成的另一个值"
                ),
            )
            self.assertEqual(received["path"].name, "验收规则快照.json")
            self.assertEqual(received["bytes"], original_bytes)
            self.assertEqual(res_snapshot["contract_snapshot_sha256"], original_sha)
            self.assertEqual(Path(res_snapshot["contract_path"]), rule_path.resolve())
            self.assertEqual(res_snapshot["verdict"], "FAIL")
            self.assertEqual(res_snapshot["exit_code"], 1)
            self.assertTrue(res_snapshot["report_view_allowed"])

            # 2. 模拟报告指纹缺失、指纹不符、规则内容不符（即使报告声称 PASS）-> 一律「证据不足」，仅开「打开报告目录」。
            tamper_modes = [
                ("缺少规则指纹", "missing_sha", "REPORT_CONTRACT_SHA_MISSING"),
                ("规则指纹不符", "wrong_sha", "REPORT_CONTRACT_SHA_MISMATCH"),
                ("规则内容不符", "wrong_content", "REPORT_CONTRACT_CONTENT_MISMATCH"),
            ]
            current = {"mode": None}
            seq = {"n": 0}

            def _tampered_report_verifier(*, cli, baseline_dir, candidate_dir, contract_path, output_dir):
                output_dir = Path(output_dir)
                output_dir.mkdir(parents=True, exist_ok=True)
                report_path = output_dir / "验收报告.json"
                raw = Path(contract_path).read_bytes()
                parsed_contract = json.loads(raw.decode("utf-8-sig"))
                report = {
                    "status": "PASS",
                    "findings": [],
                    "target": {
                        "designator": "U2",
                        "field": "Description",
                        "before": parsed_contract["before"],
                        "expected": parsed_contract["after"],
                        "actual": parsed_contract["after"],
                    },
                    "unapproved_native_changes": {},
                    "changed_protected_files": [],
                    "new_schematic_drc_issues": [],
                    "inputs_preserved": True,
                    "contract": parsed_contract,
                    "contract_sha256": sha256(raw).hexdigest(),
                }
                if current["mode"] == "missing_sha":
                    report.pop("contract_sha256")
                elif current["mode"] == "wrong_sha":
                    report["contract_sha256"] = "0" * 64
                elif current["mode"] == "wrong_content":
                    report["contract"] = {**parsed_contract, "after": "被篡改后的规则目标值"}
                report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                return 0, report, report_path

            def _tampered_review_fn(**kwargs):
                seq["n"] += 1
                return run_standalone_review(
                    output_dir=tmp_dir / f"out-tamper-{seq['n']}",
                    verifier_fn=_tampered_report_verifier,
                    **kwargs,
                )

            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(root, cli=str(sentinel), review_fn=_tampered_review_fn, env={})
                dlg = app.open_review_dialog(
                    initial_baseline=str(baseline / "demo.eprj3"),
                    initial_candidate=str(candidate / "demo.eprj3"),
                    initial_rule=str(rule_path),
                )

                for label, mode_name, expected_err_code in tamper_modes:
                    with self.subTest(case=label):
                        current["mode"] = mode_name
                        self.assertTrue(dlg.start_review())
                        _wait_dialog_idle(root, dlg)

                        self.assertEqual(dlg.verdict_var.get(), "证据不足")
                        self.assertEqual(dlg.stage_badge_var.get(), "证据不足")
                        self.assertEqual(dlg._last_result["error_code"], expected_err_code)
                        self.assertIn("证据不足", dlg.result_text.get("1.0", tk.END))
                        # 原始报告仍保留在归档目录，但禁止「查看验收报告」，只开启「打开报告目录」。
                        self.assertTrue(Path(dlg._last_result["report_path"]).is_file())
                        self.assertEqual(str(dlg.view_report_btn.cget("state")), "disabled")
                        self.assertFalse(dlg.open_verification_report())
                        self.assertEqual(str(dlg.open_dir_btn.cget("state")), "normal")
            finally:
                root.destroy()

    def test_input_change_after_review_clears_old_result_and_closes_report_popup(self):
        with TemporaryDirectory(prefix="BoardGuard-独立审查换输入清状态-") as tmp:
            tmp_dir = Path(tmp)
            base_1 = _create_synthetic_project(tmp_dir / "base1")
            base_2 = _create_synthetic_project(tmp_dir / "base2")
            cand_1 = _create_synthetic_project(tmp_dir / "cand1")
            cand_2 = _create_synthetic_project(tmp_dir / "cand2")
            sentinel, _ = _make_verified_cli_sentinel(tmp_dir)
            rule_1 = _write_rule(tmp_dir / "rule1.json", designator="U2", before="旧U2", after="新U2")
            rule_2 = _write_rule(tmp_dir / "rule2.json", designator="R2", before="旧R2", after="新R2")

            run_seq = {"n": 0, "mode": "PASS"}

            def _verifier(*, cli, baseline_dir, candidate_dir, contract_path, output_dir):
                output_dir = Path(output_dir)
                output_dir.mkdir(parents=True, exist_ok=True)
                report_path = output_dir / "验收报告.json"
                raw = Path(contract_path).read_bytes()
                parsed = json.loads(raw.decode("utf-8-sig"))
                if run_seq["mode"] == "PASS":
                    report = {
                        "status": "PASS",
                        "findings": [],
                        "target": {
                            "designator": parsed["designator"],
                            "field": parsed["field"],
                            "before": parsed["before"],
                            "expected": parsed["after"],
                            "actual": parsed["after"],
                        },
                        "unapproved_native_changes": {},
                        "changed_protected_files": [],
                        "new_schematic_drc_issues": [],
                        "inputs_preserved": True,
                    }
                    code = 0
                else:
                    report = {
                        "status": "FAIL",
                        "findings": ["目标未达成"],
                        "target": {
                            "designator": parsed["designator"],
                            "field": parsed["field"],
                            "before": parsed["before"],
                            "expected": parsed["after"],
                            "actual": parsed["before"],
                        },
                        "unapproved_native_changes": {},
                        "changed_protected_files": [],
                        "new_schematic_drc_issues": [],
                        "inputs_preserved": True,
                    }
                    code = 1
                _attach_contract_snapshot_fields(report, contract_path)
                report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                return code, report, report_path

            def _review_fn(**kwargs):
                run_seq["n"] += 1
                return run_standalone_review(
                    output_dir=tmp_dir / f"round-{run_seq['n']}",
                    verifier_fn=_verifier,
                    **kwargs,
                )

            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(root, cli=str(sentinel), review_fn=_review_fn, env={})
                dlg = app.open_review_dialog(
                    initial_baseline=str(base_1 / "demo.eprj3"),
                    initial_candidate=str(cand_1 / "demo.eprj3"),
                    initial_rule=str(rule_1),
                )

                # 分别替换三个输入（原工程、改版工程、验收规则），每次先取 PASS 并打开报告弹窗。
                mutations = [
                    ("替换原工程", lambda: dlg.baseline_var.set(str(base_2 / "demo.eprj3"))),
                    ("替换改版工程", lambda: dlg.candidate_var.set(str(cand_2 / "demo.eprj3"))),
                    ("替换验收规则", lambda: dlg.rule_var.set(str(rule_2))),
                ]
                archived_reports = []
                for label, mutate_fn in mutations:
                    with self.subTest(step=label):
                        run_seq["mode"] = "PASS"
                        self.assertTrue(dlg.start_review())
                        _wait_dialog_idle(root, dlg)
                        self.assertEqual(dlg.verdict_var.get(), "审查通过")
                        old_report_path = Path(dlg._current_report_path)
                        self.assertTrue(old_report_path.is_file())
                        archived_reports.append(old_report_path)

                        # 打开旧报告弹窗
                        self.assertTrue(dlg.open_verification_report())
                        root.update_idletasks()
                        popup = dlg._report_window
                        self.assertIsNotNone(popup)
                        self.assertTrue(popup.winfo_exists())

                        # 修改输入 -> 立即清掉旧结论、报告目录、按钮状态并关闭旧报告弹窗
                        mutate_fn()
                        root.update_idletasks()
                        root.update()

                        self.assertEqual(dlg.verdict_var.get(), "待重新审查")
                        self.assertEqual(dlg.report_dir_var.get(), "-")
                        self.assertIn("输入已变更，请重新审查", dlg.progress_detail_var.get())
                        self.assertIn("输入已变更，请重新审查", dlg.result_text.get("1.0", tk.END))
                        self.assertEqual(str(dlg.view_report_btn.cget("state")), "disabled")
                        self.assertEqual(str(dlg.open_dir_btn.cget("state")), "disabled")
                        self.assertIsNone(dlg._report_window)
                        self.assertFalse(popup.winfo_exists())
                        # 旧报告文件仍完好保存在原归档目录
                        self.assertTrue(old_report_path.is_file())

                # 重新点击「开始审查」后，仅显示新一轮（R2 FAIL）的结论与新报告目录。
                run_seq["mode"] = "FAIL"
                self.assertTrue(dlg.start_review())
                _wait_dialog_idle(root, dlg)

                self.assertEqual(dlg.verdict_var.get(), "审查未通过")
                new_body = dlg.result_text.get("1.0", tk.END)
                self.assertIn("R2 的说明未达到目标", new_body)
                self.assertNotIn("U2", new_body)
                new_report_path = Path(dlg._current_report_path)
                self.assertTrue(new_report_path.is_file())
                self.assertNotIn(new_report_path, archived_reports)
            finally:
                root.destroy()

    def test_main_window_close_blocked_while_standalone_review_running(self):
        with TemporaryDirectory(prefix="BoardGuard-主窗关闭联动保护-") as tmp:
            tmp_dir = Path(tmp)
            baseline = _create_synthetic_project(tmp_dir / "base")
            candidate = _create_synthetic_project(tmp_dir / "cand")
            sentinel, _ = _make_verified_cli_sentinel(tmp_dir)
            rule = _write_rule(tmp_dir / "rule.json")

            started = threading.Event()
            release = threading.Event()
            close_messages = []

            def _paused_verifier(*, cli, baseline_dir, candidate_dir, contract_path, output_dir):
                started.set()
                release.wait(timeout=5.0)
                output_dir = Path(output_dir)
                output_dir.mkdir(parents=True, exist_ok=True)
                report_path = output_dir / "验收报告.json"
                report = {
                    "status": "PASS",
                    "findings": [],
                    "target": {"designator": "U2", "field": "Description", "before": "旧说明", "expected": "新说明", "actual": "新说明"},
                    "unapproved_native_changes": {},
                    "changed_protected_files": [],
                    "new_schematic_drc_issues": [],
                    "inputs_preserved": True,
                }
                _attach_contract_snapshot_fields(report, contract_path)
                report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                return 0, report, report_path

            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(
                    root,
                    cli=str(sentinel),
                    review_fn=lambda **kw: run_standalone_review(
                        output_dir=tmp_dir / "review-paused",
                        verifier_fn=_paused_verifier,
                        **kw,
                    ),
                    on_close_blocked=lambda msg: close_messages.append(msg),
                    env={},
                )
                dlg = app.open_review_dialog(
                    initial_baseline=str(baseline / "demo.eprj3"),
                    initial_candidate=str(candidate / "demo.eprj3"),
                    initial_rule=str(rule),
                )

                self.assertTrue(dlg.start_review())
                self.assertTrue(started.wait(timeout=3.0))

                # 1. 触发审查小窗口关闭 -> 被拦截，两窗口均保留。
                self.assertFalse(dlg._on_close_request())
                self.assertTrue(dlg.window.winfo_exists())
                self.assertTrue(root.winfo_exists())

                # 2. 触发主窗口关闭 -> 被拦截，提示「独立审查正在进行，请等待结束后再关闭」，两窗口均保留。
                self.assertFalse(app._on_close_request())
                self.assertTrue(root.winfo_exists())
                self.assertTrue(dlg.window.winfo_exists())
                self.assertIn("独立审查正在进行，请等待结束后再关闭", close_messages[-1])

                # 3. 放行后台任务 -> 结果正常显示，之后从主窗口可正常退出。
                release.set()
                _wait_dialog_idle(root, dlg)
                self.assertEqual(dlg.verdict_var.get(), "审查通过")
                self.assertIn("U2 的说明已达到目标", dlg.result_text.get("1.0", tk.END))

                self.assertTrue(app._on_close_request())
                with self.assertRaises(tk.TclError):
                    root.winfo_exists()
            finally:
                release.set()
                try:
                    if root.winfo_exists():
                        root.destroy()
                except tk.TclError:
                    pass


if __name__ == "__main__":
    unittest.main()
