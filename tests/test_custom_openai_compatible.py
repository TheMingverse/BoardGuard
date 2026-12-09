"""BoardGuard 自定义 OpenAI 兼容模型离线测试（基于 Python 标准库本地模拟 HTTP 服务）。"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
import tkinter as tk
from tkinter import font as tkfont
import unittest
from uuid import uuid4

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from boardguard.adapters.deepseek import DEEPSEEK_MODEL
from boardguard.adapters.model_settings import (
    DEEPSEEK_CREDENTIAL_TARGET,
    InMemoryCredentialStore,
    ModelSettingsStore,
    custom_endpoint_credential_target,
)
from boardguard.adapters.openai_compatible import (
    MODEL_PROVIDER_CUSTOM,
    MODEL_PROVIDER_DEEPSEEK,
    OpenAICompatibleClient,
    normalize_openai_endpoint,
)
from boardguard.adapters.windows_credentials import WindowsCredentialStore
from boardguard.core.errors import BoardGuardError
from boardguard.core.project import compute_manifest
from boardguard.desktop.app import BoardGuardDesktopApp
from boardguard.workflow.planner import run_desktop_planning
from tests.test_phase_a_unit import _create_synthetic_project


class LocalMockOpenAIServer:
    """用 Python 标准库搭建的本地 OpenAI Chat Completions 模拟 HTTP 服务。"""

    def __init__(
        self,
        *,
        expected_api_key="sk-local-test",
        expected_model="mock-gpt-4o-mini",
        mode="append_tools",
        designator="R2",
        suffix=" [通用HTTP追加]",
        redirect_location=None,
        redirect_status=302,
    ):
        self.expected_api_key = expected_api_key
        self.expected_model = expected_model
        self.mode = mode
        self.designator = designator
        self.suffix = suffix
        self.redirect_location = redirect_location
        self.redirect_status = redirect_status
        self.requests = []
        self._lock = threading.Lock()
        self._tool_round = 0

        outer = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002
                return

            def _write_json(self, status_code, payload, extra_headers=None):
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _write_raw(self, status_code, raw_bytes, content_type="text/plain; charset=utf-8", extra_headers=None):
                self.send_response(status_code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw_bytes)))
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw_bytes)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw_body = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
                try:
                    parsed_body = json.loads(raw_body) if raw_body else {}
                except json.JSONDecodeError:
                    parsed_body = None

                auth_header = self.headers.get("Authorization", "")
                with outer._lock:
                    outer.requests.append(
                        {
                            "path": self.path,
                            "authorization": auth_header,
                            "body": parsed_body,
                        }
                    )

                if outer.mode == "redirect":
                    loc = outer.redirect_location or "http://127.0.0.1:1/redirected"
                    self._write_raw(
                        outer.redirect_status,
                        b"Redirecting",
                        extra_headers={"Location": loc},
                    )
                    return

                if outer.expected_api_key and auth_header != f"Bearer {outer.expected_api_key}":
                    # 故意把收到的错误凭证片段放入上游错误消息，验证客户端不会把密钥原样泄露到 UI。
                    bad_token = auth_header.replace("Bearer ", "")
                    self._write_json(
                        401,
                        {"error": {"message": f"Invalid API key provided: {bad_token}"}},
                    )
                    return

                if outer.mode == "malformed_json":
                    self._write_raw(200, b"<html>not-json</html>", content_type="text/html")
                    return

                if outer.mode == "missing_choices":
                    self._write_json(200, {"id": "chatcmpl-bad", "model": outer.expected_model})
                    return

                if not isinstance(parsed_body, dict):
                    self._write_json(400, {"error": {"message": "Request body must be JSON object"}})
                    return

                has_tools = "tools" in parsed_body and parsed_body["tools"] is not None
                req_model = parsed_body.get("model") or outer.expected_model

                # 无 tools 的短消息连接测试
                if not has_tools:
                    self._write_json(
                        200,
                        {
                            "id": "chatcmpl-probe-ok",
                            "model": req_model,
                            "choices": [
                                {
                                    "index": 0,
                                    "finish_reason": "stop",
                                    "message": {"role": "assistant", "content": "OK"},
                                }
                            ],
                            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                        },
                    )
                    return

                if outer.mode == "chat_only_reject_tools":
                    self._write_json(
                        400,
                        {"error": {"message": "This model does not support tools / function calling"}},
                    )
                    return

                if outer.mode == "chat_only_ignore_tools":
                    self._write_json(
                        200,
                        {
                            "id": "chatcmpl-chat-only",
                            "model": req_model,
                            "choices": [
                                {
                                    "index": 0,
                                    "finish_reason": "stop",
                                    "message": {
                                        "role": "assistant",
                                        "content": "我只能进行纯文本聊天，无法直接调用外部工具。",
                                    },
                                }
                            ],
                        },
                    )
                    return

                if outer.mode == "empty_tool_calls_finish":
                    self._write_json(
                        200,
                        {
                            "id": "chatcmpl-empty-tc",
                            "model": req_model,
                            "choices": [
                                {
                                    "index": 0,
                                    "finish_reason": "tool_calls",
                                    "message": {"role": "assistant", "content": None, "tool_calls": []},
                                }
                            ],
                        },
                    )
                    return

                if outer.mode == "legacy_function_call":
                    self._write_json(
                        200,
                        {
                            "id": "chatcmpl-legacy-fc",
                            "model": req_model,
                            "choices": [
                                {
                                    "index": 0,
                                    "finish_reason": "function_call",
                                    "message": {
                                        "role": "assistant",
                                        "content": None,
                                        "function_call": {
                                            "name": "find_component",
                                            "arguments": json.dumps({"designator": outer.designator}),
                                        },
                                    },
                                }
                            ],
                        },
                    )
                    return

                # 默认 append_tools：严格驱动三轮工具调用
                messages = parsed_body.get("messages") or []
                with outer._lock:
                    outer._tool_round += 1
                    round_no = outer._tool_round

                if round_no == 1:
                    self._write_json(
                        200,
                        {
                            "id": "chatcmpl-tool-1",
                            "model": req_model,
                            "choices": [
                                {
                                    "index": 0,
                                    "finish_reason": "tool_calls",
                                    "message": {
                                        "role": "assistant",
                                        "content": None,
                                        "tool_calls": [
                                            {
                                                "id": "call_http_find_1",
                                                "type": "function",
                                                "function": {
                                                    "name": "find_component",
                                                    "arguments": json.dumps(
                                                        {"designator": outer.designator}, ensure_ascii=False
                                                    ),
                                                },
                                            }
                                        ],
                                    },
                                }
                            ],
                            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                        },
                    )
                    return

                if round_no == 2:
                    last_msg = messages[-1]
                    if last_msg.get("role") != "tool" or last_msg.get("tool_call_id") != "call_http_find_1":
                        self._write_json(400, {"error": {"message": "Missing tool result for call_http_find_1"}})
                        return
                    find_payload = json.loads(last_msg["content"])
                    component_id = find_payload["component_id"]
                    self._write_json(
                        200,
                        {
                            "id": "chatcmpl-tool-2",
                            "model": req_model,
                            "choices": [
                                {
                                    "index": 0,
                                    "finish_reason": "tool_calls",
                                    "message": {
                                        "role": "assistant",
                                        "content": None,
                                        "tool_calls": [
                                            {
                                                "id": "call_http_attr_2",
                                                "type": "function",
                                                "function": {
                                                    "name": "get_attribute",
                                                    "arguments": json.dumps(
                                                        {"component_id": component_id, "field": "Description"},
                                                        ensure_ascii=False,
                                                    ),
                                                },
                                            }
                                        ],
                                    },
                                }
                            ],
                            "usage": {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42},
                        },
                    )
                    return

                if round_no == 3:
                    last_msg = messages[-1]
                    if last_msg.get("role") != "tool" or last_msg.get("tool_call_id") != "call_http_attr_2":
                        self._write_json(400, {"error": {"message": "Missing tool result for call_http_attr_2"}})
                        return
                    offered = [t["function"]["name"] for t in (parsed_body.get("tools") or [])]
                    if "propose_description_append" in offered:
                        tc_name = "propose_description_append"
                        tc_args = {"suffix": outer.suffix}
                    else:
                        attr_payload = json.loads(last_msg["content"])
                        tc_name = "propose_description"
                        tc_args = {"new_value": attr_payload["current_value"] + outer.suffix}
                    self._write_json(
                        200,
                        {
                            "id": "chatcmpl-tool-3",
                            "model": req_model,
                            "choices": [
                                {
                                    "index": 0,
                                    "finish_reason": "tool_calls",
                                    "message": {
                                        "role": "assistant",
                                        "content": None,
                                        "tool_calls": [
                                            {
                                                "id": "call_http_prop_3",
                                                "type": "function",
                                                "function": {
                                                    "name": tc_name,
                                                    "arguments": json.dumps(tc_args, ensure_ascii=False),
                                                },
                                            }
                                        ],
                                    },
                                }
                            ],
                            "usage": {"prompt_tokens": 40, "completion_tokens": 14, "total_tokens": 54},
                        },
                    )
                    return

                self._write_json(400, {"error": {"message": f"Unexpected round {round_no}"}})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}/v1"

    @property
    def full_url(self):
        return f"http://127.0.0.1:{self.port}/v1/chat/completions"

    def reset_rounds(self):
        with self._lock:
            self._tool_round = 0

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *args):
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=3.0)


def _wait_idle(root, predicate, timeout=8.0):
    deadline = time.monotonic() + timeout
    while predicate() and time.monotonic() < deadline:
        root.update()
        time.sleep(0.02)
    root.update_idletasks()
    root.update()
    if predicate():
        raise AssertionError("桌面后台任务超时未完成")


class CustomOpenAICompatibleTests(unittest.TestCase):
    def test_endpoint_normalization_https_local_http_and_credential_target_binding(self):
        self.assertEqual(
            normalize_openai_endpoint("https://example.com/v1"),
            "https://example.com/v1/chat/completions",
        )
        self.assertEqual(
            normalize_openai_endpoint("https://EXAMPLE.COM/v1/"),
            "https://example.com/v1/chat/completions",
        )
        self.assertEqual(
            normalize_openai_endpoint("https://example.com/v1/chat/completions"),
            "https://example.com/v1/chat/completions",
        )
        self.assertEqual(
            normalize_openai_endpoint("http://localhost:8080/v1"),
            "http://localhost:8080/v1/chat/completions",
        )
        self.assertEqual(
            normalize_openai_endpoint("http://127.0.0.1:9001/v1/chat/completions"),
            "http://127.0.0.1:9001/v1/chat/completions",
        )

        # 基础地址和完整地址规范化后绑定到同一个凭据目标；不同服务地址绑定不同凭据目标。
        self.assertEqual(
            custom_endpoint_credential_target(normalize_openai_endpoint("https://example.com/v1")),
            custom_endpoint_credential_target(normalize_openai_endpoint("https://example.com/v1/chat/completions")),
        )
        self.assertNotEqual(
            custom_endpoint_credential_target(normalize_openai_endpoint("https://api-a.example.com/v1")),
            custom_endpoint_credential_target(normalize_openai_endpoint("https://api-b.example.com/v1")),
        )

        invalid_urls = [
            "",
            "   ",
            "http://example.com/v1",
            "http://127.0.0.1.evil.com/v1",
            "ftp://example.com/v1",
            "https://user:pass@example.com/v1",
            "https://example.com/v1#frag",
            "https://example.com:abc/v1",
            "not-a-url",
        ]
        for bad in invalid_urls:
            with self.subTest(url=bad):
                with self.assertRaises(BoardGuardError) as ctx:
                    normalize_openai_endpoint(bad)
                self.assertEqual(ctx.exception.code, "INVALID_ENDPOINT_URL")

    @unittest.skipUnless(sys.platform == "win32", "需要 Windows 凭据管理器")
    def test_custom_settings_persist_reopen_windows_credentials_and_isolate_keys_by_endpoint(self):
        with TemporaryDirectory(prefix="BoardGuard-自定义设置恢复-") as tmp:
            tmp_dir = Path(tmp)
            settings_path = tmp_dir / "model_settings.json"
            settings_store = ModelSettingsStore(settings_path)
            test_prefix = f"BoardGuard/Tests/{uuid4()}"
            created_targets = set()

            def _cred_factory(target):
                full_target = f"{test_prefix}/{target}"
                created_targets.add(full_target)
                return WindowsCredentialStore(full_target)

            # 预先为默认 DeepSeek 写入独立测试密钥，验证与自定义服务地址互不串用。
            _cred_factory(DEEPSEEK_CREDENTIAL_TARGET).save("ds-isolated-test-key")

            try:
                with (
                    LocalMockOpenAIServer(expected_api_key="key-server-a", expected_model="model-a") as server_a,
                    LocalMockOpenAIServer(expected_api_key="key-server-b", expected_model="model-b") as server_b,
                ):
                    # 窗口 1：切换自定义配置 -> 输入基础地址、模型与密钥 -> 测试连接 -> 保存设置。
                    root1 = tk.Tk()
                    root1.withdraw()
                    try:
                        app1 = BoardGuardDesktopApp(
                            root1,
                            env={"DEEPSEEK_API_KEY": "env-deepseek-must-not-leak"},
                            settings_store=settings_store,
                            credential_store_factory=_cred_factory,
                        )
                        self.assertEqual(app1.model_provider_var.get(), MODEL_PROVIDER_DEEPSEEK)
                        app1.model_provider_var.set(MODEL_PROVIDER_CUSTOM)
                        app1.custom_endpoint_var.set(server_a.base_url)
                        app1.custom_model_var.set("model-a")
                        app1.api_key_var.set("key-server-a")
                        root1.update()

                        self.assertTrue(app1.start_connection_test())
                        _wait_idle(root1, lambda: app1._connection_testing)
                        self.assertIn("连接成功", app1.model_status_var.get())
                        self.assertIn("model-a", app1.model_status_var.get())

                        self.assertTrue(app1.save_model_settings())
                        self.assertEqual(app1.api_key_var.get(), "")
                        self.assertIn("当前地址已保存密钥", app1.model_status_var.get())
                    finally:
                        root1.destroy()

                    # 核对本地设置文件只含非密钥字段，绝不写入 API 密钥。
                    raw_settings_text = settings_path.read_text(encoding="utf-8")
                    self.assertNotIn("key-server-a", raw_settings_text)
                    saved_json = json.loads(raw_settings_text)
                    self.assertEqual(saved_json["provider"], MODEL_PROVIDER_CUSTOM)
                    self.assertEqual(saved_json["custom_endpoint"], server_a.base_url)
                    self.assertEqual(saved_json["custom_model"], "model-a")

                    # 窗口 2：重开应用，验证选项、地址、模型和 Windows 凭据管理器密钥全部自动恢复。
                    root2 = tk.Tk()
                    root2.withdraw()
                    try:
                        app2 = BoardGuardDesktopApp(
                            root2,
                            env={"DEEPSEEK_API_KEY": "env-deepseek-must-not-leak"},
                            settings_store=ModelSettingsStore(settings_path),
                            credential_store_factory=_cred_factory,
                        )
                        self.assertEqual(app2.model_provider_var.get(), MODEL_PROVIDER_CUSTOM)
                        self.assertEqual(app2.custom_endpoint_var.get(), server_a.base_url)
                        self.assertEqual(app2.custom_model_var.get(), "model-a")
                        self.assertEqual(app2.api_key_var.get(), "")
                        self.assertIn("当前地址已保存密钥", app2.model_status_var.get())

                        # 直接测试连接：不重填密钥即可复用凭据管理器中对应服务地址的密钥。
                        before_count = len(server_a.requests)
                        self.assertTrue(app2.start_connection_test())
                        _wait_idle(root2, lambda: app2._connection_testing)
                        self.assertIn("连接成功", app2.model_status_var.get())
                        self.assertEqual(len(server_a.requests), before_count + 1)
                        last_req = server_a.requests[-1]
                        self.assertEqual(last_req["path"], "/v1/chat/completions")
                        self.assertEqual(last_req["authorization"], "Bearer key-server-a")
                        self.assertEqual(last_req["body"]["model"], "model-a")
                        self.assertNotIn("thinking", last_req["body"])

                        # 粘贴完整 /chat/completions 地址同样命中同一份已保存密钥。
                        app2.custom_endpoint_var.set(server_a.full_url)
                        root2.update()
                        self.assertIn("当前地址已保存密钥", app2.model_status_var.get())

                        # 更改服务地址为 server_b：旧地址密钥绝不跟随，测试连接被拦且 server_b 收到 0 次请求。
                        app2.custom_endpoint_var.set(server_b.base_url)
                        app2.custom_model_var.set("model-b")
                        root2.update()
                        self.assertNotIn("已保存密钥", app2.model_status_var.get())
                        self.assertEqual(str(app2.clear_saved_key_btn.cget("state")), "disabled")
                        self.assertFalse(app2.start_connection_test())
                        self.assertIn("填入密钥", app2.model_status_var.get())
                        self.assertEqual(len(server_b.requests), 0)

                        # 切回 server_a 再移除已存密钥，仅移除 server_a 的密钥，不影响默认 DeepSeek 密钥。
                        app2.custom_endpoint_var.set(server_a.base_url)
                        root2.update()
                        self.assertIn("当前地址已保存密钥", app2.model_status_var.get())
                        self.assertTrue(app2.clear_saved_model_key())
                        self.assertFalse(app2.start_connection_test())

                        app2.model_provider_var.set(MODEL_PROVIDER_DEEPSEEK)
                        root2.update()
                        self.assertIn("已保存密钥", app2.model_status_var.get())
                        self.assertEqual(app2._saved_api_key, "ds-isolated-test-key")
                    finally:
                        root2.destroy()
            finally:
                for target in created_targets:
                    try:
                        WindowsCredentialStore(target).clear()
                    except OSError:
                        pass

    def test_desktop_local_http_server_drives_three_round_tool_chain_and_append_plan(self):
        with TemporaryDirectory(prefix="BoardGuard-通用HTTP工具链-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            eprj = project / "demo.eprj3"
            original_hashes = compute_manifest(project)
            settings_store = ModelSettingsStore(tmp_dir / "model_settings.json")
            cred_backing = {}
            secret = "sk-local-http-secret-do-not-leak"

            for url_kind in ("base_url", "full_url"):
                with self.subTest(url_kind=url_kind):
                    task_dir = tmp_dir / f"task-{url_kind}"
                    with LocalMockOpenAIServer(
                        expected_api_key=secret,
                        expected_model="custom-tool-model",
                        mode="append_tools",
                        designator="R2",
                        suffix=" [通用HTTP追加]",
                    ) as server:
                        chosen_url = server.base_url if url_kind == "base_url" else server.full_url

                        def _local_planner(**kwargs):
                            return run_desktop_planning(task_dir=task_dir, use_eda_probe=False, **kwargs)

                        root = tk.Tk()
                        root.withdraw()
                        try:
                            app = BoardGuardDesktopApp(
                                root,
                                initial_project=str(eprj),
                                initial_task="只在原理图 R2 的现有说明末尾追加 [通用HTTP追加]，其余保持原样。",
                                planner_fn=_local_planner,
                                env={},
                                settings_store=settings_store,
                                credential_store_factory=lambda target: InMemoryCredentialStore(target, cred_backing),
                            )
                            app.model_provider_var.set(MODEL_PROVIDER_CUSTOM)
                            app.custom_endpoint_var.set(chosen_url)
                            app.custom_model_var.set("custom-tool-model")
                            app.api_key_var.set(secret)
                            root.update()
                            self.assertTrue(app.save_model_settings())

                            self.assertTrue(app.start_planning())
                            _wait_idle(root, lambda: app._running)

                            # 1. 核对桌面窗口计划与高亮
                            self.assertEqual(app.plan_status_var.get(), "等待确认")
                            self.assertEqual(app.plan_ref_var.get(), "R2")
                            self.assertEqual(app.plan_field_var.get(), "Description")
                            self.assertEqual(app.plan_mode_var.get(), "追加说明")
                            self.assertEqual(str(app.confirm_btn.cget("state")), "normal")
                            self.assertEqual(app.old_value_text.get("1.0", "end-1c"), "第二个电阻说明")
                            self.assertEqual(app.new_value_text.get("1.0", "end-1c"), "第二个电阻说明 [通用HTTP追加]")
                            ranges = app.new_value_text.tag_ranges("appended_highlight")
                            self.assertEqual(len(ranges), 2)
                            self.assertEqual(app.new_value_text.get(ranges[0], ranges[1]), " [通用HTTP追加]")

                            # 2. 核对本地 HTTP 服务收到的 3 轮真实请求、地址、模型名、标准参数和对应 tool_call_id
                            self.assertEqual(len(server.requests), 3)
                            for req in server.requests:
                                self.assertEqual(req["path"], "/v1/chat/completions")
                                self.assertEqual(req["authorization"], f"Bearer {secret}")
                                self.assertEqual(req["body"]["model"], "custom-tool-model")
                                self.assertFalse(req["body"]["stream"])
                                self.assertEqual(req["body"]["tool_choice"], "auto")
                                self.assertNotIn("thinking", req["body"])
                                self.assertEqual(
                                    [t["function"]["name"] for t in req["body"]["tools"]],
                                    ["find_component", "get_attribute", "propose_description_append"],
                                )
                            self.assertEqual(server.requests[1]["body"]["messages"][-1]["role"], "tool")
                            self.assertEqual(server.requests[1]["body"]["messages"][-1]["tool_call_id"], "call_http_find_1")
                            self.assertEqual(server.requests[2]["body"]["messages"][-1]["role"], "tool")
                            self.assertEqual(server.requests[2]["body"]["messages"][-1]["tool_call_id"], "call_http_attr_2")

                            # 3. 核对任务证据与脱敏（密钥绝不出现在任何归档文件）
                            exchange = json.loads((task_dir / "03_model_exchange.json").read_text(encoding="utf-8"))
                            self.assertEqual(exchange["provider"], MODEL_PROVIDER_CUSTOM)
                            self.assertEqual(exchange["endpoint"], server.full_url)
                            self.assertEqual(exchange["request_model"], "custom-tool-model")
                            self.assertEqual(exchange["response_models"], ["custom-tool-model"])
                            self.assertEqual(exchange["credential_source"], "windows_credential_manager")
                            self.assertEqual(
                                [r["executed_tool"]["name"] for r in exchange["rounds"]],
                                ["find_component", "get_attribute", "propose_description_append"],
                            )
                            for artifact in task_dir.rglob("*.json"):
                                self.assertNotIn(secret, artifact.read_text(encoding="utf-8"))
                            self.assertEqual(compute_manifest(project), original_hashes)
                        finally:
                            root.destroy()

    def test_desktop_local_http_server_failure_modes_and_redirect_blocking_preserve_project(self):
        with TemporaryDirectory(prefix="BoardGuard-通用HTTP失败场景-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            eprj = project / "demo.eprj3"
            original_hashes = compute_manifest(project)
            cred_backing = {}

            # 重定向目标哨兵服务：任何重定向都必须立即停止，哨兵服务收到请求数必须为 0。
            with LocalMockOpenAIServer(expected_api_key="any") as redirect_target:
                scenarios = [
                    ("密钥无效", "append_tools", "wrong-secret-token", False, "MODEL_AUTH_FAILED", "密钥验证失败"),
                    ("返回非JSON格式", "malformed_json", "sk-ok", False, "MODEL_RESPONSE_INVALID", "格式异常"),
                    ("缺少choices字段", "missing_choices", "sk-ok", False, "MODEL_RESPONSE_INVALID", "格式异常"),
                    ("能聊天但服务端拒绝tools", "chat_only_reject_tools", "sk-ok", True, "MODEL_TOOLS_UNSUPPORTED", "连接成功"),
                    ("能聊天但忽略tools只回文字", "chat_only_ignore_tools", "sk-ok", True, "NEEDS_CLARIFICATION", "连接成功"),
                    ("声明tool_calls但列表为空", "empty_tool_calls_finish", "sk-ok", True, "MODEL_RESPONSE_INVALID", "连接成功"),
                    ("返回旧版function_call", "legacy_function_call", "sk-ok", True, "MODEL_TOOLS_UNSUPPORTED", "连接成功"),
                    ("服务端返回302重定向", "redirect", "sk-ok", False, "MODEL_REDIRECT_BLOCKED", "重定向"),
                ]

                for idx, (label, srv_mode, input_key, expect_conn_ok, expect_plan_code, expect_conn_hint) in enumerate(
                    scenarios, start=1
                ):
                    with self.subTest(case=label):
                        task_dir = tmp_dir / f"fail-task-{idx}"
                        with LocalMockOpenAIServer(
                            expected_api_key="sk-ok",
                            expected_model="mock-fail-model",
                            mode=srv_mode,
                            redirect_location=redirect_target.full_url,
                            redirect_status=302,
                        ) as server:
                            def _local_planner(**kwargs):
                                return run_desktop_planning(task_dir=task_dir, use_eda_probe=False, **kwargs)

                            root = tk.Tk()
                            root.withdraw()
                            try:
                                app = BoardGuardDesktopApp(
                                    root,
                                    initial_project=str(eprj),
                                    initial_task="只在 R2 说明末尾追加 [测试]",
                                    planner_fn=_local_planner,
                                    env={},
                                    settings_store=ModelSettingsStore(tmp_dir / f"settings-{idx}.json"),
                                    credential_store_factory=lambda target: InMemoryCredentialStore(target, cred_backing),
                                )
                                app.model_provider_var.set(MODEL_PROVIDER_CUSTOM)
                                app.custom_endpoint_var.set(server.base_url)
                                app.custom_model_var.set("mock-fail-model")
                                app.api_key_var.set(input_key)
                                root.update()

                                # 1. 测试连接
                                self.assertTrue(app.start_connection_test())
                                _wait_idle(root, lambda: app._connection_testing)
                                self.assertIn(expect_conn_hint, app.model_status_var.get())
                                self.assertNotIn(input_key, app.model_status_var.get())
                                if expect_conn_ok:
                                    self.assertIn("连接成功", app.model_status_var.get())
                                else:
                                    self.assertNotIn("连接成功", app.model_status_var.get())

                                # 2. 生成计划
                                self.assertTrue(app.start_planning())
                                _wait_idle(root, lambda: app._running)
                                self.assertEqual(str(app.confirm_btn.cget("state")), "disabled")
                                self.assertFalse((task_dir / "03_plan.json").exists())
                                self.assertFalse((task_dir / "05_execution.json").exists())
                                self.assertEqual(compute_manifest(project), original_hashes)

                                if expect_plan_code == "NEEDS_CLARIFICATION":
                                    self.assertEqual(app.stage_badge_var.get(), "需要澄清")
                                    self.assertIn("工具调用", app.result_text.get("1.0", tk.END))
                                else:
                                    self.assertEqual(app.stage_badge_var.get(), "执行失败")
                                    self.assertIn(expect_plan_code, app.progress_detail_var.get())
                                    self.assertNotIn(input_key, app.progress_detail_var.get())
                            finally:
                                root.destroy()

                # 额外验证 HTTP 307 重定向同样被拦截，且目标哨兵服务从未收到任何请求。
                with LocalMockOpenAIServer(
                    expected_api_key="sk-ok",
                    mode="redirect",
                    redirect_location=redirect_target.full_url,
                    redirect_status=307,
                ) as server_307:
                    client_307 = OpenAICompatibleClient("sk-ok", model="mock-307", endpoint=server_307.base_url)
                    with self.assertRaises(BoardGuardError) as ctx_307:
                        client_307.test_connection()
                    self.assertEqual(ctx_307.exception.code, "MODEL_REDIRECT_BLOCKED")
                self.assertEqual(len(redirect_target.requests), 0)

    def test_small_window_920x668_custom_provider_controls_and_plan_usable(self):
        with TemporaryDirectory(prefix="BoardGuard-自定义小窗口-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            eprj = project / "demo.eprj3"
            cred_backing = {}

            with LocalMockOpenAIServer(
                expected_api_key="sk-small-ok",
                expected_model="custom-small-model",
                mode="append_tools",
                designator="R2",
                suffix=" [小窗口验证]",
            ) as server:
                def _local_planner(**kwargs):
                    return run_desktop_planning(task_dir=tmp_dir / "task", use_eda_probe=False, **kwargs)

                root = tk.Tk()
                try:
                    root.attributes("-alpha", 0.0)
                except tk.TclError:
                    pass
                try:
                    app = BoardGuardDesktopApp(
                        root,
                        initial_project=str(eprj),
                        initial_task="只在 R2 说明末尾追加 [小窗口验证]",
                        planner_fn=_local_planner,
                        env={},
                        settings_store=ModelSettingsStore(tmp_dir / "model_settings.json"),
                        credential_store_factory=lambda target: InMemoryCredentialStore(target, cred_backing),
                    )
                    app.model_provider_var.set(MODEL_PROVIDER_CUSTOM)
                    app.custom_endpoint_var.set(server.base_url)
                    app.custom_model_var.set("custom-small-model")
                    app.api_key_var.set("sk-small-ok")
                    root.geometry("920x668")
                    root.update_idletasks()
                    root.update()

                    self.assertTrue(app.start_planning())
                    _wait_idle(root, lambda: app._running)
                    self.assertEqual(app.plan_status_var.get(), "等待确认")

                    win_x = root.winfo_rootx()
                    win_y = root.winfo_rooty()
                    win_w = root.winfo_width()
                    win_h = root.winfo_height()
                    for widget in (
                        app.custom_endpoint_entry,
                        app.custom_model_entry,
                        app.test_connection_btn,
                        app.save_model_settings_btn,
                        app.plan_status_badge,
                        app.confirm_btn,
                        app.open_dir_btn,
                    ):
                        left = widget.winfo_rootx() - win_x
                        top = widget.winfo_rooty() - win_y
                        self.assertGreaterEqual(left, 0)
                        self.assertGreaterEqual(top, 0)
                        self.assertLessEqual(left + widget.winfo_width(), win_w)
                        self.assertLessEqual(top + widget.winfo_height(), win_h)

                    linespace = tkfont.Font(font=app.old_value_text.cget("font")).metrics("linespace")
                    self.assertGreaterEqual(app.old_value_text.winfo_height(), linespace * 3)
                    self.assertGreaterEqual(app.new_value_text.winfo_height(), linespace * 3)
                finally:
                    root.destroy()


if __name__ == "__main__":
    unittest.main()
