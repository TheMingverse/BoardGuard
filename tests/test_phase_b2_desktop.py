"""BoardGuard B2 离线单元测试（桌面确认执行、防重、拒绝/异常展示、T6 候选替换拦截与小窗口验证）。"""

import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import threading
import time
import tkinter as tk
from tkinter import font as tkfont
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from boardguard.adapters.easyeda import open_project_in_gui
from boardguard.core.errors import BoardGuardError
from boardguard.core.project import compute_manifest
from boardguard.desktop.app import BoardGuardDesktopApp
from boardguard.workflow.desktop_actions import (
    format_verification_result_text,
    is_candidate_delivery_eligible,
    run_desktop_confirm_and_execute,
    verify_and_open_candidate,
)
from boardguard.workflow.planner import run_desktop_planning
from boardguard.workflow.session import confirm_plan_step
from tests.test_phase_a_unit import _create_synthetic_project, _make_verified_cli_sentinel
from tests.test_phase_b_plan import FakeModelClient, _tool_response


def _wait_until_idle(root, app, timeout=8.0):
    deadline = time.time() + timeout
    while app._running and time.time() < deadline:
        root.update()
        time.sleep(0.02)
    root.update_idletasks()
    root.update()
    if app._running:
        raise AssertionError("桌面后台任务超时未完成")


def _make_fake_r2_planner(
    tmp_dir,
    counter_box,
    new_value="第二个电阻说明 [B2测试]",
    suffix=" [B2测试]",
    model_clients=None,
):
    def _planner(*, project_input, user_task, edit_mode="append", api_key, env, cli, on_progress):
        counter_box["plan_runs"] += 1
        third = (
            _tool_response("c3", "propose_description_append", {"suffix": suffix}, response_id="resp-3")
            if edit_mode == "append"
            else _tool_response("c3", "propose_description", {"new_value": new_value}, response_id="resp-3")
        )
        fake = FakeModelClient(
            [
                _tool_response("c1", "find_component", {"designator": "R2"}, response_id="resp-1"),
                _tool_response("c2", "get_attribute", {"component_id": "comp-r2-a", "field": "Description"}, response_id="resp-2"),
                third,
            ]
        )
        if model_clients is not None:
            model_clients.append(fake)
        return run_desktop_planning(
            project_input=project_input,
            user_task=user_task,
            edit_mode=edit_mode,
            model_client=fake,
            task_dir=tmp_dir / f"plan-task-{counter_box['plan_runs']}",
            use_eda_probe=False,
            on_progress=on_progress,
        )

    return _planner


def _build_synthetic_verified_result(
    task_dir,
    project_dir,
    *,
    overall_status="PASS",
    v_status="PASS",
    exit_code=0,
    actual="第二个电阻说明 [B2测试]",
    expected="第二个电阻说明 [B2测试]",
    findings=None,
    unapproved=None,
    protected_files=None,
    new_drc=None,
    original_preserved=True,
):
    task_root = Path(task_dir).resolve()
    candidate_dir = task_root / "05_candidate_copy"
    if candidate_dir.exists():
        shutil.rmtree(candidate_dir)
    shutil.copytree(project_dir, candidate_dir)
    candidate_hashes = compute_manifest(candidate_dir)
    orig_hashes = compute_manifest(project_dir)

    ver_dir = task_root / "06_verification"
    ver_dir.mkdir(parents=True, exist_ok=True)
    report_path = ver_dir / "验收报告.json"
    report_data = {
        "status": v_status,
        "findings": list(findings or []),
        "target": {
            "designator": "R2",
            "component_id": "comp-r2-a",
            "field": "Description",
            "expected": expected,
            "actual": actual,
        },
        "unapproved_native_changes": unapproved or {},
        "changed_protected_files": list(protected_files or []),
        "target_save_metadata": {"zIndex": {"before": 10, "after": 11}},
        "new_schematic_drc_issues": list(new_drc or []),
        "candidate_files": candidate_hashes,
        "inputs_preserved": original_preserved,
    }
    report_path.write_text(json.dumps(report_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    audit_summary = {
        "overall_status": overall_status,
        "task_dir": str(task_root),
        "project_path": str(Path(project_dir).resolve()),
        "eda_cli": "mock-lceda-pro",
        "verification": {
            "status": v_status,
            "exit_code": exit_code,
            "report_path": str(report_path),
            "findings": report_data["findings"],
            "target": report_data["target"],
            "unapproved_native_changes": report_data["unapproved_native_changes"],
            "changed_protected_files": report_data["changed_protected_files"],
            "target_save_metadata": report_data["target_save_metadata"],
            "new_schematic_drc_issues": report_data["new_schematic_drc_issues"],
            "inputs_preserved": original_preserved,
        },
        "original_hashes_before": orig_hashes,
        "original_hashes_after": orig_hashes,
        "original_preserved": original_preserved,
        "candidate_path": str(candidate_dir),
        "candidate_hashes": candidate_hashes,
        "candidate_matches_verified_report": True,
    }
    summary_path = task_root / "07_audit_summary.json"
    summary_path.write_text(json.dumps(audit_summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "ok": is_candidate_delivery_eligible(audit_summary),
        "overall_status": overall_status,
        "task_dir": str(task_root),
        "candidate_path": str(candidate_dir),
        "verification_report": str(report_path),
        "audit_summary": str(summary_path),
        "summary": audit_summary,
    }


class PhaseB2DesktopTests(unittest.TestCase):
    def test_confirm_button_gates_stale_inputs_double_click_and_close_protection(self):
        with TemporaryDirectory(prefix="BoardGuard-B2确认与防重-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            eprj = project / "demo.eprj3"

            counter = {"plan_runs": 0, "confirm_calls": 0, "exec_calls": 0}
            model_clients = []
            exec_started = threading.Event()
            release_exec = threading.Event()
            close_warnings = []

            def _wrapped_confirm(**kwargs):
                counter["confirm_calls"] += 1
                return confirm_plan_step(**kwargs)

            def _wrapped_execute(task_dir, cli=None):
                counter["exec_calls"] += 1
                exec_started.set()
                release_exec.wait(timeout=5.0)
                return _build_synthetic_verified_result(task_dir, project)

            def _confirm_exec(**kwargs):
                return run_desktop_confirm_and_execute(
                    confirm_fn=_wrapped_confirm,
                    execute_fn=_wrapped_execute,
                    **kwargs,
                )

            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(
                    root,
                    initial_project=str(eprj),
                    initial_task="只在原理图 R2 的现有说明末尾追加 [B2测试]，其余保持原样。",
                    planner_fn=_make_fake_r2_planner(tmp_dir, counter, model_clients=model_clients),
                    confirm_execute_fn=_confirm_exec,
                    on_close_blocked=lambda msg: close_warnings.append(msg),
                    env={},
                )
                # 1. 计划出现前不能执行，交付与报告按钮全部禁用。
                self.assertEqual(str(app.confirm_btn.cget("state")), "disabled")
                self.assertEqual(str(app.open_candidate_btn.cget("state")), "disabled")
                self.assertEqual(str(app.view_report_btn.cget("state")), "disabled")
                self.assertFalse(app.confirm_and_execute())

                # 2. 生成待确认计划后，启用「确认执行」。
                self.assertTrue(app.start_planning())
                _wait_until_idle(root, app)
                self.assertEqual(app.plan_status_var.get(), "等待确认")
                self.assertEqual(str(app.confirm_btn.cget("state")), "normal")
                self.assertEqual(len(model_clients[-1].seen_requests), 3)

                # 3. 修改需求后，旧计划立刻失效并提示重新生成计划。
                app.task_text.insert(tk.END, "（临时改动）")
                root.update()
                self.assertEqual(str(app.confirm_btn.cget("state")), "disabled")
                self.assertEqual(app.plan_status_var.get(), "计划已失效")
                self.assertIn("重新", app.progress_detail_var.get())
                self.assertFalse(app.confirm_and_execute())

                # 4. 重新生成计划，再修改工程路径 -> 旧计划同样立刻失效。
                self.assertTrue(app.start_planning())
                _wait_until_idle(root, app)
                self.assertEqual(str(app.confirm_btn.cget("state")), "normal")

                app.project_var.set(str(tmp_dir / "other.eprj3"))
                root.update()
                self.assertEqual(str(app.confirm_btn.cget("state")), "disabled")
                self.assertEqual(app.plan_status_var.get(), "计划已失效")
                self.assertFalse(app.confirm_and_execute())

                # 5. 恢复原工程并重新生成计划；连续点击确认执行只产生一次确认和一次执行。
                app.project_var.set(str(eprj))
                root.update()
                self.assertTrue(app.start_planning())
                _wait_until_idle(root, app)
                self.assertEqual(str(app.confirm_btn.cget("state")), "normal")
                active_client = model_clients[-1]
                self.assertEqual(len(active_client.seen_requests), 3)

                self.assertTrue(app.confirm_and_execute())
                self.assertFalse(app.confirm_and_execute())
                self.assertFalse(app.start_planning())
                self.assertEqual(str(app.confirm_btn.cget("state")), "disabled")
                self.assertEqual(str(app.generate_btn.cget("state")), "disabled")

                # 6. 执行期间关闭窗口被拦截并提示等待本轮结束。
                self.assertTrue(exec_started.wait(timeout=3.0))
                self.assertFalse(app._on_close_request())
                self.assertEqual(len(close_warnings), 1)
                self.assertIn("等待", close_warnings[0])
                self.assertTrue(root.winfo_exists())

                # 7. 放行执行完成后，确认与写入均只发生 1 次，且不再调用模型。
                release_exec.set()
                _wait_until_idle(root, app)
                self.assertEqual(counter["confirm_calls"], 1)
                self.assertEqual(counter["exec_calls"], 1)
                self.assertEqual(len(active_client.seen_requests), 3)

                # 确认记录明确标注来自桌面按钮，窗口显示验收通过并启用交付入口。
                conf = json.loads((Path(app._current_task_dir) / "04_confirmation.json").read_text(encoding="utf-8"))
                self.assertEqual(conf["confirmed_by"], "desktop_user")
                self.assertIn("确认执行", conf["confirmation_note"])
                self.assertEqual(app.plan_status_var.get(), "验收通过")
                self.assertEqual(str(app.confirm_btn.cget("state")), "disabled")
                self.assertEqual(str(app.open_candidate_btn.cget("state")), "normal")
                self.assertEqual(str(app.view_report_btn.cget("state")), "normal")
                self.assertEqual(str(app.open_dir_btn.cget("state")), "normal")
                self.assertEqual(str(app.generate_btn.cget("state")), "normal")
                self.assertIn("第二个电阻说明 [B2测试]", app.result_text.get("1.0", tk.END))
            finally:
                release_exec.set()
                if root.winfo_exists():
                    root.destroy()

    def test_baseline_or_plan_change_before_confirm_blocked_before_copy_or_cli(self):
        with TemporaryDirectory(prefix="BoardGuard-B2确认前变化拦截-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            eprj = project / "demo.eprj3"
            sentinel, flag = _make_verified_cli_sentinel(tmp_dir)
            counter = {"plan_runs": 0}

            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(
                    root,
                    initial_project=str(eprj),
                    initial_task="只在原理图 R2 的现有说明末尾追加 [B2测试]，其余保持原样。",
                    cli=str(sentinel),
                    planner_fn=_make_fake_r2_planner(tmp_dir, counter),
                    env={},
                )

                # 用例 A：确认前篡改磁盘上的 03_plan.json -> 在创建候选与调用写入器前拦截。
                self.assertTrue(app.start_planning())
                _wait_until_idle(root, app)
                task_dir_a = Path(app._current_task_dir)
                plan_path = task_dir_a / "03_plan.json"
                plan_data = json.loads(plan_path.read_text(encoding="utf-8"))
                plan_data["target"]["new_value"] = "被暗中替换的新说明"
                plan_path.write_text(json.dumps(plan_data, ensure_ascii=False, indent=2), encoding="utf-8")

                self.assertTrue(app.confirm_and_execute())
                _wait_until_idle(root, app)
                self.assertEqual(app.stage_badge_var.get(), "执行失败")
                self.assertIn("PLAN_TAMPERED", app.progress_detail_var.get())
                self.assertIn("确认冻结阶段", app.result_text.get("1.0", tk.END))
                self.assertFalse((task_dir_a / "05_candidate_copy").exists())
                self.assertFalse(flag.exists())
                self.assertEqual(str(app.open_candidate_btn.cget("state")), "disabled")
                self.assertEqual(str(app.open_dir_btn.cget("state")), "normal")
                self.assertEqual(str(app.generate_btn.cget("state")), "normal")

                # 用例 B：确认前原工程文件被外部修改 -> 在创建候选与调用写入器前拦截 BASELINE_CHANGED。
                self.assertTrue(app.start_planning())
                _wait_until_idle(root, app)
                task_dir_b = Path(app._current_task_dir)
                pcb_path = project / "pcb" / "PCB1.epcb2"
                pcb_path.write_text(pcb_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")

                self.assertTrue(app.confirm_and_execute())
                _wait_until_idle(root, app)
                self.assertEqual(app.stage_badge_var.get(), "执行失败")
                self.assertIn("BASELINE_CHANGED", app.progress_detail_var.get())
                self.assertIn("确认冻结阶段", app.result_text.get("1.0", tk.END))
                self.assertFalse((task_dir_b / "05_candidate_copy").exists())
                self.assertFalse(flag.exists())
                self.assertEqual(str(app.open_candidate_btn.cget("state")), "disabled")
                self.assertEqual(str(app.open_dir_btn.cget("state")), "normal")
                self.assertEqual(str(app.generate_btn.cget("state")), "normal")
            finally:
                root.destroy()

    def test_rejected_and_error_outcomes_display_reasons_and_disable_delivery(self):
        with TemporaryDirectory(prefix="BoardGuard-B2拒绝与失败展示-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            eprj = project / "demo.eprj3"
            counter = {"plan_runs": 0}
            opened_reports = []
            scenarios = [
                (
                    "目标未达成",
                    lambda task_dir, cli=None: _build_synthetic_verified_result(
                        task_dir,
                        project,
                        overall_status="FAIL",
                        v_status="FAIL",
                        exit_code=1,
                        actual="第二个电阻说明",
                        expected="第二个电阻说明 [B2测试]",
                        findings=["目标未达成：R2.Description 重开读回值与预期不符"],
                    ),
                    "目标未达成",
                    True,
                ),
                (
                    "额外删件",
                    lambda task_dir, cli=None: _build_synthetic_verified_result(
                        task_dir,
                        project,
                        overall_status="FAIL",
                        v_status="FAIL",
                        exit_code=1,
                        findings=["存在未授权设计变更"],
                        unapproved={"removed": ["C1"]},
                    ),
                    "C1",
                    True,
                ),
                (
                    "受保护文件变化",
                    lambda task_dir, cli=None: _build_synthetic_verified_result(
                        task_dir,
                        project,
                        overall_status="FAIL",
                        v_status="FAIL",
                        exit_code=1,
                        findings=["受保护文件发生变化"],
                        protected_files=["pcb/PCB1.epcb2"],
                    ),
                    "pcb/PCB1.epcb2",
                    True,
                ),
                (
                    "证据不足",
                    lambda task_dir, cli=None: _build_synthetic_verified_result(
                        task_dir,
                        project,
                        overall_status="UNKNOWN",
                        v_status="UNKNOWN",
                        exit_code=2,
                        findings=["未能从重开读回中确认原理图状态"],
                    ),
                    "证据不足",
                    True,
                ),
                (
                    "执行异常",
                    lambda task_dir, cli=None: (_ for _ in ()).throw(
                        BoardGuardError("EDA_WRITE_FAILED", "嘉立创专业版保存超时", exit_code=2)
                    ),
                    "EDA_WRITE_FAILED",
                    False,
                ),
            ]
            current = {"fn": None}

            def _confirm_exec(**kwargs):
                return run_desktop_confirm_and_execute(
                    confirm_fn=confirm_plan_step,
                    execute_fn=lambda task_dir, cli=None: current["fn"](task_dir, cli=cli),
                    **kwargs,
                )

            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(
                    root,
                    initial_project=str(eprj),
                    initial_task="只在原理图 R2 的现有说明末尾追加 [B2测试]，其余保持原样。",
                    planner_fn=_make_fake_r2_planner(tmp_dir, counter),
                    confirm_execute_fn=_confirm_exec,
                    open_report_fn=lambda path: opened_reports.append(path),
                    env={},
                )

                for name, exec_fn, expected_keyword, expect_report in scenarios:
                    with self.subTest(case=name):
                        current["fn"] = exec_fn
                        self.assertTrue(app.start_planning())
                        _wait_until_idle(root, app)
                        self.assertTrue(app.confirm_and_execute())
                        _wait_until_idle(root, app)

                        result_body = app.result_text.get("1.0", tk.END)
                        self.assertIn(expected_keyword, result_body)
                        self.assertEqual(str(app.open_candidate_btn.cget("state")), "disabled")
                        self.assertEqual(str(app.open_dir_btn.cget("state")), "normal")
                        self.assertEqual(str(app.generate_btn.cget("state")), "normal")

                        if expect_report:
                            self.assertEqual(str(app.view_report_btn.cget("state")), "normal")
                            before_n = len(opened_reports)
                            self.assertTrue(app.open_verification_report())
                            self.assertEqual(len(opened_reports), before_n + 1)
                            self.assertTrue(Path(opened_reports[-1]).is_file())
                        else:
                            self.assertIn("执行与独立验收阶段", result_body)
                            self.assertEqual(str(app.view_report_btn.cget("state")), "disabled")
            finally:
                root.destroy()

    def test_candidate_tampered_after_pass_blocked_before_eda_open_and_positive_open_args(self):
        with TemporaryDirectory(prefix="BoardGuard-B2候选替换T6-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            eprj = project / "demo.eprj3"
            sentinel, flag = _make_verified_cli_sentinel(tmp_dir)
            counter = {"plan_runs": 0}
            opened_commands = []
            opened_reports = []

            def _fake_subprocess_run(command, **kwargs):
                opened_commands.append(command)
                valid_resp = {
                    "ok": True,
                    "value": {
                        "sessionId": "sess-gui-001",
                        "renderId": 9,
                        "path": str(eprj.resolve()),
                        "headless": False,
                    },
                    "logs": [],
                    "durationMs": 210,
                }
                return mock.Mock(returncode=0, stdout=json.dumps(valid_resp, ensure_ascii=False) + "\n", stderr="")

            # 1. 直接核对 open_project_in_gui 组装的嘉立创打开命令参数与回执字段校验。
            with mock.patch("boardguard.adapters.easyeda.subprocess.run", side_effect=_fake_subprocess_run):
                open_res = open_project_in_gui(
                    cli=str(sentinel),
                    project_dir=project,
                    evidence_dir=tmp_dir / "open-ev",
                )
            self.assertTrue(open_res["ok"])
            self.assertEqual(open_res["session_id"], "sess-gui-001")
            self.assertFalse(open_res["headless"])
            self.assertEqual(open_res["opened_path"], str(eprj.resolve()))
            self.assertEqual(
                opened_commands[-1],
                [str(sentinel.resolve()), "open", "--path", str(eprj.resolve()), "--headless", "false"],
            )

            # 2. 桌面验收通过后，在候选目录篡改受保护文件 pcb/PCB1.epcb2，点击「打开候选工程」须在调用嘉立创前拦截。
            def _confirm_exec(**kwargs):
                return run_desktop_confirm_and_execute(
                    confirm_fn=confirm_plan_step,
                    execute_fn=lambda task_dir, cli=None: _build_synthetic_verified_result(task_dir, project),
                    **kwargs,
                )

            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(
                    root,
                    initial_project=str(eprj),
                    initial_task="只在原理图 R2 的现有说明末尾追加 [B2测试]，其余保持原样。",
                    cli=str(sentinel),
                    planner_fn=_make_fake_r2_planner(tmp_dir, counter),
                    confirm_execute_fn=_confirm_exec,
                    open_candidate_fn=open_project_in_gui,
                    open_report_fn=lambda path: opened_reports.append(path),
                    env={},
                )
                self.assertTrue(app.start_planning())
                _wait_until_idle(root, app)
                self.assertTrue(app.confirm_and_execute())
                _wait_until_idle(root, app)

                self.assertEqual(str(app.open_candidate_btn.cget("state")), "normal")
                task_root = Path(app._current_task_dir)
                report_path = task_root / "06_verification" / "验收报告.json"
                original_report_bytes = report_path.read_bytes()

                # 篡改通过后的候选受保护 PCB 文件。
                candidate_pcb = task_root / "05_candidate_copy" / "pcb" / "PCB1.epcb2"
                candidate_pcb.write_text(candidate_pcb.read_text(encoding="utf-8") + "\n", encoding="utf-8")

                self.assertTrue(app.open_candidate_project())
                _wait_until_idle(root, app)

                # 必须在调用嘉立创 CLI 之前拦截，且保留原验收报告与拦截记录。
                self.assertFalse(flag.exists())
                self.assertEqual(app.stage_badge_var.get(), "已阻止打开")
                self.assertIn("候选已变化，需要重新验收", app.progress_detail_var.get())
                self.assertIn("pcb/PCB1.epcb2", app.result_text.get("1.0", tk.END))
                self.assertEqual(str(app.open_candidate_btn.cget("state")), "disabled")
                self.assertEqual(str(app.view_report_btn.cget("state")), "normal")
                self.assertEqual(str(app.open_dir_btn.cget("state")), "normal")
                self.assertEqual(report_path.read_bytes(), original_report_bytes)
                self.assertTrue(app.open_verification_report())
                self.assertEqual(Path(opened_reports[-1]), report_path)

                interceptions = json.loads((task_root / "08_delivery_interceptions.json").read_text(encoding="utf-8"))
                self.assertEqual(len(interceptions), 1)
                self.assertEqual(interceptions[0]["reason"], "CANDIDATE_TAMPERED")
                self.assertEqual(interceptions[0]["changed_files"], ["pcb/PCB1.epcb2"])
                self.assertFalse(interceptions[0]["eda_open_invoked"])
            finally:
                root.destroy()

    def test_small_window_920x668_b2_controls_and_result_readable(self):
        with TemporaryDirectory(prefix="BoardGuard-B2小窗口-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            eprj = project / "demo.eprj3"
            counter = {"plan_runs": 0}

            def _confirm_exec(**kwargs):
                return run_desktop_confirm_and_execute(
                    confirm_fn=confirm_plan_step,
                    execute_fn=lambda task_dir, cli=None: _build_synthetic_verified_result(task_dir, project),
                    **kwargs,
                )

            root = tk.Tk()
            try:
                root.attributes("-alpha", 0.0)
            except tk.TclError:
                pass
            try:
                app = BoardGuardDesktopApp(
                    root,
                    initial_project=str(eprj),
                    initial_task="只在原理图 R2 的现有说明末尾追加 [B2测试]，其余保持原样。",
                    planner_fn=_make_fake_r2_planner(tmp_dir, counter),
                    confirm_execute_fn=_confirm_exec,
                    env={},
                )
                root.geometry("920x668")
                root.update_idletasks()
                root.update()
                self.assertEqual(root.winfo_width(), 920)
                self.assertEqual(root.winfo_height(), 668)

                self.assertTrue(app.start_planning())
                _wait_until_idle(root, app)

                win_x = root.winfo_rootx()
                win_y = root.winfo_rooty()
                win_w = root.winfo_width()
                win_h = root.winfo_height()

                # 顶部「等待确认」和「确认执行」以及底部三个按钮全部位于 920x668 可见区内。
                for widget in (
                    app.plan_status_badge,
                    app.confirm_btn,
                    app.open_candidate_btn,
                    app.view_report_btn,
                    app.open_dir_btn,
                ):
                    left = widget.winfo_rootx() - win_x
                    top = widget.winfo_rooty() - win_y
                    right = left + widget.winfo_width()
                    bottom = top + widget.winfo_height()
                    self.assertGreaterEqual(left, 0)
                    self.assertGreaterEqual(top, 0)
                    self.assertLessEqual(right, win_w)
                    self.assertLessEqual(bottom, win_h)

                linespace = tkfont.Font(font=app.old_value_text.cget("font")).metrics("linespace")
                for box in (app.old_value_text, app.new_value_text, app.scope_text, app.result_text):
                    self.assertGreaterEqual(box.winfo_height(), linespace * 3)

                # 点击确认执行后，结果区展示通过详情，底部交付按钮全部可用且仍在窗口内。
                self.assertTrue(app.confirm_and_execute())
                _wait_until_idle(root, app)
                self.assertEqual(app.plan_status_var.get(), "验收通过")
                self.assertIn("验收结论：通过", app.result_text.get("1.0", tk.END))
                self.assertEqual(str(app.open_candidate_btn.cget("state")), "normal")
                self.assertEqual(str(app.view_report_btn.cget("state")), "normal")
                self.assertEqual(str(app.open_dir_btn.cget("state")), "normal")

                # 恢复默认窗口大小，全部正文无裁剪。
                app._fit_window_geometry()
                root.update_idletasks()
                root.update()
                self.assertEqual(app.plan_body_canvas.yview(), (0.0, 1.0))

                # 验证内置验收报告查看弹窗可正常打开与关闭。
                self.assertTrue(app.open_verification_report())
                root.update_idletasks()
                self.assertIsNotNone(app._report_window)
                self.assertTrue(app._report_window.winfo_exists())
                app._report_window.destroy()
            finally:
                root.destroy()

    def test_delivery_eligibility_gate_requires_all_five_conditions(self):
        base = {
            "overall_status": "PASS",
            "original_preserved": True,
            "candidate_matches_verified_report": True,
            "candidate_path": "/tmp/cand",
            "candidate_hashes": {"demo.eprj3": "abc123"},
            "verification": {"status": "PASS", "exit_code": 0, "report_path": "/tmp/report.json"},
        }
        self.assertTrue(is_candidate_delivery_eligible(base))

        mutations = [
            lambda d: d.__setitem__("overall_status", "FAIL"),
            lambda d: d["verification"].__setitem__("status", "FAIL"),
            lambda d: d["verification"].__setitem__("exit_code", 1),
            lambda d: d.__setitem__("original_preserved", False),
            lambda d: d.__setitem__("candidate_matches_verified_report", False),
            lambda d: d.__setitem__("candidate_hashes", {}),
            lambda d: d.pop("candidate_hashes", None),
        ]
        for mutate in mutations:
            copy_obj = json.loads(json.dumps(base))
            mutate(copy_obj)
            self.assertFalse(is_candidate_delivery_eligible(copy_obj))

    def test_candidate_and_report_both_tampered_blocked_as_delivery_report_mismatch(self):
        with TemporaryDirectory(prefix="BoardGuard-B2候选与报告同改-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            eprj = project / "demo.eprj3"
            sentinel, flag = _make_verified_cli_sentinel(tmp_dir)
            counter = {"plan_runs": 0}
            opened_reports = []

            def _confirm_exec(**kwargs):
                return run_desktop_confirm_and_execute(
                    confirm_fn=confirm_plan_step,
                    execute_fn=lambda task_dir, cli=None: _build_synthetic_verified_result(task_dir, project),
                    **kwargs,
                )

            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(
                    root,
                    initial_project=str(eprj),
                    initial_task="只在原理图 R2 的现有说明末尾追加 [B2测试]，其余保持原样。",
                    cli=str(sentinel),
                    planner_fn=_make_fake_r2_planner(tmp_dir, counter),
                    confirm_execute_fn=_confirm_exec,
                    open_candidate_fn=open_project_in_gui,
                    open_report_fn=lambda path: opened_reports.append(path),
                    env={},
                )

                # 用例 1：同时修改候选文件和磁盘报告里的 candidate_files，使两者自洽但与内存中验收记录不符。
                self.assertTrue(app.start_planning())
                _wait_until_idle(root, app)
                self.assertTrue(app.confirm_and_execute())
                _wait_until_idle(root, app)

                task_root = Path(app._current_task_dir)
                candidate_dir = task_root / "05_candidate_copy"
                candidate_pcb = candidate_dir / "pcb" / "PCB1.epcb2"
                candidate_pcb.write_text(candidate_pcb.read_text(encoding="utf-8") + "\n", encoding="utf-8")
                new_candidate_hashes = compute_manifest(candidate_dir)

                report_path = task_root / "06_verification" / "验收报告.json"
                tampered_report = json.loads(report_path.read_text(encoding="utf-8"))
                tampered_report["candidate_files"] = new_candidate_hashes
                report_path.write_text(json.dumps(tampered_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                tampered_report_bytes = report_path.read_bytes()

                self.assertTrue(app.open_candidate_project())
                _wait_until_idle(root, app)

                self.assertFalse(flag.exists())
                self.assertEqual(app.stage_badge_var.get(), "已阻止打开")
                self.assertEqual(app.plan_status_var.get(), "报告不符")
                self.assertIn("DELIVERY_REPORT_MISMATCH", app.progress_detail_var.get())
                self.assertIn("重新验收", app.result_text.get("1.0", tk.END))
                self.assertEqual(str(app.open_candidate_btn.cget("state")), "disabled")
                self.assertEqual(str(app.view_report_btn.cget("state")), "normal")
                self.assertEqual(str(app.open_dir_btn.cget("state")), "normal")
                self.assertEqual(report_path.read_bytes(), tampered_report_bytes)
                self.assertTrue(app.open_verification_report())
                self.assertEqual(Path(opened_reports[-1]), report_path)

                interceptions = json.loads((task_root / "08_delivery_interceptions.json").read_text(encoding="utf-8"))
                self.assertEqual(len(interceptions), 1)
                self.assertEqual(interceptions[0]["reason"], "DELIVERY_REPORT_MISMATCH")
                self.assertEqual(interceptions[0]["changed_files"], ["pcb/PCB1.epcb2"])
                self.assertEqual(interceptions[0]["live_diff_files"], ["pcb/PCB1.epcb2"])
                self.assertFalse(interceptions[0]["eda_open_invoked"])

                # 用例 2：磁盘报告内容损坏（非法 JSON）同样返回 DELIVERY_REPORT_MISMATCH 并留拦截记录。
                self.assertTrue(app.start_planning())
                _wait_until_idle(root, app)
                self.assertTrue(app.confirm_and_execute())
                _wait_until_idle(root, app)

                task_root_2 = Path(app._current_task_dir)
                bad_report_path = task_root_2 / "06_verification" / "验收报告.json"
                bad_report_path.write_text("{corrupt-json", encoding="utf-8")
                bad_bytes = bad_report_path.read_bytes()

                self.assertTrue(app.open_candidate_project())
                _wait_until_idle(root, app)

                self.assertFalse(flag.exists())
                self.assertEqual(app.stage_badge_var.get(), "已阻止打开")
                self.assertIn("DELIVERY_REPORT_MISMATCH", app.progress_detail_var.get())
                self.assertEqual(str(app.open_candidate_btn.cget("state")), "disabled")
                self.assertEqual(bad_report_path.read_bytes(), bad_bytes)
                interceptions_2 = json.loads((task_root_2 / "08_delivery_interceptions.json").read_text(encoding="utf-8"))
                self.assertEqual(interceptions_2[0]["reason"], "DELIVERY_REPORT_MISMATCH")
                self.assertFalse(interceptions_2[0]["eda_open_invoked"])
            finally:
                root.destroy()

    def test_open_project_in_gui_rejects_invalid_zero_exit_responses_and_ui_shows_failure(self):
        with TemporaryDirectory(prefix="BoardGuard-B2打开回执校验-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            eprj = project / "demo.eprj3"
            other_eprj = tmp_dir / "other" / "other.eprj3"
            other_eprj.parent.mkdir(parents=True, exist_ok=True)
            other_eprj.write_text("{}", encoding="utf-8")
            sentinel, _ = _make_verified_cli_sentinel(tmp_dir)
            counter = {"plan_runs": 0}

            def _confirm_exec(**kwargs):
                return run_desktop_confirm_and_execute(
                    confirm_fn=confirm_plan_step,
                    execute_fn=lambda task_dir, cli=None: _build_synthetic_verified_result(task_dir, project),
                    **kwargs,
                )

            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(
                    root,
                    initial_project=str(eprj),
                    initial_task="只在原理图 R2 的现有说明末尾追加 [B2测试]，其余保持原样。",
                    cli=str(sentinel),
                    planner_fn=_make_fake_r2_planner(tmp_dir, counter),
                    confirm_execute_fn=_confirm_exec,
                    open_candidate_fn=open_project_in_gui,
                    env={},
                )
                self.assertTrue(app.start_planning())
                _wait_until_idle(root, app)
                self.assertTrue(app.confirm_and_execute())
                _wait_until_idle(root, app)

                task_root = Path(app._current_task_dir)
                cand_eprj = (task_root / "05_candidate_copy" / "demo.eprj3").resolve()

                bad_outputs = [
                    ("空输出", ""),
                    ("非JSON格式", "opened ok maybe"),
                    ("ok不为true", json.dumps({"ok": False, "error": "open rejected"}, ensure_ascii=False)),
                    (
                        "缺少sessionId",
                        json.dumps({"ok": True, "value": {"sessionId": "", "path": str(cand_eprj), "headless": False}}, ensure_ascii=False),
                    ),
                    (
                        "路径不符",
                        json.dumps({"ok": True, "value": {"sessionId": "sess-1", "path": str(other_eprj), "headless": False}}, ensure_ascii=False),
                    ),
                    (
                        "返回隐藏会话headless=true",
                        json.dumps({"ok": True, "value": {"sessionId": "sess-1", "path": str(cand_eprj), "headless": True}}, ensure_ascii=False),
                    ),
                ]

                for case_name, raw_stdout in bad_outputs:
                    with self.subTest(case=case_name):
                        fake_proc = mock.Mock(returncode=0, stdout=raw_stdout, stderr="")
                        with mock.patch("boardguard.adapters.easyeda.subprocess.run", return_value=fake_proc):
                            # 直接调用适配器应返回 EDA_OPEN_FAILED。
                            direct_ev = tmp_dir / f"ev-{case_name}"
                            with self.assertRaises(BoardGuardError) as ctx:
                                open_project_in_gui(
                                    cli=str(sentinel),
                                    project_dir=task_root / "05_candidate_copy",
                                    evidence_dir=direct_ev,
                                )
                            self.assertEqual(ctx.exception.code, "EDA_OPEN_FAILED")
                            self.assertEqual((direct_ev / "open-candidate.json").read_text(encoding="utf-8"), raw_stdout)

                            # 桌面端点击「打开候选工程」同样必须显示失败，绝不提示打开成功。
                            self.assertTrue(app.open_candidate_project())
                            _wait_until_idle(root, app)
                            self.assertEqual(app.stage_badge_var.get(), "执行失败")
                            self.assertIn("EDA_OPEN_FAILED", app.progress_detail_var.get())
                            self.assertIn("EDA_OPEN_FAILED", app.result_text.get("1.0", tk.END))
                            self.assertNotIn("已调用嘉立创EDA打开", app.progress_detail_var.get())
                            open_log = task_root / "08_delivery_open_evidence" / "open-candidate.json"
                            self.assertTrue(open_log.is_file())
                            self.assertEqual(open_log.read_text(encoding="utf-8"), raw_stdout)
            finally:
                root.destroy()

    def test_append_mode_highlight_mode_switch_invalidation_replace_and_negative_rejections(self):
        with TemporaryDirectory(prefix="BoardGuard-桌面追加保护-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            eprj = project / "demo.eprj3"
            original_hashes = compute_manifest(project)
            counter = {"plan_runs": 0}
            seen_modes = []
            custom_third = {"resp": None}

            def _planner(*, project_input, user_task, edit_mode="append", api_key, env, cli, on_progress):
                counter["plan_runs"] += 1
                seen_modes.append(edit_mode)
                if custom_third["resp"] is not None:
                    third = custom_third["resp"]
                elif edit_mode == "append":
                    third = _tool_response(
                        "c3",
                        "propose_description_append",
                        {"suffix": " [新增保护]\n追加第二行"},
                        response_id="resp-append",
                    )
                else:
                    third = _tool_response(
                        "c3",
                        "propose_description",
                        {"new_value": "用户明确替换的新说明"},
                        response_id="resp-replace",
                    )
                fake = FakeModelClient(
                    [
                        _tool_response("c1", "find_component", {"designator": "R2"}, response_id="r1"),
                        _tool_response(
                            "c2",
                            "get_attribute",
                            {"component_id": "comp-r2-a", "field": "Description"},
                            response_id="r2",
                        ),
                        third,
                    ]
                )
                return run_desktop_planning(
                    project_input=project_input,
                    user_task=user_task,
                    edit_mode=edit_mode,
                    model_client=fake,
                    task_dir=tmp_dir / f"mode-task-{counter['plan_runs']}",
                    use_eda_probe=False,
                    on_progress=on_progress,
                )

            def _confirm_exec(**kwargs):
                return run_desktop_confirm_and_execute(
                    confirm_fn=confirm_plan_step,
                    execute_fn=lambda task_dir, cli=None: _build_synthetic_verified_result(
                        task_dir,
                        project,
                        actual="用户明确替换的新说明",
                        expected="用户明确替换的新说明",
                    ),
                    **kwargs,
                )

            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(
                    root,
                    initial_project=str(eprj),
                    initial_task="在原理图 R2 说明末尾追加以下内容（逐字保留前导空格与换行）：\n```\n [新增保护]\n追加第二行\n```",
                    planner_fn=_planner,
                    confirm_execute_fn=_confirm_exec,
                    env={},
                )
                # 1. 默认选项必须是「追加说明」。
                self.assertEqual(app.edit_mode_var.get(), "append")

                # 2. 追加模式生成计划：只高亮新增部分（含前导空格与换行），原文不高亮。
                self.assertTrue(app.start_planning())
                _wait_until_idle(root, app)
                self.assertEqual(seen_modes[-1], "append")
                self.assertEqual(app.plan_status_var.get(), "等待确认")
                self.assertEqual(app.plan_mode_var.get(), "追加说明")
                self.assertEqual(str(app.confirm_btn.cget("state")), "normal")
                self.assertEqual(app.old_value_text.get("1.0", "end-1c"), "第二个电阻说明")
                self.assertEqual(app.new_value_text.get("1.0", "end-1c"), "第二个电阻说明 [新增保护]\n追加第二行")

                ranges = app.new_value_text.tag_ranges("appended_highlight")
                self.assertEqual(len(ranges), 2)
                self.assertEqual(app.new_value_text.get(ranges[0], ranges[1]), " [新增保护]\n追加第二行")
                self.assertEqual(app.new_value_text.get("1.0", ranges[0]), "第二个电阻说明")
                self.assertEqual(app.append_legend_label.winfo_manager(), "pack")

                # 3. 切换到「替换整条说明」：旧计划立即失效，确认按钮禁用，无法执行旧计划。
                app.edit_mode_var.set("replace")
                root.update()
                self.assertEqual(app.plan_status_var.get(), "计划已失效")
                self.assertEqual(str(app.confirm_btn.cget("state")), "disabled")
                self.assertFalse(app.confirm_and_execute())

                # 4. 在明确选择替换模式下同步明确替换目标并重新规划执行：原有整段编辑流程可用，且不显示追加高亮。
                app.task_text.delete("1.0", tk.END)
                app.task_text.insert("1.0", "请把原理图 R2 的说明整条替换为“用户明确替换的新说明”，不要保留原文。")
                root.update()
                self.assertTrue(app.start_planning())
                _wait_until_idle(root, app)
                self.assertEqual(seen_modes[-1], "replace")
                self.assertEqual(app.plan_status_var.get(), "等待确认")
                self.assertEqual(app.plan_mode_var.get(), "替换整条说明")
                self.assertEqual(app.new_value_text.get("1.0", "end-1c"), "用户明确替换的新说明")
                self.assertEqual(app.new_value_text.tag_ranges("appended_highlight"), ())
                self.assertEqual(app.append_legend_label.winfo_manager(), "")

                self.assertTrue(app.confirm_and_execute())
                _wait_until_idle(root, app)
                self.assertEqual(app.plan_status_var.get(), "验收通过")

                # 5. 切回追加模式，依次测试模型试图删旧文字（旧工具 / 夹带 new_value / 空白后缀）：
                #    均须在桌面拒绝，无 03_plan.json，无待确认按钮，无工程写入。
                app.edit_mode_var.set("append")
                root.update()
                for label, bad_resp, expected_code in (
                    (
                        "旧整段替换工具",
                        _tool_response("c3", "propose_description", {"new_value": "试图删掉原文"}),
                        "UNEXPECTED_TOOL_NAME",
                    ),
                    (
                        "追加工具夹带new_value",
                        _tool_response(
                            "c3",
                            "propose_description_append",
                            {"suffix": " [追加]", "new_value": "试图删掉原文"},
                        ),
                        "INVALID_TOOL_ARGUMENTS",
                    ),
                    (
                        "空白后缀",
                        _tool_response("c3", "propose_description_append", {"suffix": "  \n  "}),
                        "INVALID_TOOL_ARGUMENTS",
                    ),
                ):
                    with self.subTest(negative=label):
                        custom_third["resp"] = bad_resp
                        self.assertTrue(app.start_planning())
                        _wait_until_idle(root, app)
                        self.assertEqual(app.stage_badge_var.get(), "执行失败")
                        self.assertIn(expected_code, app.progress_detail_var.get())
                        self.assertEqual(str(app.confirm_btn.cget("state")), "disabled")
                        self.assertFalse(app.confirm_and_execute())
                        tdir = Path(app._current_task_dir)
                        self.assertFalse((tdir / "03_plan.json").exists())
                        self.assertFalse((tdir / "05_execution.json").exists())
                        self.assertEqual(compute_manifest(project), original_hashes)
            finally:
                root.destroy()


if __name__ == "__main__":
    unittest.main()
