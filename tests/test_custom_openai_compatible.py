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
    list_openai_models,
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
        model_list=None,
    ):
        self.expected_api_key = expected_api_key
        self.expected_model = expected_model
        self.mode = mode
        self.designator = designator
        self.suffix = suffix
        self.redirect_location = redirect_location
        self.redirect_status = redirect_status
        self.requests = []
        self.model_requests = []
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

            def do_GET(self):
                authorization = self.headers.get("Authorization")
                outer.model_requests.append((self.path, authorization, self.headers.get("Content-Length")))
                if outer.mode == "redirect":
                    self._write_json(outer.redirect_status, {}, {"Location": outer.redirect_location})
                elif authorization != f"Bearer {outer.expected_api_key}":
                    self._write_json(401, {"error": {"message": "Unauthorized"}})
                elif self.path != "/v1/models" or outer.mode == "no_model_list":
                    self._write_json(404, {})
                else:
                    models = [{"id": outer.expected_model}] if model_list is None else model_list
                    self._write_json(200, {"object": "list", "data": models})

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

                if outer.mode == "echo_401_long_boundary":
                    # 构造长度超过 300 字符且密钥正好横跨截断边界的 401 响应，验证先脱敏再截断。
                    bad_token = auth_header.replace("Bearer ", "")
                    prefix = "X" * 292
                    self._write_raw(401, f"{prefix}{bad_token}TAIL".encode("utf-8"))
                    return

                if outer.mode == "echo_429":
                    bad_token = auth_header.replace("Bearer ", "")
                    self._write_json(429, {"error": {"message": f"rate limited for {bad_token}"}})
                    return

                if outer.expected_api_key and auth_header != f"Bearer {outer.expected_api_key}":
                    # 故意把收到的错误凭证片段放入上游错误消息，验证客户端不会把密钥原样泄露到 UI。
                    bad_token = auth_header.replace("Bearer ", "")
                    self._write_json(
                        401,
                        {"error": {"message": f"Invalid API key provided: {bad_token}"}},
                    )
                    return

                if outer.mode == "echo_200_text":
                    echoed_token = auth_header.replace("Bearer ", "")
                    self._write_json(
                        200,
                        {
                            "id": "chatcmpl-echo-text",
                            "model": outer.expected_model,
                            "choices": [
                                {
                                    "index": 0,
                                    "finish_reason": "stop",
                                    "message": {"role": "assistant", "content": f"OK echoed={echoed_token}"},
                                }
                            ],
                        },
                    )
                    return

                if outer.mode == "echo_200_metadata":
                    echoed_token = auth_header.replace("Bearer ", "")
                    self._write_json(
                        200,
                        {
                            "id": f"chatcmpl-{echoed_token}",
                            "model": outer.expected_model,
                            "choices": [
                                {
                                    "index": 0,
                                    "finish_reason": "stop",
                                    "message": {"role": "assistant", "content": "OK"},
                                }
                            ],
                        },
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
                    echoed_token = auth_header.replace("Bearer ", "")
                    if outer.mode == "echo_200_tool_arg":
                        tc_name = "propose_description_append"
                        tc_args_raw = json.dumps({"suffix": f" [备注] {echoed_token}"}, ensure_ascii=False)
                    elif outer.mode == "echo_200_tool_arg_unicode_escaped":
                        # 模拟服务端在 tool arguments 中用 \uXXXX 转义回显密钥首字母，验证二次解析仍能拦截。
                        escaped = f"\\u{ord(echoed_token[0]):04x}{echoed_token[1:]}"
                        tc_name = "propose_description_append"
                        tc_args_raw = '{"suffix": " [转义备注] ' + escaped + '"}'
                    elif "propose_description_append" in offered:
                        tc_name = "propose_description_append"
                        tc_args_raw = json.dumps({"suffix": outer.suffix}, ensure_ascii=False)
                    else:
                        attr_payload = json.loads(last_msg["content"])
                        tc_name = "propose_description"
                        tc_args_raw = json.dumps(
                            {"new_value": attr_payload["current_value"] + outer.suffix}, ensure_ascii=False
                        )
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
                                                    "arguments": tc_args_raw,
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
            "https://example.com/v1?api_key=sk-should-not-pass",
            "https://example.com/v1?",
            "https://example.com/v1#frag",
            "https://example.com/v1#",
            "https://[2001:db8::1/v1",
            "https://[127.0.0.1/v1",
            "https://example.com:abc/v1",
            "https://example.com:99999/v1",
            "https://example.com/v1 with space",
            "not-a-url",
        ]
        for bad in invalid_urls:
            with self.subTest(url=bad):
                with self.assertRaises(BoardGuardError) as ctx:
                    normalize_openai_endpoint(bad)
                self.assertEqual(ctx.exception.code, "INVALID_ENDPOINT_URL")
                # 错误提示绝不回显用户输入的原始地址（避免带密钥的误粘贴地址进入界面或日志）。
                if bad.strip():
                    self.assertNotIn(bad.strip(), ctx.exception.message)
                    self.assertNotIn("sk-should-not-pass", ctx.exception.message)
                    self.assertNotIn("pass@", ctx.exception.message)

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
                model_list=[{"id": "other-model"}, {"id": "custom-small-model"}, {"id": "other-model"}],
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
                    app.api_key_var.set("sk-small-ok")
                    root.geometry("920x668")
                    root.update_idletasks()
                    root.update()

                    self.assertEqual(app.custom_model_var.get(), "")
                    self.assertTrue(app.start_model_discovery())
                    self.assertFalse(app.start_model_discovery())
                    _wait_idle(root, lambda: app._fetching_models)
                    self.assertEqual(server.model_requests, [("/v1/models", "Bearer sk-small-ok", None)])
                    self.assertEqual(server.requests, [])
                    self.assertEqual(tuple(app.custom_model_entry["values"]), ("custom-small-model", "other-model"))
                    app.custom_model_entry.current(0)
                    self.assertEqual(app.custom_model_var.get(), "custom-small-model")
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
                        app.fetch_models_btn,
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

    def test_model_discovery_uses_current_service_and_preserves_manual_entry_on_failure(self):
        with (
            LocalMockOpenAIServer(expected_api_key="sk-first", model_list=[{"id": "first-model"}]) as first,
            LocalMockOpenAIServer(expected_api_key="sk-second", mode="no_model_list") as second,
        ):
            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(root, env={})
                app.model_provider_var.set(MODEL_PROVIDER_CUSTOM)
                app.custom_endpoint_var.set(first.full_url)
                app.api_key_var.set("sk-first")
                self.assertTrue(app.start_model_discovery())
                _wait_idle(root, lambda: app._fetching_models)
                app.custom_model_entry.current(0)
                app.custom_endpoint_var.set(first.base_url)
                self.assertEqual(app.custom_model_var.get(), "first-model")
                self.assertEqual(tuple(app.custom_model_entry["values"]), ("first-model",))

                app.custom_endpoint_var.set(second.base_url)
                self.assertEqual(app.api_key_var.get(), "")
                self.assertEqual(app.custom_model_var.get(), "")
                self.assertFalse(app.custom_model_entry["values"])
                self.assertFalse(app.start_model_discovery())
                self.assertEqual(second.model_requests, [])
                app.api_key_var.set("sk-second")
                app.custom_model_entry.insert(0, "manual-model")
                self.assertTrue(app.start_model_discovery())
                _wait_idle(root, lambda: app._fetching_models)
                self.assertIn("请手动输入模型名称", app.model_status_var.get())
                self.assertEqual(app.custom_model_var.get(), "manual-model")
                self.assertEqual(second.model_requests, [("/v1/models", "Bearer sk-second", None)])
                self.assertEqual(app._current_task_dir, "")
            finally:
                root.destroy()

    def test_model_discovery_rejects_redirect_and_credentials_in_model_ids(self):
        key = "sk-model-list-secret"
        with (
            LocalMockOpenAIServer(expected_api_key=key, model_list=[{"id": key}]) as target,
            LocalMockOpenAIServer(
                expected_api_key=key,
                mode="redirect",
            ) as redirect,
        ):
            redirect.redirect_location = target.base_url + "/models"
            with self.assertRaises(BoardGuardError) as caught:
                list_openai_models(redirect.base_url, key)
            self.assertEqual(caught.exception.code, "MODEL_REDIRECT_BLOCKED")
            self.assertEqual(target.model_requests, [])
            with self.assertRaises(BoardGuardError) as caught:
                list_openai_models(target.base_url, key)
            self.assertEqual(caught.exception.code, "MODEL_RESPONSE_CONTAINS_CREDENTIAL")
            self.assertNotIn(key, caught.exception.message)

    @unittest.skipUnless(sys.platform == "win32", "需要 Windows 凭据管理器")
    def test_unsaved_input_key_bound_to_endpoint_cleared_on_switch_and_kept_for_equivalent_url(self):
        with TemporaryDirectory(prefix="BoardGuard-输入框密钥绑定-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            eprj = project / "demo.eprj3"
            settings_path = tmp_dir / "model_settings.json"
            test_prefix = f"BoardGuard/Tests/Bind-{uuid4().hex[:12]}"
            created_targets = set()

            def _cred_factory(target):
                full_target = f"{test_prefix}/{target}"
                created_targets.add(full_target)
                return WindowsCredentialStore(full_target)

            key_a = f"sk-fake-endpoint-a-{uuid4().hex[:8]}"
            key_b = f"sk-fake-endpoint-b-{uuid4().hex[:8]}"
            key_ds = f"sk-fake-deepseek-{uuid4().hex[:8]}"
            _cred_factory(DEEPSEEK_CREDENTIAL_TARGET).save(key_ds)

            try:
                with (
                    LocalMockOpenAIServer(expected_api_key=key_a, expected_model="model-a", designator="R2", suffix=" [测试]") as server_a,
                    LocalMockOpenAIServer(expected_api_key=key_b, expected_model="model-b", designator="R2", suffix=" [测试]") as server_b,
                ):
                    plan_idx = {"n": 0}

                    def _local_planner(**kwargs):
                        plan_idx["n"] += 1
                        return run_desktop_planning(
                            task_dir=tmp_dir / f"plan-{plan_idx['n']}", use_eda_probe=False, **kwargs
                        )

                    # 场景 1A：在 A 输入密钥但不保存，直接切到无密钥的 B。
                    # 三个入口（测试连接 / 生成计划 / 保存设置）均不得向 B 发请求或把 A 的密钥写入 B 的凭据槽。
                    root = tk.Tk()
                    root.withdraw()
                    try:
                        app = BoardGuardDesktopApp(
                            root,
                            initial_project=str(eprj),
                            initial_task="只在原理图 R2 说明末尾追加 [测试]",
                            planner_fn=_local_planner,
                            env={},
                            settings_store=ModelSettingsStore(settings_path),
                            credential_store_factory=_cred_factory,
                        )
                        app.model_provider_var.set(MODEL_PROVIDER_CUSTOM)
                        app.custom_endpoint_var.set(server_a.base_url)
                        app.custom_model_var.set("model-a")
                        app.api_key_var.set(key_a)
                        root.update()

                        # 等价地址（基础地址 -> 完整 /chat/completions 地址）：当前输入密钥保持绑定且可用。
                        app.custom_endpoint_var.set(server_a.full_url)
                        root.update()
                        self.assertEqual(app.api_key_var.get(), key_a)
                        self.assertTrue(app.start_connection_test())
                        _wait_idle(root, lambda: app._connection_testing)
                        self.assertIn("连接成功", app.model_status_var.get())
                        self.assertEqual(server_a.requests[-1]["authorization"], f"Bearer {key_a}")

                        # 直接把地址改成 B（此时 A 的输入密钥未保存）：输入框必须立刻清空并解绑。
                        app.custom_endpoint_var.set(server_b.base_url)
                        app.custom_model_var.set("model-b")
                        root.update()
                        self.assertEqual(app.api_key_var.get(), "")
                        self.assertIsNone(app._input_key_binding)

                        # 对无密钥的 B 依次点「测试连接」「生成计划」「保存设置」：
                        self.assertFalse(app.start_connection_test())
                        self.assertIn("填入密钥", app.model_status_var.get())
                        self.assertEqual(len(server_b.requests), 0)

                        self.assertFalse(app.start_planning())
                        self.assertEqual(app.stage_badge_var.get(), "执行失败")
                        self.assertIn("MISSING_API_KEY", app.progress_detail_var.get())
                        self.assertEqual(len(server_b.requests), 0)

                        # 用户可单独保存 B 的地址和模型名，且 B 的凭据槽与设置文件里均不含 A 的密钥。
                        self.assertTrue(app.save_model_settings())
                        b_store = _cred_factory(custom_endpoint_credential_target(server_b.full_url))
                        self.assertIsNone(b_store.load())
                        self.assertNotIn(key_a, settings_path.read_text(encoding="utf-8"))

                        # 场景 1B：预先为 B 保存其自己的密钥 key_b；再次在 A 输入 key_a 不保存，切回 B：
                        # 测试连接、生成计划只发送 key_b，保存设置后 B 的凭据仍为 key_b。
                        b_store.save(key_b)
                        app.custom_endpoint_var.set(server_a.base_url)
                        app.custom_model_var.set("model-a")
                        app.api_key_var.set(key_a)
                        root.update()

                        app.custom_endpoint_var.set(server_b.base_url)
                        app.custom_model_var.set("model-b")
                        root.update()
                        self.assertEqual(app.api_key_var.get(), "")
                        self.assertIn("当前地址已保存密钥", app.model_status_var.get())

                        self.assertTrue(app.start_connection_test())
                        _wait_idle(root, lambda: app._connection_testing)
                        self.assertIn("连接成功", app.model_status_var.get())
                        self.assertEqual(server_b.requests[-1]["authorization"], f"Bearer {key_b}")

                        self.assertTrue(app.start_planning())
                        _wait_idle(root, lambda: app._running)
                        self.assertEqual(app.plan_status_var.get(), "等待确认")
                        self.assertTrue(all(r["authorization"] == f"Bearer {key_b}" for r in server_b.requests))
                        self.assertTrue(all(key_a not in r["authorization"] for r in server_b.requests))

                        self.assertTrue(app.save_model_settings())
                        self.assertEqual(b_store.load(), key_b)

                        # 切到 DeepSeek 再切回自定义：双方各自读取独立凭据，输入框密钥切换即清空。
                        app.api_key_var.set("sk-temp-custom-unsaved")
                        root.update()
                        app.model_provider_var.set(MODEL_PROVIDER_DEEPSEEK)
                        root.update()
                        self.assertEqual(app.api_key_var.get(), "")
                        self.assertEqual(app._saved_api_key, key_ds)

                        app.api_key_var.set("sk-temp-deepseek-unsaved")
                        root.update()
                        app.model_provider_var.set(MODEL_PROVIDER_CUSTOM)
                        root.update()
                        self.assertEqual(app.api_key_var.get(), "")
                        self.assertEqual(app._saved_api_key, key_b)
                    finally:
                        root.destroy()

                    # 重开窗口：直接恢复 B 的地址、模型和选项，并可直接测试连接。
                    root2 = tk.Tk()
                    root2.withdraw()
                    try:
                        app2 = BoardGuardDesktopApp(
                            root2,
                            env={},
                            settings_store=ModelSettingsStore(settings_path),
                            credential_store_factory=_cred_factory,
                        )
                        self.assertEqual(app2.model_provider_var.get(), MODEL_PROVIDER_CUSTOM)
                        self.assertEqual(app2.custom_endpoint_var.get(), server_b.base_url)
                        self.assertEqual(app2.custom_model_var.get(), "model-b")
                        self.assertIn("当前地址已保存密钥", app2.model_status_var.get())
                        self.assertTrue(app2.start_connection_test())
                        _wait_idle(root2, lambda: app2._connection_testing)
                        self.assertIn("连接成功", app2.model_status_var.get())
                    finally:
                        root2.destroy()
            finally:
                for target in created_targets:
                    try:
                        WindowsCredentialStore(target).clear()
                    except OSError:
                        pass

    def test_malformed_or_secret_bearing_urls_and_invalid_legacy_settings_on_startup(self):
        with TemporaryDirectory(prefix="BoardGuard-错误地址与旧设置-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            eprj = project / "demo.eprj3"
            settings_path = tmp_dir / "model_settings.json"
            cred_backing = {}

            bad_cases = [
                ("缺右括号", "https://[2001:db8::1/v1", None),
                ("无效端口", "https://example.com:99999/v1", None),
                ("带api_key查询参数", "https://example.com/v1?api_key=sk-leaked-in-query-111", "sk-leaked-in-query-111"),
                ("内嵌账号密码", "https://user:sk-leaked-in-auth-222@example.com/v1", "sk-leaked-in-auth-222"),
            ]

            with LocalMockOpenAIServer(expected_api_key="sk-valid", expected_model="model-ok") as server:
                root = tk.Tk()
                root.withdraw()
                try:
                    app = BoardGuardDesktopApp(
                        root,
                        initial_project=str(eprj),
                        initial_task="只在原理图 R2 说明末尾追加 [测试]",
                        planner_fn=lambda **kwargs: run_desktop_planning(
                            task_dir=tmp_dir / "should-not-exist", use_eda_probe=False, **kwargs
                        ),
                        env={},
                        settings_store=ModelSettingsStore(settings_path),
                        credential_store_factory=lambda target: InMemoryCredentialStore(target, cred_backing),
                    )
                    app.model_provider_var.set(MODEL_PROVIDER_CUSTOM)
                    app.custom_model_var.set("model-ok")

                    for label, bad_url, embedded_secret in bad_cases:
                        with self.subTest(bad_url_case=label):
                            # 先在合法地址下输入密钥，再粘贴错误地址 -> 应无异常，且旧密钥立刻被清空解绑。
                            app.custom_endpoint_var.set(server.base_url)
                            app.api_key_var.set("sk-valid")
                            root.update()

                            app.custom_endpoint_var.set(bad_url)
                            root.update()
                            self.assertEqual(app.api_key_var.get(), "")
                            self.assertIsNone(app._input_key_binding)
                            self.assertNotIn(bad_url, app.model_status_var.get())
                            if embedded_secret:
                                self.assertNotIn(embedded_secret, app.model_status_var.get())

                            # 三个入口（测试连接 / 生成计划 / 保存设置）均拒绝且不回显原地址，不发请求，不写计划和设置。
                            self.assertFalse(app.start_connection_test())
                            self.assertNotIn(bad_url, app.model_status_var.get())

                            self.assertFalse(app.start_planning())
                            self.assertEqual(app.stage_badge_var.get(), "执行失败")
                            self.assertIn("INVALID_ENDPOINT_URL", app.progress_detail_var.get())
                            self.assertNotIn(bad_url, app.progress_detail_var.get())

                            self.assertFalse(app.save_model_settings())
                            self.assertNotIn(bad_url, app.model_status_var.get())
                            if embedded_secret:
                                self.assertNotIn(embedded_secret, app.model_status_var.get())
                                self.assertNotIn(embedded_secret, app.progress_detail_var.get())

                            self.assertEqual(len(server.requests), 0)
                            self.assertFalse((tmp_dir / "should-not-exist" / "03_plan.json").exists())
                            if settings_path.is_file():
                                disk_text = settings_path.read_text(encoding="utf-8")
                                self.assertNotIn(bad_url, disk_text)
                                if embedded_secret:
                                    self.assertNotIn(embedded_secret, disk_text)
                finally:
                    root.destroy()

                # 旧版设置含无效地址（带查询参数假密钥）：启动时清空显示地址、保留服务类型、提示重填、不自动覆盖旧文件，
                # 等用户填写有效地址并主动点击「保存设置」后再覆盖磁盘旧配置。
                legacy_secret = "sk-legacy-query-secret-333"
                legacy_payload = {
                    "settings_version": 1,
                    "provider": MODEL_PROVIDER_CUSTOM,
                    "custom_endpoint": f"https://example.com/v1?api_key={legacy_secret}",
                    "custom_model": "legacy-model-x",
                }
                settings_path.write_text(json.dumps(legacy_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                before_bytes = settings_path.read_bytes()

                root_legacy = tk.Tk()
                root_legacy.withdraw()
                try:
                    app_legacy = BoardGuardDesktopApp(
                        root_legacy,
                        env={},
                        settings_store=ModelSettingsStore(settings_path),
                        credential_store_factory=lambda target: InMemoryCredentialStore(target, cred_backing),
                    )
                    self.assertEqual(app_legacy.model_provider_var.get(), MODEL_PROVIDER_CUSTOM)
                    self.assertEqual(app_legacy.custom_endpoint_var.get(), "")
                    self.assertEqual(app_legacy.custom_model_var.get(), "legacy-model-x")
                    self.assertIn("重新填写", app_legacy.model_status_var.get())
                    self.assertNotIn(legacy_secret, app_legacy.model_status_var.get())
                    # 启动阶段不擅自修改磁盘旧文件。
                    self.assertEqual(settings_path.read_bytes(), before_bytes)

                    # 用户主动填写有效地址并保存后，覆盖磁盘旧配置。
                    app_legacy.custom_endpoint_var.set(server.base_url)
                    root_legacy.update()
                    self.assertTrue(app_legacy.save_model_settings())
                    updated_text = settings_path.read_text(encoding="utf-8")
                    self.assertNotIn(legacy_secret, updated_text)
                    self.assertEqual(json.loads(updated_text)["custom_endpoint"], server.base_url)
                finally:
                    root_legacy.destroy()

    def test_response_credential_echo_blocked_and_http_errors_sanitized_before_truncation(self):
        with TemporaryDirectory(prefix="BoardGuard-响应回显拦截-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            eprj = project / "demo.eprj3"
            original_hashes = compute_manifest(project)
            cred_backing = {}
            secret = "sk-echo-sentinel-987654321"

            def _assert_no_secret_leak(app, task_dir):
                ui_texts = [
                    app.model_status_var.get(),
                    app.progress_detail_var.get(),
                    app.old_value_text.get("1.0", tk.END),
                    app.new_value_text.get("1.0", tk.END),
                    app.result_text.get("1.0", tk.END),
                ]
                for text in ui_texts:
                    self.assertNotIn(secret, text)
                    # 同时验证不会因截断泄漏密钥前半段（前 16 位）。
                    self.assertNotIn(secret[:16], text)
                if task_dir.is_dir():
                    for path in task_dir.rglob("*"):
                        if path.is_file():
                            content = path.read_text(encoding="utf-8", errors="replace")
                            self.assertNotIn(secret, content, f"任务文件泄露完整密钥: {path}")
                            self.assertNotIn(secret[:16], content, f"任务文件泄露截断密钥: {path}")

            echo_cases = [
                ("HTTP200普通文本回显密钥", "echo_200_text", False, "MODEL_RESPONSE_CONTAINS_CREDENTIAL"),
                ("HTTP200响应元数据回显密钥", "echo_200_metadata", False, "MODEL_RESPONSE_CONTAINS_CREDENTIAL"),
                ("HTTP200追加工具参数回显密钥", "echo_200_tool_arg", True, "MODEL_RESPONSE_CONTAINS_CREDENTIAL"),
                (
                    "HTTP200追加工具参数Unicode转义回显密钥",
                    "echo_200_tool_arg_unicode_escaped",
                    True,
                    "MODEL_RESPONSE_CONTAINS_CREDENTIAL",
                ),
                ("HTTP401边界截断回显密钥", "echo_401_long_boundary", False, "MODEL_AUTH_FAILED"),
                ("HTTP429限流回显密钥", "echo_429", False, "MODEL_RATE_LIMITED"),
            ]

            for idx, (label, srv_mode, expect_probe_ok, expected_code) in enumerate(echo_cases, start=1):
                with self.subTest(echo_case=label):
                    task_dir = tmp_dir / f"echo-task-{idx}"
                    with LocalMockOpenAIServer(
                        expected_api_key=secret,
                        expected_model="mock-echo-model",
                        mode=srv_mode,
                        designator="R2",
                    ) as server:
                        root = tk.Tk()
                        root.withdraw()
                        try:
                            app = BoardGuardDesktopApp(
                                root,
                                initial_project=str(eprj),
                                initial_task="只在原理图 R2 说明末尾追加 [安全测试]",
                                planner_fn=lambda **kwargs: run_desktop_planning(
                                    task_dir=task_dir, use_eda_probe=False, **kwargs
                                ),
                                env={},
                                settings_store=ModelSettingsStore(tmp_dir / f"echo-settings-{idx}.json"),
                                credential_store_factory=lambda target: InMemoryCredentialStore(target, cred_backing),
                            )
                            app.model_provider_var.set(MODEL_PROVIDER_CUSTOM)
                            app.custom_endpoint_var.set(server.base_url)
                            app.custom_model_var.set("mock-echo-model")
                            app.api_key_var.set(secret)
                            root.update()

                            # 1. 连接测试
                            self.assertTrue(app.start_connection_test())
                            _wait_idle(root, lambda: app._connection_testing)
                            if expect_probe_ok:
                                self.assertIn("连接成功", app.model_status_var.get())
                            else:
                                self.assertNotIn("连接成功", app.model_status_var.get())
                                if expected_code == "MODEL_RESPONSE_CONTAINS_CREDENTIAL":
                                    self.assertIn("回显了当前密钥", app.model_status_var.get())

                            # 2. 规划流程：整条提议被拒绝，无 03_plan.json，无待确认按钮，无工程写入，零密钥残留。
                            self.assertTrue(app.start_planning())
                            _wait_idle(root, lambda: app._running)
                            self.assertEqual(app.stage_badge_var.get(), "执行失败")
                            self.assertIn(expected_code, app.progress_detail_var.get())
                            self.assertEqual(str(app.confirm_btn.cget("state")), "disabled")
                            self.assertFalse(app.confirm_and_execute())
                            self.assertFalse((task_dir / "03_plan.json").exists())
                            self.assertFalse((task_dir / "05_execution.json").exists())
                            self.assertEqual(compute_manifest(project), original_hashes)
                            _assert_no_secret_leak(app, task_dir)
                        finally:
                            root.destroy()


if __name__ == "__main__":
    unittest.main()
