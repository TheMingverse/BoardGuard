"""BoardGuard B 阶段第一步离线测试（使用可控假模型响应，单独标注，不消耗真实 API 额度）。"""

from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import tkinter as tk
import unittest
from unittest import mock
from urllib.error import HTTPError

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from boardguard.adapters.deepseek import (
    DEEPSEEK_API_URL,
    DEEPSEEK_MODEL,
    DEFAULT_TIMEOUT_SECONDS,
    DeepSeekClient,
    resolve_deepseek_api_key,
)
from boardguard.core.errors import BoardGuardError
from boardguard.desktop.app import BoardGuardDesktopApp
from boardguard.workflow.planner import MAX_MODEL_ROUNDS, run_desktop_planning
from tests.test_phase_a_unit import _create_synthetic_project, _make_verified_cli_sentinel


class FakeModelClient:
    """可控假模型客户端（仅用于离线单元测试，绝不冒充真实 DeepSeek 验收证据）。"""

    provider = "fake-test-model"
    endpoint = "fake://local-unit-test"
    credential_source = "fake_test_client"

    def __init__(self, responses, model=DEEPSEEK_MODEL):
        self.model = model
        self._responses = list(responses)
        self.seen_requests = []

    def chat_completions(self, messages, tools):
        # 深拷贝记录每一轮实际发给模型的消息和工具定义，供测试断言隔离边界。
        self.seen_requests.append(
            {
                "messages": json.loads(json.dumps(messages, ensure_ascii=False)),
                "tools": json.loads(json.dumps(tools, ensure_ascii=False)),
            }
        )
        if not self._responses:
            raise AssertionError("假模型响应序列已耗尽")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _tool_response(call_id, name, arguments_dict, *, response_id="resp-fake-1", response_model="deepseek-flash"):
    return {
        "request_model": DEEPSEEK_MODEL,
        "response_model": response_model,
        "response_id": response_id,
        "finish_reason": "tool_calls",
        "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        "message": {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(arguments_dict, ensure_ascii=False),
                    },
                }
            ],
        },
    }


def _text_response(text, *, response_id="resp-text-1"):
    return {
        "request_model": DEEPSEEK_MODEL,
        "response_model": "deepseek-flash",
        "response_id": response_id,
        "finish_reason": "stop",
        "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        "message": {
            "role": "assistant",
            "content": text,
            "tool_calls": [],
        },
    }


class DeepSeekAdapterTests(unittest.TestCase):
    def test_credential_resolution_priority_and_missing_error(self):
        key, src = resolve_deepseek_api_key(ui_key="sk-window-1", env={"DEEPSEEK_API_KEY": "sk-env-2"})
        self.assertEqual(key, "sk-window-1")
        self.assertEqual(src, "window_input")

        key2, src2 = resolve_deepseek_api_key(ui_key="   ", env={"DEEPSEEK_API_KEY": "sk-env-2"})
        self.assertEqual(key2, "sk-env-2")
        self.assertEqual(src2, "env:DEEPSEEK_API_KEY")

        with self.assertRaises(BoardGuardError) as ctx:
            resolve_deepseek_api_key(ui_key="", env={})
        self.assertEqual(ctx.exception.code, "MISSING_API_KEY")

    def test_http_request_parameters_and_error_classification(self):
        secret = "sk-super-secret-do-not-leak-999"
        client = DeepSeekClient(secret, credential_source="window_input")
        captured = {}

        class _FakeResponse:
            def __init__(self, body_bytes):
                self._body = body_bytes

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        ok_body = json.dumps(
            {
                "id": "chatcmpl-123",
                "model": "deepseek-flash",
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "find_component", "arguments": '{"designator":"R2"}'},
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
            }
        ).encode("utf-8")

        def _fake_urlopen(req, timeout):
            captured["url"] = req.full_url
            captured["timeout"] = timeout
            captured["auth"] = req.get_header("Authorization")
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeResponse(ok_body)

        with mock.patch("boardguard.adapters.deepseek.urlopen", side_effect=_fake_urlopen):
            res = client.chat_completions([{"role": "user", "content": "hi"}], [])

        self.assertEqual(captured["url"], DEEPSEEK_API_URL)
        self.assertEqual(captured["timeout"], DEFAULT_TIMEOUT_SECONDS)
        self.assertEqual(captured["auth"], f"Bearer {secret}")
        self.assertEqual(captured["body"]["model"], DEEPSEEK_MODEL)
        self.assertFalse(captured["body"]["stream"])
        self.assertEqual(captured["body"]["thinking"], {"type": "disabled"})
        self.assertEqual(captured["body"]["tool_choice"], "auto")
        self.assertEqual(res["response_id"], "chatcmpl-123")
        self.assertEqual(res["response_model"], "deepseek-flash")

        # HTTP 401 鉴权失败，且错误信息不得泄露密钥原文。
        err_401 = HTTPError(
            DEEPSEEK_API_URL,
            401,
            "Unauthorized",
            {},
            BytesIO(json.dumps({"error": {"message": f"Invalid key {secret}"}}).encode("utf-8")),
        )
        with mock.patch("boardguard.adapters.deepseek.urlopen", side_effect=err_401):
            with self.assertRaises(BoardGuardError) as ctx_401:
                client.chat_completions([{"role": "user", "content": "hi"}], [])
        self.assertEqual(ctx_401.exception.code, "MODEL_AUTH_FAILED")
        self.assertNotIn(secret, ctx_401.exception.message)

        # HTTP 429 限流。
        err_429 = HTTPError(DEEPSEEK_API_URL, 429, "Too Many Requests", {}, BytesIO(b'{"error":{"message":"rate limit"}}'))
        with mock.patch("boardguard.adapters.deepseek.urlopen", side_effect=err_429):
            with self.assertRaises(BoardGuardError) as ctx_429:
                client.chat_completions([{"role": "user", "content": "hi"}], [])
        self.assertEqual(ctx_429.exception.code, "MODEL_RATE_LIMITED")

        # 网络超时。
        with mock.patch("boardguard.adapters.deepseek.urlopen", side_effect=TimeoutError("timed out")):
            with self.assertRaises(BoardGuardError) as ctx_to:
                client.chat_completions([{"role": "user", "content": "hi"}], [])
        self.assertEqual(ctx_to.exception.code, "MODEL_TIMEOUT")

        # 无效 JSON 返回。
        with mock.patch("boardguard.adapters.deepseek.urlopen", return_value=_FakeResponse(b"not-json")):
            with self.assertRaises(BoardGuardError) as ctx_bad:
                client.chat_completions([{"role": "user", "content": "hi"}], [])
        self.assertEqual(ctx_bad.exception.code, "MODEL_RESPONSE_INVALID")


class PhaseBPlannerFakeModelTests(unittest.TestCase):
    """使用可控假模型验证桌面规划编排的正负例与边界。"""

    def test_fake_model_full_planning_chain_and_boundary(self):
        with TemporaryDirectory(prefix="BoardGuard-B阶段假模型正例-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            eprj_file = project / "demo.eprj3"
            task_dir = tmp_dir / "task"

            fake = FakeModelClient(
                [
                    _tool_response("call_find", "find_component", {"designator": "R2"}, response_id="resp-1"),
                    _tool_response(
                        "call_attr",
                        "get_attribute",
                        {"component_id": "comp-r2-a", "field": "Description"},
                        response_id="resp-2",
                    ),
                    _tool_response(
                        "call_prop",
                        "propose_description",
                        {"new_value": "第二个电阻说明 [B阶段计划测试]"},
                        response_id="resp-3",
                    ),
                ]
            )

            stages = []
            summary = run_desktop_planning(
                project_input=eprj_file,
                user_task="只在原理图 R2 的现有说明末尾追加 [B阶段计划测试]，其余保持原样。",
                edit_mode="replace",
                model_client=fake,
                task_dir=task_dir,
                use_eda_probe=False,
                on_progress=lambda stage, text: stages.append((stage, text)),
            )

            self.assertEqual(summary["status"], "AWAITING_CONFIRMATION")
            self.assertEqual(summary["edit_mode"], "replace")
            self.assertIsNone(summary["append_text"])
            self.assertTrue(summary["original_preserved"])
            self.assertEqual(summary["round_count"], 3)
            self.assertEqual(summary["plan"]["status"], "PENDING_CONFIRMATION")
            self.assertEqual(summary["plan"]["target"]["designator"], "R2")
            self.assertEqual(summary["plan"]["target"]["component_id"], "comp-r2-a")
            self.assertEqual(summary["plan"]["target"]["current_value"], "第二个电阻说明")
            self.assertEqual(summary["plan"]["target"]["new_value"], "第二个电阻说明 [B阶段计划测试]")

            # 严守边界：未生成确认、冻结契约或写入记录。
            self.assertTrue((task_dir / "03_plan.json").is_file())
            self.assertTrue((task_dir / "03_model_exchange.json").is_file())
            self.assertFalse((task_dir / "04_confirmation.json").exists())
            self.assertFalse((task_dir / "04_contract.json").exists())
            self.assertFalse((task_dir / "05_execution.json").exists())
            self.assertFalse((task_dir / "05_candidate_copy").exists())

            # 验证发给模型的消息中没有泄露本地工程路径，严格保持 3 次模型请求，且按序拼接 tool_call_id。
            self.assertEqual(len(fake.seen_requests), 3)
            all_sent_text = json.dumps(fake.seen_requests, ensure_ascii=False)
            self.assertNotIn(str(project), all_sent_text)
            self.assertEqual(fake.seen_requests[1]["messages"][-1]["role"], "tool")
            self.assertEqual(fake.seen_requests[1]["messages"][-1]["tool_call_id"], "call_find")
            self.assertEqual(fake.seen_requests[2]["messages"][-1]["role"], "tool")
            self.assertEqual(fake.seen_requests[2]["messages"][-1]["tool_call_id"], "call_attr")

            # 验证脱敏往返记录：前两轮有 result_sent_to_model 且与下一轮请求一致；第三轮只有 local_result 且无第四次请求。
            exchange = json.loads((task_dir / "03_model_exchange.json").read_text(encoding="utf-8"))
            self.assertEqual(len(exchange["rounds"]), 3)
            self.assertEqual([r["response_id"] for r in exchange["rounds"]], ["resp-1", "resp-2", "resp-3"])
            self.assertEqual(
                [r["executed_tool"]["name"] for r in exchange["rounds"]],
                ["find_component", "get_attribute", "propose_description"],
            )

            r1_exec = exchange["rounds"][0]["executed_tool"]
            r2_exec = exchange["rounds"][1]["executed_tool"]
            r3_exec = exchange["rounds"][2]["executed_tool"]

            self.assertIn("result_sent_to_model", r1_exec)
            self.assertNotIn("local_result", r1_exec)
            self.assertEqual(json.loads(fake.seen_requests[1]["messages"][-1]["content"]), r1_exec["result_sent_to_model"])

            self.assertIn("result_sent_to_model", r2_exec)
            self.assertNotIn("local_result", r2_exec)
            self.assertEqual(json.loads(fake.seen_requests[2]["messages"][-1]["content"]), r2_exec["result_sent_to_model"])

            self.assertIn("local_result", r3_exec)
            self.assertNotIn("result_sent_to_model", r3_exec)
            self.assertEqual(
                r3_exec["local_result"],
                {
                    "ok": True,
                    "status": "PENDING_CONFIRMATION",
                    "plan_sha256": summary["plan"]["plan_sha256"],
                    "designator": "R2",
                    "field": "Description",
                },
            )
            self.assertIn("awaiting_confirmation", [s for s, _ in stages])

    def test_fake_model_skips_first_step_rejected_without_plan_or_cli(self):
        with TemporaryDirectory(prefix="BoardGuard-B阶段跳过第一步-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            sentinel, flag = _make_verified_cli_sentinel(tmp_dir)
            task_dir = tmp_dir / "task"

            fake = FakeModelClient(
                [_tool_response("call_skip", "get_attribute", {"component_id": "comp-r2-a", "field": "Description"})]
            )
            with self.assertRaises(BoardGuardError) as ctx:
                run_desktop_planning(
                    project_input=project / "demo.eprj3",
                    user_task="改 R2 说明",
                    model_client=fake,
                    cli=str(sentinel),
                    task_dir=task_dir,
                    use_eda_probe=True,
                )
            self.assertEqual(ctx.exception.code, "MISSING_PREREQUISITE")
            self.assertFalse(flag.exists())
            self.assertFalse((task_dir / "03_plan.json").exists())
            summary = json.loads((task_dir / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["status"], "FAILED")
            self.assertIsNone(summary["plan"])

    def test_fake_model_swaps_component_id_in_second_step_rejected_without_plan_or_cli(self):
        with TemporaryDirectory(prefix="BoardGuard-B阶段换ID-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            sentinel, flag = _make_verified_cli_sentinel(tmp_dir)
            task_dir = tmp_dir / "task"

            fake = FakeModelClient(
                [
                    _tool_response("call_1", "find_component", {"designator": "R1"}),
                    _tool_response("call_2", "get_attribute", {"component_id": "comp-r2-a", "field": "Description"}),
                ]
            )
            with self.assertRaises(BoardGuardError) as ctx:
                run_desktop_planning(
                    project_input=project / "demo.eprj3",
                    user_task="改 R1 说明",
                    model_client=fake,
                    cli=str(sentinel),
                    task_dir=task_dir,
                    use_eda_probe=True,
                )
            self.assertEqual(ctx.exception.code, "QUERY_CHAIN_MISMATCH")
            self.assertFalse(flag.exists())
            self.assertFalse((task_dir / "03_plan.json").exists())

    def test_fake_model_wrong_field_multiple_calls_unknown_tool_and_clarification(self):
        with TemporaryDirectory(prefix="BoardGuard-B阶段协议校验-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            sentinel, flag = _make_verified_cli_sentinel(tmp_dir)

            # 1. 字段不符（请求 Value）。
            t1 = tmp_dir / "t_field"
            fake_field = FakeModelClient(
                [
                    _tool_response("c1", "find_component", {"designator": "R2"}),
                    _tool_response("c2", "get_attribute", {"component_id": "comp-r2-a", "field": "Value"}),
                ]
            )
            with self.assertRaises(BoardGuardError) as ctx1:
                run_desktop_planning(project, "改 R2 说明", model_client=fake_field, cli=str(sentinel), task_dir=t1, use_eda_probe=True)
            self.assertEqual(ctx1.exception.code, "UNSUPPORTED_QUERY_FIELD")
            self.assertFalse(flag.exists())
            self.assertFalse((t1 / "03_plan.json").exists())

            # 2. 单轮多发工具调用。
            t2 = tmp_dir / "t_multi"
            multi_resp = {
                "request_model": DEEPSEEK_MODEL,
                "response_model": "deepseek-flash",
                "response_id": "resp-multi",
                "finish_reason": "tool_calls",
                "usage": None,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "find_component", "arguments": '{"designator":"R1"}'}},
                        {"id": "c2", "type": "function", "function": {"name": "find_component", "arguments": '{"designator":"R2"}'}},
                    ],
                },
            }
            with self.assertRaises(BoardGuardError) as ctx2:
                run_desktop_planning(project, "改 R2 说明", model_client=FakeModelClient([multi_resp]), task_dir=t2, use_eda_probe=False)
            self.assertEqual(ctx2.exception.code, "MULTIPLE_TOOL_CALLS")
            self.assertFalse((t2 / "03_plan.json").exists())

            # 3. 擅自提交未开放工具名。
            t3 = tmp_dir / "t_unknown"
            fake_unknown = FakeModelClient([_tool_response("c1", "execute_shell", {"cmd": "rm -rf"})])
            with self.assertRaises(BoardGuardError) as ctx3:
                run_desktop_planning(project, "改 R2 说明", model_client=fake_unknown, task_dir=t3, use_eda_probe=False)
            self.assertEqual(ctx3.exception.code, "UNEXPECTED_TOOL_NAME")
            self.assertFalse((t3 / "03_plan.json").exists())

            # 4. 模型只回文字 -> 需要澄清，不生成计划。
            t4 = tmp_dir / "t_clarify"
            summary_clarify = run_desktop_planning(
                project,
                "让呼吸慢一点",
                model_client=FakeModelClient([_text_response("请明确指定要修改哪个器件的 Description 及具体说明文本。")]),
                task_dir=t4,
                use_eda_probe=False,
            )
            self.assertEqual(summary_clarify["status"], "NEEDS_CLARIFICATION")
            self.assertIsNone(summary_clarify["plan"])
            self.assertFalse((t4 / "03_plan.json").exists())

            # 5. 替换模式下跳过前两步直接提交 propose_description -> MISSING_PREREQUISITE，不生成计划。
            t5 = tmp_dir / "t_direct_propose"
            fake_direct = FakeModelClient([_tool_response("c1", "propose_description", {"new_value": "编造的值"})])
            with self.assertRaises(BoardGuardError) as ctx5:
                run_desktop_planning(
                    project,
                    "改 R2 说明",
                    edit_mode="replace",
                    model_client=fake_direct,
                    task_dir=t5,
                    use_eda_probe=False,
                )
            self.assertEqual(ctx5.exception.code, "MISSING_PREREQUISITE")
            self.assertFalse((t5 / "03_plan.json").exists())

            # 6. 超出最大请求轮次限制 -> MAX_ROUNDS_EXCEEDED，不生成计划。
            t6 = tmp_dir / "t_max_rounds"
            fake_rounds = FakeModelClient(
                [
                    _tool_response("c1", "find_component", {"designator": "R2"}),
                    _tool_response("c2", "get_attribute", {"component_id": "comp-r2-a", "field": "Description"}),
                ]
            )
            with self.assertRaises(BoardGuardError) as ctx6:
                run_desktop_planning(
                    project,
                    "改 R2 说明",
                    model_client=fake_rounds,
                    task_dir=t6,
                    use_eda_probe=False,
                    max_rounds=2,
                )
            self.assertEqual(ctx6.exception.code, "MAX_ROUNDS_EXCEEDED")
            self.assertFalse((t6 / "03_plan.json").exists())

            # 7. 选择非 .eprj3 文件 -> UNSUPPORTED_PROJECT。
            bad_file = tmp_dir / "notes.txt"
            bad_file.write_text("not a project", encoding="utf-8")
            with self.assertRaises(BoardGuardError) as ctx7:
                run_desktop_planning(bad_file, "改 R2 说明", model_client=FakeModelClient([]), task_dir=tmp_dir / "t_badfile")
            self.assertEqual(ctx7.exception.code, "UNSUPPORTED_PROJECT")

    def test_missing_api_key_and_request_failure_produce_no_plan(self):
        with TemporaryDirectory(prefix="BoardGuard-B阶段凭证与请求失败-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")

            # 缺少凭证。
            with self.assertRaises(BoardGuardError) as ctx_key:
                run_desktop_planning(project / "demo.eprj3", "改 R2 说明", api_key="", env={}, task_dir=tmp_dir / "t_nokey")
            self.assertEqual(ctx_key.exception.code, "MISSING_API_KEY")
            self.assertFalse((tmp_dir / "t_nokey" / "03_plan.json").exists())

            # 模型请求失败（超时）。
            t_fail = tmp_dir / "t_timeout"
            fake_fail = FakeModelClient([BoardGuardError("MODEL_TIMEOUT", "请求 DeepSeek 超时", exit_code=2)])
            with self.assertRaises(BoardGuardError) as ctx_to:
                run_desktop_planning(project / "demo.eprj3", "改 R2 说明", model_client=fake_fail, task_dir=t_fail, use_eda_probe=False)
            self.assertEqual(ctx_to.exception.code, "MODEL_TIMEOUT")
            self.assertFalse((t_fail / "03_plan.json").exists())
            summary = json.loads((t_fail / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["status"], "FAILED")
            self.assertEqual(summary["error"]["error_code"], "MODEL_TIMEOUT")

    def test_desktop_window_renders_plan_and_clears_on_new_failed_task(self):
        with TemporaryDirectory(prefix="BoardGuard-B阶段窗口状态-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            eprj = project / "demo.eprj3"

            call_count = {"n": 0}

            def _mock_planner(*, project_input, user_task, edit_mode="append", api_key, env, cli, on_progress):
                call_count["n"] += 1
                if call_count["n"] == 1:
                    on_progress("connecting_model", "连接模型...")
                    on_progress("finding_component", "查找器件 R2...")
                    on_progress("reading_attribute", "读取说明...")
                    third = (
                        _tool_response("c3", "propose_description_append", {"suffix": " [B阶段计划测试]"})
                        if edit_mode == "append"
                        else _tool_response("c3", "propose_description", {"new_value": "第二个电阻说明 [B阶段计划测试]"})
                    )
                    fake = FakeModelClient(
                        [
                            _tool_response("c1", "find_component", {"designator": "R2"}),
                            _tool_response("c2", "get_attribute", {"component_id": "comp-r2-a", "field": "Description"}),
                            third,
                        ]
                    )
                    return run_desktop_planning(
                        project_input=project_input,
                        user_task=user_task,
                        edit_mode=edit_mode,
                        model_client=fake,
                        task_dir=tmp_dir / "ui-task-1",
                        use_eda_probe=False,
                        on_progress=on_progress,
                    )
                raise BoardGuardError("MODEL_AUTH_FAILED", "DeepSeek 鉴权失败（HTTP 401）", exit_code=2)

            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(
                    root,
                    initial_project=str(eprj),
                    initial_task="只在原理图 R2 的现有说明末尾追加 [B阶段计划测试]，其余保持原样。",
                    planner_fn=_mock_planner,
                    env={},
                )
                self.assertTrue(app.start_planning())
                # 后台执行中，不能同时开启第二个任务。
                self.assertFalse(app.start_planning())

                deadline = time.time() + 5.0
                while app._running and time.time() < deadline:
                    root.update()
                    time.sleep(0.02)
                root.update()

                self.assertEqual(app.plan_status_var.get(), "等待确认")
                self.assertEqual(app.plan_ref_var.get(), "R2")
                self.assertEqual(app.plan_field_var.get(), "Description")
                self.assertIn("第二个电阻说明", app.old_value_text.get("1.0", tk.END))
                self.assertIn("第二个电阻说明 [B阶段计划测试]", app.new_value_text.get("1.0", tk.END))
                self.assertEqual(str(app.generate_btn.cget("state")), "normal")

                # 第二次任务失败：旧计划必须被清空，按钮恢复可用，错误可见。
                self.assertTrue(app.start_planning())
                deadline = time.time() + 5.0
                while app._running and time.time() < deadline:
                    root.update()
                    time.sleep(0.02)
                root.update()

                self.assertEqual(app.stage_badge_var.get(), "执行失败")
                self.assertIn("MODEL_AUTH_FAILED", app.progress_detail_var.get())
                self.assertEqual(app.plan_ref_var.get(), "-")
                self.assertEqual(app.old_value_text.get("1.0", tk.END).strip(), "")
                self.assertEqual(app.new_value_text.get("1.0", tk.END).strip(), "")
                self.assertEqual(str(app.generate_btn.cget("state")), "normal")
            finally:
                root.destroy()

    def test_small_window_920x668_scrollable_plan_and_reset_to_top(self):
        from tkinter import font as tkfont

        with TemporaryDirectory(prefix="BoardGuard-B阶段小窗口-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            eprj = project / "demo.eprj3"
            task_dir = tmp_dir / "ui-small-task"

            multiline_suffix = (
                "；第一行：功率62.5mW，精度±1%，温度系数±100ppm/℃。\n"
                "第二行：用于核对小窗口下的多行中文自动换行与完整阅读体验。\n"
                "第三行：超出三行高度的内容可以在文本框内部继续垂直滚动。\n"
                "第四行：末尾追加 [B阶段小窗口计划测试]。"
            )

            def _mock_planner(*, project_input, user_task, edit_mode="append", api_key, env, cli, on_progress):
                fake = FakeModelClient(
                    [
                        _tool_response("c1", "find_component", {"designator": "R2"}),
                        _tool_response("c2", "get_attribute", {"component_id": "comp-r2-a", "field": "Description"}),
                        _tool_response("c3", "propose_description_append", {"suffix": multiline_suffix}),
                    ]
                )
                return run_desktop_planning(
                    project_input=project_input,
                    user_task=user_task,
                    edit_mode=edit_mode,
                    model_client=fake,
                    task_dir=task_dir if not task_dir.exists() else tmp_dir / "ui-small-task-2",
                    use_eda_probe=False,
                    on_progress=on_progress,
                )

            root = tk.Tk()
            # 需真实映射窗口让 Windows 按 920x668 计算控件几何，透明显示避免干扰桌面。
            try:
                root.attributes("-alpha", 0.0)
            except tk.TclError:
                pass
            try:
                app = BoardGuardDesktopApp(
                    root,
                    initial_project=str(eprj),
                    initial_task=f"只在原理图 R2 说明末尾追加以下多行中文备注：\n\n{multiline_suffix}",
                    planner_fn=_mock_planner,
                    env={},
                )
                root.geometry("920x668")
                root.update_idletasks()
                root.update()
                self.assertEqual(root.winfo_width(), 920)
                self.assertEqual(root.winfo_height(), 668)

                self.assertTrue(app.start_planning())
                deadline = time.time() + 5.0
                while app._running and time.time() < deadline:
                    root.update()
                    time.sleep(0.02)
                root.update_idletasks()
                root.update()

                text_font = tkfont.Font(font=app.old_value_text.cget("font"))
                min_three_lines = text_font.metrics("linespace") * 3

                # 三个只读文字框各自保持至少三行显示高度，不被小窗口压扁。
                self.assertGreaterEqual(app.old_value_text.winfo_height(), min_three_lines)
                self.assertGreaterEqual(app.new_value_text.winfo_height(), min_three_lines)
                self.assertGreaterEqual(app.scope_text.winfo_height(), min_three_lines)

                # 顶部「等待确认」和底部「打开目录」均在 920x668 窗口可见范围内，且按钮可点击。
                win_y = root.winfo_rooty()
                win_h = root.winfo_height()
                badge_top = app.plan_status_badge.winfo_rooty() - win_y
                badge_bottom = badge_top + app.plan_status_badge.winfo_height()
                btn_bottom = (app.open_dir_btn.winfo_rooty() - win_y) + app.open_dir_btn.winfo_height()
                self.assertEqual(app.plan_status_var.get(), "等待确认")
                self.assertGreaterEqual(badge_top, 0)
                self.assertLessEqual(badge_bottom, win_h)
                self.assertLessEqual(btn_bottom, win_h)
                self.assertEqual(str(app.open_dir_btn.cget("state")), "normal")

                # 小窗口下正文区支持垂直滚动，且长内容文本框自身也可继续滚动。
                canvas_top, canvas_bottom = app.plan_body_canvas.yview()
                self.assertEqual(canvas_top, 0.0)
                self.assertLess(canvas_bottom, 1.0)
                app.plan_body_canvas.yview_moveto(1.0)
                root.update_idletasks()
                self.assertGreater(app.plan_body_canvas.yview()[0], 0.0)

                _, new_text_bottom = app.new_value_text.yview()
                self.assertLess(new_text_bottom, 1.0)
                app.new_value_text.yview_moveto(1.0)
                root.update_idletasks()
                self.assertGreater(app.new_value_text.yview()[0], 0.0)

                # 生成新计划时应自动滚回正文顶部。
                self.assertTrue(app.start_planning())
                deadline = time.time() + 5.0
                while app._running and time.time() < deadline:
                    root.update()
                    time.sleep(0.02)
                root.update_idletasks()
                root.update()
                self.assertEqual(app.plan_body_canvas.yview()[0], 0.0)
                self.assertEqual(app.new_value_text.yview()[0], 0.0)

                # 恢复默认窗口尺寸后，仍能完整显示三个文字框和底部目录按钮。
                app._fit_window_geometry()
                root.update_idletasks()
                root.update()
                win_y = root.winfo_rooty()
                win_h = root.winfo_height()
                btn_bottom_default = (app.open_dir_btn.winfo_rooty() - win_y) + app.open_dir_btn.winfo_height()
                self.assertLessEqual(btn_bottom_default, win_h)
                self.assertEqual(app.plan_body_canvas.yview(), (0.0, 1.0))
                self.assertGreaterEqual(app.old_value_text.winfo_height(), min_three_lines)
                self.assertGreaterEqual(app.new_value_text.winfo_height(), min_three_lines)
                self.assertGreaterEqual(app.scope_text.winfo_height(), min_three_lines)
                # 多行追加场景下，仅高亮新增后缀，原文不带高亮。
                tag_ranges = app.new_value_text.tag_ranges("appended_highlight")
                self.assertEqual(len(tag_ranges), 2)
                self.assertEqual(app.new_value_text.get(tag_ranges[0], tag_ranges[1]), multiline_suffix)
            finally:
                root.destroy()

    def test_fake_model_default_append_mode_chain_and_summary_fields(self):
        with TemporaryDirectory(prefix="BoardGuard-追加模式正例-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            eprj_file = project / "demo.eprj3"
            task_dir = tmp_dir / "task"
            suffix = " \n[追加保留空白与换行] "

            fake = FakeModelClient(
                [
                    _tool_response("call_find", "find_component", {"designator": "R2"}, response_id="resp-a1"),
                    _tool_response(
                        "call_attr",
                        "get_attribute",
                        {"component_id": "comp-r2-a", "field": "Description"},
                        response_id="resp-a2",
                    ),
                    _tool_response(
                        "call_append",
                        "propose_description_append",
                        {"suffix": suffix},
                        response_id="resp-a3",
                    ),
                ]
            )

            # 不传 edit_mode，验证默认即为追加模式（通过代码块提供明确含首尾空格与换行的目标后缀）。
            summary = run_desktop_planning(
                project_input=eprj_file,
                user_task=f"只在 R2 原说明末尾追加以下内容（逐字保留首尾空格与换行）：\n```\n{suffix}\n```",
                model_client=fake,
                task_dir=task_dir,
                use_eda_probe=False,
            )

            self.assertEqual(summary["status"], "AWAITING_CONFIRMATION")
            self.assertEqual(summary["edit_mode"], "append")
            self.assertEqual(summary["append_text"], suffix)
            self.assertTrue(summary["original_preserved"])
            self.assertEqual(summary["round_count"], 3)
            self.assertEqual(len(fake.seen_requests), 3)

            # 每一轮只开放两步只读查询和 propose_description_append，不暴露旧整段替换工具。
            for req in fake.seen_requests:
                self.assertEqual(
                    [t["function"]["name"] for t in req["tools"]],
                    ["find_component", "get_attribute", "propose_description_append"],
                )

            plan = summary["plan"]
            self.assertEqual(plan["target"]["edit_mode"], "append")
            self.assertEqual(plan["target"]["append_text"], suffix)
            self.assertEqual(plan["target"]["current_value"], "第二个电阻说明")
            self.assertEqual(plan["target"]["new_value"], "第二个电阻说明" + suffix)

            exchange = json.loads((task_dir / "03_model_exchange.json").read_text(encoding="utf-8"))
            self.assertEqual(exchange["edit_mode"], "append")
            self.assertEqual(
                [r["executed_tool"]["name"] for r in exchange["rounds"]],
                ["find_component", "get_attribute", "propose_description_append"],
            )
            r3_exec = exchange["rounds"][2]["executed_tool"]
            self.assertIn("local_result", r3_exec)
            self.assertNotIn("result_sent_to_model", r3_exec)
            self.assertEqual(r3_exec["local_result"]["edit_mode"], "append")
            self.assertEqual(r3_exec["local_result"]["append_text"], suffix)

            disk_summary = json.loads((task_dir / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(disk_summary["edit_mode"], "append")
            self.assertEqual(disk_summary["append_text"], suffix)
            self.assertEqual(disk_summary["plan"]["target"]["current_value"], "第二个电阻说明")
            self.assertEqual(disk_summary["plan"]["target"]["new_value"], "第二个电阻说明" + suffix)

    def test_fake_model_append_mode_rejects_replace_tool_mixed_new_value_blank_and_skip(self):
        with TemporaryDirectory(prefix="BoardGuard-追加模式负例-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            eprj = project / "demo.eprj3"

            def _after_two_queries(third_resp):
                return FakeModelClient(
                    [
                        _tool_response("c1", "find_component", {"designator": "R2"}, response_id="r1"),
                        _tool_response(
                            "c2",
                            "get_attribute",
                            {"component_id": "comp-r2-a", "field": "Description"},
                            response_id="r2",
                        ),
                        third_resp,
                    ]
                )

            cases = [
                (
                    "调用旧整段替换工具试图删掉原文",
                    "append",
                    _after_two_queries(_tool_response("c3", "propose_description", {"new_value": "只剩新文字"})),
                    "UNEXPECTED_TOOL_NAME",
                ),
                (
                    "追加工具夹带new_value",
                    "append",
                    _after_two_queries(
                        _tool_response(
                            "c3",
                            "propose_description_append",
                            {"suffix": " [新增]", "new_value": "删掉旧文字"},
                        )
                    ),
                    "INVALID_TOOL_ARGUMENTS",
                ),
                (
                    "追加工具仅传new_value",
                    "append",
                    _after_two_queries(_tool_response("c3", "propose_description_append", {"new_value": "删掉旧文字"})),
                    "INVALID_TOOL_ARGUMENTS",
                ),
                (
                    "追加空字符串",
                    "append",
                    _after_two_queries(_tool_response("c3", "propose_description_append", {"suffix": ""})),
                    "INVALID_TOOL_ARGUMENTS",
                ),
                (
                    "追加纯空白与换行",
                    "append",
                    _after_two_queries(_tool_response("c3", "propose_description_append", {"suffix": "  \n\t  "})),
                    "INVALID_TOOL_ARGUMENTS",
                ),
                (
                    "追加模式跳过查询直接提议",
                    "append",
                    FakeModelClient([_tool_response("c1", "propose_description_append", {"suffix": " [跳步]"})]),
                    "MISSING_PREREQUISITE",
                ),
                (
                    "替换模式误用追加工具",
                    "replace",
                    _after_two_queries(_tool_response("c3", "propose_description_append", {"suffix": " [误用]"})),
                    "UNEXPECTED_TOOL_NAME",
                ),
            ]

            for idx, (label, mode, fake_client, expected_code) in enumerate(cases, start=1):
                with self.subTest(case=label):
                    tdir = tmp_dir / f"neg-{idx}"
                    with self.assertRaises(BoardGuardError) as ctx:
                        run_desktop_planning(
                            project_input=eprj,
                            user_task="给 R2 说明追加后缀",
                            edit_mode=mode,
                            model_client=fake_client,
                            task_dir=tdir,
                            use_eda_probe=False,
                        )
                    self.assertEqual(ctx.exception.code, expected_code)
                    self.assertFalse((tdir / "03_plan.json").exists())
                    self.assertFalse((tdir / "04_confirmation.json").exists())
                    self.assertFalse((tdir / "05_execution.json").exists())
                    summary = json.loads((tdir / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
                    self.assertEqual(summary["status"], "FAILED")
                    self.assertIsNone(summary["plan"])
                    self.assertTrue(summary["original_preserved"])


if __name__ == "__main__":
    unittest.main()
