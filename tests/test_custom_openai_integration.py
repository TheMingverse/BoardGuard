"""BoardGuard 自定义 OpenAI 兼容模型（本地标准库 HTTP 模拟服务）+ 真实嘉立创EDA 端到端联调脚本。

说明：本脚本使用 Python 标准库本地 HTTP 服务模拟 OpenAI Chat Completions 接口（非真实第三方云端服务），
从桌面窗口完成：自定义设置保存 -> 重开恢复 -> 测试连接 -> 三轮工具调用生成追加计划 -> 点击确认执行
-> 真实嘉立创EDA修改保存、重开与独立验收（PASS，退出码 0，原件 5 文件指纹一致）。
"""

import argparse
from datetime import datetime
from pathlib import Path
import sys
import tkinter as tk
from uuid import uuid4

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
CORE_TOOLS = REPO_ROOT / "核心工具"
if str(CORE_TOOLS) not in sys.path:
    sys.path.insert(0, str(CORE_TOOLS))

from boardguard.adapters.easyeda import resolve_cli  # noqa: E402
from boardguard.adapters.model_settings import ModelSettingsStore  # noqa: E402
from boardguard.adapters.openai_compatible import MODEL_PROVIDER_CUSTOM  # noqa: E402
from boardguard.adapters.windows_credentials import WindowsCredentialStore  # noqa: E402
from boardguard.core.project import compute_manifest  # noqa: E402
from boardguard.desktop.app import BoardGuardDesktopApp, _enable_windows_dpi_awareness  # noqa: E402
from boardguard.workflow.planner import run_desktop_planning  # noqa: E402
from tests.test_custom_openai_compatible import LocalMockOpenAIServer, _wait_idle  # noqa: E402
from tests.test_phase_b2_integration import _capture_tk_window_png  # noqa: E402
from 复跑公开样例 import (  # noqa: E402
    ARCHIVE,
    MANIFEST_PATH,
    download_official_sample,
    materialize_sample,
    verify_local_sample,
)
from 独立验收 import read_json, write_json  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", default=None, help="嘉立创专业版 CLI 路径，默认从 PATH 查找")
    parser.add_argument("--sample-dir", type=Path, default=None, help="已下载的同版本公开电子徽章样例目录")
    parser.add_argument("--designator", default="C2", help="联调目标位号（默认 C2）")
    parser.add_argument("--capture-screenshots", action="store_true", help="保存真实桌面窗口实机截图")
    options = parser.parse_args()

    manifest = read_json(MANIFEST_PATH)
    expected_files = manifest["files"]
    if options.sample_dir is not None:
        loaded = verify_local_sample(options.sample_dir, expected_files)
    else:
        loaded = download_official_sample(manifest)
    cli = resolve_cli(options.cli)

    run_dir = ARCHIVE / ("自定义OpenAI联调-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    run_dir.mkdir(parents=True)
    original_project = run_dir / "公开样例原件"
    materialize_sample(original_project, loaded, expected_files)
    original_before = compute_manifest(original_project)
    eprj_path = next(original_project.glob("*.eprj3"))

    task_dir = run_dir / "任务证据"
    screenshot_dir = run_dir / "实机截图"
    settings_path = run_dir / "local_model_settings.json"
    screenshots = {}
    print(run_dir, flush=True)

    designator = options.designator
    suffix = " [BoardGuard 自定义OpenAI追加联调]"
    user_task = f"只在原理图器件 {designator} 的说明字段（Description）末尾追加{suffix}，其他内容保持原样。"
    model_name = "local-openai-compat-v1"
    api_key_token = f"local-http-token-{uuid4().hex[:12]}"

    cred_prefix = f"BoardGuard/Tests/CustomCompatE2E-{uuid4().hex[:12]}"
    created_targets = set()

    def _cred_factory(target):
        full_target = f"{cred_prefix}/{target}"
        created_targets.add(full_target)
        return WindowsCredentialStore(full_target)

    _enable_windows_dpi_awareness()
    try:
        with LocalMockOpenAIServer(
            expected_api_key=api_key_token,
            expected_model=model_name,
            mode="append_tools",
            designator=designator,
            suffix=suffix,
        ) as server:
            # 1. 首次打开窗口：选择自定义 OpenAI 兼容，填写基础地址/模型/密钥，测试连接并保存设置。
            root1 = tk.Tk()
            if not options.capture_screenshots:
                try:
                    root1.attributes("-alpha", 0.0)
                except tk.TclError:
                    pass
            try:
                app1 = BoardGuardDesktopApp(
                    root1,
                    cli=cli,
                    env={},
                    settings_store=ModelSettingsStore(settings_path),
                    credential_store_factory=_cred_factory,
                )
                app1.model_provider_var.set(MODEL_PROVIDER_CUSTOM)
                app1.custom_endpoint_var.set(server.base_url)
                app1.api_key_var.set(api_key_token)
                root1.update_idletasks()
                root1.update()

                assert not app1.custom_model_var.get()
                assert app1.start_model_discovery(), "模型列表获取未启动"
                _wait_idle(root1, lambda: app1._fetching_models, timeout=30.0)
                models = tuple(app1.custom_model_entry["values"])
                assert model_name in models, app1.model_status_var.get()
                app1.custom_model_entry.current(models.index(model_name))

                assert app1.start_connection_test(), "首次连接测试启动失败"
                _wait_idle(root1, lambda: app1._connection_testing, timeout=30.0)
                first_conn_status = app1.model_status_var.get()
                assert "连接成功" in first_conn_status and model_name in first_conn_status, (
                    f"首次连接测试异常: {first_conn_status}"
                )

                assert app1.save_model_settings(), "保存自定义模型设置失败"
                assert app1.api_key_var.get() == "", "保存后未清空密钥输入框"
                saved_status_after_save = app1.model_status_var.get()
                assert "当前地址已保存密钥" in saved_status_after_save
                assert api_key_token not in settings_path.read_text(encoding="utf-8")
            finally:
                if root1.winfo_exists():
                    root1.destroy()

            # 2. 重新打开窗口：验证设置与凭据自动恢复 -> 再次测试连接 -> 走真实嘉立创生成追加计划与独立验收。
            def _real_http_planner(**kwargs):
                return run_desktop_planning(task_dir=task_dir, use_eda_probe=True, **kwargs)

            root2 = tk.Tk()
            if not options.capture_screenshots:
                try:
                    root2.attributes("-alpha", 0.0)
                except tk.TclError:
                    pass
            try:
                app2 = BoardGuardDesktopApp(
                    root2,
                    initial_project=str(eprj_path),
                    initial_task=user_task,
                    cli=cli,
                    planner_fn=_real_http_planner,
                    env={},
                    settings_store=ModelSettingsStore(settings_path),
                    credential_store_factory=_cred_factory,
                )
                root2.update_idletasks()
                root2.update()

                assert app2.model_provider_var.get() == MODEL_PROVIDER_CUSTOM
                assert app2.custom_endpoint_var.get() == server.base_url
                assert app2.custom_model_var.get() == model_name
                assert "当前地址已保存密钥" in app2.model_status_var.get()

                # 重开后直接点「测试连接」验证恢复后的密钥可用。
                assert app2.start_connection_test(), "重开后连接测试启动失败"
                _wait_idle(root2, lambda: app2._connection_testing, timeout=30.0)
                reopen_conn_status = app2.model_status_var.get()
                assert "连接成功" in reopen_conn_status and model_name in reopen_conn_status, (
                    f"重开后连接测试异常: {reopen_conn_status}"
                )

                if options.capture_screenshots:
                    root2.deiconify()
                    root2.lift()
                    screenshots["custom_settings_reopened_connected"] = _capture_tk_window_png(
                        root2, screenshot_dir / "01_自定义模型设置_重开连接成功.png"
                    )

                # 生成计划：本地 HTTP 服务 3 轮真实工具调用 + 真实嘉立创读回核对。
                assert app2.edit_mode_var.get() == "append"
                assert app2.start_planning(), "启动规划失败"
                _wait_idle(root2, lambda: app2._running, timeout=240.0)

                assert app2.plan_status_var.get() == "等待确认", (
                    f"计划状态异常: {app2.plan_status_var.get()} / {app2.progress_detail_var.get()}"
                )
                assert app2.plan_mode_var.get() == "追加说明"
                assert str(app2.confirm_btn.cget("state")) == "normal"

                hl_ranges = app2.new_value_text.tag_ranges("appended_highlight")
                assert len(hl_ranges) == 2
                highlighted_text = app2.new_value_text.get(hl_ranges[0], hl_ranges[1])
                assert highlighted_text == suffix

                if options.capture_screenshots:
                    root2.lift()
                    screenshots["custom_plan_awaiting_confirm"] = _capture_tk_window_png(
                        root2, screenshot_dir / "02_自定义模型等待确认_追加高亮.png"
                    )

                # 点击「确认执行」-> 真实嘉立创修改副本、保存、关闭、独立重开验收。
                assert app2.confirm_and_execute(), "确认执行触发失败"
                _wait_idle(root2, lambda: app2._running, timeout=240.0)

                assert app2.plan_status_var.get() == "验收通过", (
                    f"验收状态异常: {app2.plan_status_var.get()} / {app2.progress_detail_var.get()}"
                )
                assert str(app2.open_candidate_btn.cget("state")) == "normal"
                assert str(app2.view_report_btn.cget("state")) == "normal"

                if options.capture_screenshots:
                    root2.lift()
                    screenshots["custom_verified_pass"] = _capture_tk_window_png(
                        root2, screenshot_dir / "03_自定义模型验收通过.png"
                    )
            finally:
                if root2.winfo_exists():
                    root2.destroy()

            original_after = compute_manifest(original_project)
            plan = read_json(task_dir / "03_plan.json")
            plan_summary = read_json(task_dir / "03_desktop_plan_summary.json")
            exchange = read_json(task_dir / "03_model_exchange.json")
            audit = read_json(task_dir / "07_audit_summary.json")
            report = read_json(Path(audit["verification"]["report_path"]))

            # 2 次连接测试 + 3 轮工具规划 = 共 5 次真实 HTTP 请求
            tool_requests = [r for r in server.requests if isinstance(r.get("body"), dict) and r["body"].get("tools")]
            probe_requests = [r for r in server.requests if isinstance(r.get("body"), dict) and not r["body"].get("tools")]
            no_secret_in_artifacts = all(
                api_key_token not in f.read_text(encoding="utf-8", errors="replace")
                for f in run_dir.rglob("*")
                if f.is_file() and f.suffix.lower() != ".png"
            )

            checks = {
                "model_selected_from_service_list": models == (model_name,)
                and server.model_requests == [("/v1/models", f"Bearer {api_key_token}", None)],
                "probe_requests_count_two": len(probe_requests) == 2,
                "tool_requests_strictly_three": len(tool_requests) == 3,
                "all_requests_hit_chat_completions_path": all(
                    r["path"] == "/v1/chat/completions" for r in server.requests
                ),
                "all_requests_used_standard_payload_no_thinking": all(
                    isinstance(r["body"], dict)
                    and r["body"].get("model") == model_name
                    and r["body"].get("stream") is False
                    and "thinking" not in r["body"]
                    for r in server.requests
                ),
                "tool_call_ids_matched_across_rounds": tool_requests[1]["body"]["messages"][-1]["tool_call_id"]
                == "call_http_find_1"
                and tool_requests[2]["body"]["messages"][-1]["tool_call_id"] == "call_http_attr_2",
                "settings_and_credential_reopened": exchange["provider"] == MODEL_PROVIDER_CUSTOM
                and exchange["endpoint"] == server.full_url
                and exchange["request_model"] == model_name
                and exchange["credential_source"] == "windows_credential_manager",
                "append_plan_preserves_original_and_highlights_suffix": plan["target"].get("edit_mode") == "append"
                and plan["target"].get("append_text") == suffix
                and plan["target"]["new_value"] == plan["target"]["current_value"] + suffix
                and plan_summary.get("edit_mode") == "append"
                and plan_summary.get("append_text") == suffix
                and highlighted_text == suffix,
                "no_secret_in_any_json_artifact": no_secret_in_artifacts,
                "overall_pass": audit["overall_status"] == "PASS",
                "verification_pass_exit_zero": audit["verification"]["status"] == "PASS"
                and audit["verification"]["exit_code"] == 0
                and report["status"] == "PASS",
                "target_reached": report["target"]["actual"] == plan["target"]["new_value"],
                "no_unapproved_protected_or_drc_issues": report["unapproved_native_changes"] == {}
                and report["changed_protected_files"] == []
                and report["new_schematic_drc_issues"] == [],
                "original_five_files_preserved": original_after == original_before == expected_files
                and audit["original_preserved"] is True,
            }
            passed = all(checks.values())
            summary_path = run_dir / "自定义OpenAI联调汇总.json"
            write_json(
                summary_path,
                {
                    "passed": passed,
                    "environment_label": "本机模拟模型服务 + 真实嘉立创 EDA",
                    "verification_status_label": "通用接入已完成联调，真实第三方待验收",
                    "model_mode": "LOCAL_HTTP_MOCK_OPENAI_WITH_REAL_EASYEDA",
                    "endpoint_entered": server.base_url,
                    "endpoint_normalized": server.full_url,
                    "model": model_name,
                    "designator": designator,
                    "edit_mode": plan["target"].get("edit_mode"),
                    "append_text": plan["target"].get("append_text"),
                    "old_value": plan["target"]["current_value"],
                    "new_value": plan["target"]["new_value"],
                    "actual_readback_value": report["target"]["actual"],
                    "highlighted_text": highlighted_text,
                    "original_hashes_before": original_before,
                    "original_hashes_after": original_after,
                    "first_connection_status": first_conn_status,
                    "reopen_connection_status": reopen_conn_status,
                    "probe_request_count": len(probe_requests),
                    "tool_request_count": len(tool_requests),
                    "task_dir": str(task_dir),
                    "verification_report": audit["verification"]["report_path"],
                    "audit_summary": str(task_dir / "07_audit_summary.json"),
                    "model_exchange": str(task_dir / "03_model_exchange.json"),
                    "screenshots": screenshots,
                    "checks": checks,
                },
            )
            print(f"{'PASS' if passed else 'FAIL'}  {summary_path}", flush=True)
            return 0 if passed else 1
    finally:
        for target in created_targets:
            try:
                WindowsCredentialStore(target).clear()
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
