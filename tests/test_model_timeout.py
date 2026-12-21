"""BoardGuard 模型超时机制离线专项测试（基于本机 127.0.0.1 HTTP 模拟服务）。

严格隔离说明：
- 仅使用本机 loopback（127.0.0.1）`ThreadingHTTPServer` 模拟服务与缩短超时参数（0.2s–0.9s），
  绝不消耗真实在线模型额度、绝不调用真实嘉立创 CLI、绝不真等 90 秒。
- 全部 24 项离线场景覆盖总请求 deadline 截断（含多行/逐字节慢响应头、慢响应体与 DNS 有界隔离）、
  错误分类隔离、连续超时资源释放、旧式客户端与提议拒绝路径审计一致性、用户配置 5~300s 边界一致性、
  多轮与纠正后超时、桌面端迟到响应请求序号防护、旧配置向后兼容及凭据与 5 文件原件保护。
"""

from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import struct
import sys
from tempfile import TemporaryDirectory
import threading
import time
import tkinter as tk
import unittest
from unittest import mock
from urllib.error import URLError
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import boardguard.adapters as adapters_pkg
from boardguard.adapters.deepseek import DEEPSEEK_MODEL, DeepSeekClient
from boardguard.adapters.model_settings import (
    InMemoryCredentialStore,
    InMemoryModelSettingsStore,
    ModelSettingsStore,
    default_model_settings,
)
from boardguard.adapters.openai_compatible import (
    DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS,
    DEFAULT_PLANNING_TIMEOUT_SECONDS,
    DEFAULT_TIMEOUT_SECONDS,
    MAX_TIMEOUT_SECONDS,
    MIN_RUNTIME_TIMEOUT_SECONDS,
    MIN_TIMEOUT_SECONDS,
    MODEL_PROVIDER_CUSTOM,
    MODEL_PROVIDER_DEEPSEEK,
    OpenAICompatibleClient,
    SHORT_TIMEOUT_BASELINE_SECONDS,
    _get_dns_resolver_stats,
    list_openai_models,
    validate_timeout_seconds,
)
from boardguard.core.errors import BoardGuardError
from boardguard.core.project import compute_manifest
from boardguard.desktop.app import BoardGuardDesktopApp
from boardguard.workflow.planner import run_desktop_planning
from tests.test_phase_a_unit import _rec


def _create_five_file_project(root: Path, *, r2_description="第二个电阻说明") -> Path:
    """创建包含精确 5 个文件的本地单板单页 .eprj3 合成工程（模拟真实工程目录结构）。"""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    sheet1 = "sheet-uuid-timeout-0001"
    index = {
        "profile": {
            "boards": {"board-1": {}},
            "sheets": {sheet1: {"version": "1", "updateTime": 1}},
            "schematics": {"sch-1": {"version": "1", "updateTime": 1}},
            "pcbs": {"pcb-1": {}},
        }
    }
    (root / "demo.eprj3").write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    (root / "eprj3-intro.md").write_text("# Synthetic 5-file EasyEDA Project\n", encoding="utf-8")

    sch_dir = root / "sch" / "Schematic1"
    sch_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "SCH_PAGE", "uuid": sheet1, "updateTime": 1, "version": "1"}),
        _rec({"type": "COMPONENT", "ticket": 2, "id": "comp-r1-a"}, {"x": 100, "y": 100}),
        _rec({"type": "ATTR", "ticket": 3, "id": "attr-r1-ref-a"}, {"parentId": "comp-r1-a", "key": "Designator", "value": "R1"}),
        _rec({"type": "ATTR", "ticket": 4, "id": "attr-r1-val-a"}, {"parentId": "comp-r1-a", "key": "Value", "value": "10kΩ"}),
        _rec(
            {"type": "ATTR", "ticket": 5, "id": "attr-r1-desc-a"},
            {
                "parentId": "comp-r1-a",
                "key": "Description",
                "value": "原始电阻说明",
                "x": None,
                "y": None,
                "rotation": None,
                "keyVisible": None,
                "valueVisible": None,
                "zIndex": 12,
            },
        ),
        _rec({"type": "COMPONENT", "ticket": 8, "id": "comp-r2-a"}, {"x": 300, "y": 100}),
        _rec({"type": "ATTR", "ticket": 9, "id": "attr-r2-ref-a"}, {"parentId": "comp-r2-a", "key": "Designator", "value": "R2"}),
        _rec({"type": "ATTR", "ticket": 10, "id": "attr-r2-val-a"}, {"parentId": "comp-r2-a", "key": "Value", "value": "4.7kΩ"}),
        _rec(
            {"type": "ATTR", "ticket": 11, "id": "attr-r2-desc-a"},
            {
                "parentId": "comp-r2-a",
                "key": "Description",
                "value": r2_description,
                "x": None,
                "y": None,
                "rotation": None,
                "keyVisible": None,
                "valueVisible": None,
                "zIndex": 15,
            },
        ),
    ]
    (sch_dir / "P1.esch2").write_text("".join(lines), encoding="utf-8")
    (sch_dir / "Schematic1.ecfg").write_text('{"schemaVersion":"1"}\n', encoding="utf-8")

    pcb_dir = root / "pcb"
    pcb_dir.mkdir(parents=True, exist_ok=True)
    (pcb_dir / "PCB1.epcb2").write_text(
        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "PCB", "uuid": "pcb-1", "updateTime": 1, "version": "1"}),
        encoding="utf-8",
    )
    return root


def _chat_text_payload(model, content="OK", *, response_id="chatcmpl-text"):
    return {
        "id": response_id,
        "model": model,
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ],
        "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
    }


def _chat_tool_payload(model, call_id, name, arguments_dict, *, response_id="chatcmpl-tool"):
    return {
        "id": response_id,
        "model": model,
        "choices": [
            {
                "index": 0,
                "finish_reason": "tool_calls",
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
        ],
        "usage": {"prompt_tokens": 25, "completion_tokens": 12, "total_tokens": 37},
    }


def _extract_last_tool_payload(parsed_body):
    messages = (parsed_body or {}).get("messages") or []
    if not messages or messages[-1].get("role") != "tool":
        return None
    try:
        return json.loads(messages[-1].get("content") or "{}")
    except json.JSONDecodeError:
        return None


def _build_standard_append_round_payload(round_no, parsed_body, *, designator="R2", suffix=" [超时测试通过]", fallback_model="mock-model"):
    req_model = (parsed_body or {}).get("model") or fallback_model
    if round_no == 1:
        return _chat_tool_payload(
            req_model,
            "call_timeout_find_1",
            "find_component",
            {"designator": designator},
            response_id="chatcmpl-r1",
        )
    if round_no == 2:
        prev = _extract_last_tool_payload(parsed_body) or {}
        comp_id = prev.get("component_id") or "comp-r2-a"
        return _chat_tool_payload(
            req_model,
            "call_timeout_attr_2",
            "get_attribute",
            {"component_id": comp_id, "field": "Description"},
            response_id="chatcmpl-r2",
        )
    if round_no == 3:
        return _chat_tool_payload(
            req_model,
            "call_timeout_prop_3",
            "propose_description_append",
            {"suffix": suffix},
            response_id="chatcmpl-r3",
        )
    return _chat_text_payload(req_model, content=f"unexpected round {round_no}", response_id=f"chatcmpl-r{round_no}")


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class LocalTimeoutMockServer:
    """可控本机 127.0.0.1 HTTP 模拟服务，支持延迟、挂起、分块滴漏、中途断连、RST 与多状态码。"""

    def __init__(self, post_handler, *, get_handler=None):
        self._post_handler = post_handler
        self._get_handler = get_handler
        self.stop_event = threading.Event()
        self.requests = []
        self.model_requests = []
        self._lock = threading.Lock()
        self._post_count = 0

        outer = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002
                return

            def write_json(self, status_code, payload, extra_headers=None):
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.write_raw(
                    status_code,
                    body,
                    content_type="application/json; charset=utf-8",
                    extra_headers=extra_headers,
                )

            def write_raw(self, status_code, raw_bytes, content_type="text/plain; charset=utf-8", extra_headers=None):
                self.close_connection = True
                try:
                    self.send_response(status_code)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(raw_bytes)))
                    self.send_header("Connection", "close")
                    if extra_headers:
                        for k, v in extra_headers.items():
                            self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(raw_bytes)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return

            def write_trickle_content_length(self, raw_bytes, *, chunk_size=20, interval=0.10, status_code=200):
                """立即返回指定 HTTP 状态码与 Content-Length，然后按小片慢速滴漏响应体。"""
                self.close_connection = True
                try:
                    self.send_response(status_code)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw_bytes)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.flush()
                    for idx in range(0, len(raw_bytes), chunk_size):
                        if outer.stop_event.wait(interval):
                            return
                        self.wfile.write(raw_bytes[idx : idx + chunk_size])
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return

            def write_trickle_chunked(self, raw_bytes, *, chunk_size=20, interval=0.10):
                """立即返回 HTTP 200 与 Transfer-Encoding: chunked，按小分块慢速滴漏。"""
                self.close_connection = True
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.flush()
                    for idx in range(0, len(raw_bytes), chunk_size):
                        if outer.stop_event.wait(interval):
                            return
                        part = raw_bytes[idx : idx + chunk_size]
                        frame = f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n"
                        self.wfile.write(frame)
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return

            def write_truncated_content_length(self, *, declared_length=500, partial_bytes=b'{"choices":[{"message":'):
                """声明较大 Content-Length 后只发部分字节即关闭连接。"""
                self.close_connection = True
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(declared_length))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(partial_bytes)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return

            def write_truncated_chunked(self, partial_chunk=b'{"choices":[{"message":'):
                """发送 chunked 首片后不发终止 0 块直接关闭连接。"""
                self.close_connection = True
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    frame = f"{len(partial_chunk):x}\r\n".encode("ascii") + partial_chunk + b"\r\n"
                    self.wfile.write(frame)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return

            def write_rst_mid_body(self, *, declared_length=600, partial_bytes=b'{"id":"rst-mid","choices":['):
                """发送部分正文后启用 SO_LINGER(1, 0) 发送 TCP RST 强制重置连接。"""
                self.close_connection = True
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(declared_length))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(partial_bytes)
                    self.wfile.flush()
                    self.connection.setsockopt(
                        socket.SOL_SOCKET,
                        socket.SO_LINGER,
                        struct.pack("HH" if sys.platform == "win32" else "ii", 1, 0),
                    )
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return

            def close_without_response(self):
                """接受请求后不发送任何响应行直接关闭连接（触发 RemoteDisconnected）。"""
                self.close_connection = True

            def hang_without_headers(self, max_wait=3.0):
                """连接建立并读取请求后挂起，不发送任何响应头，直到 stop_event 或 max_wait。"""
                self.close_connection = True
                outer.stop_event.wait(max_wait)

            def do_GET(self):
                self.close_connection = True
                auth = self.headers.get("Authorization", "")
                with outer._lock:
                    outer.model_requests.append({"path": self.path, "authorization": auth})
                if outer._get_handler is not None:
                    outer._get_handler(self, auth, outer.stop_event)
                    return
                self.write_json(200, {"object": "list", "data": [{"id": "mock-model"}]})

            def do_POST(self):
                self.close_connection = True
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw_body = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
                try:
                    parsed_body = json.loads(raw_body) if raw_body else {}
                except json.JSONDecodeError:
                    parsed_body = None
                auth = self.headers.get("Authorization", "")
                with outer._lock:
                    outer._post_count += 1
                    req_index = outer._post_count
                    outer.requests.append(
                        {
                            "index": req_index,
                            "path": self.path,
                            "authorization": auth,
                            "body": parsed_body,
                        }
                    )
                outer._post_handler(req_index, self, parsed_body, auth, outer.stop_event)

        self._httpd = _ReusableThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}/v1"

    @property
    def full_url(self):
        return f"http://127.0.0.1:{self.port}/v1/chat/completions"

    def reset_counter(self):
        with self._lock:
            self._post_count = 0

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *args):
        self.stop_event.set()
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=3.0)


def _wait_until(root, predicate, timeout=6.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        root.update()
        time.sleep(0.02)
    root.update_idletasks()
    root.update()
    if not predicate():
        raise AssertionError("桌面等待条件超时未满足")


def _assert_no_secret(test_case: unittest.TestCase, text: str, secret: str, *, context_label=""):
    encoded = quote(secret, safe="")
    test_case.assertNotIn(secret, text, msg=f"{context_label} 不得泄露原始密钥")
    if encoded != secret:
        test_case.assertNotIn(encoded, text, msg=f"{context_label} 不得泄露 URL 编码密钥")


def _assert_no_secret_in_task_dir(test_case: unittest.TestCase, task_dir: Path, secret: str):
    for file_path in sorted(task_dir.rglob("*")):
        if file_path.is_file():
            content = file_path.read_text(encoding="utf-8", errors="replace")
            _assert_no_secret(test_case, content, secret, context_label=str(file_path.name))


def _enter_write_blockers(stack: ExitStack):
    """拦截所有工程写入与确认执行入口，确保规划/超时阶段零写入调用。"""
    mocks = {}
    targets = (
        "boardguard.adapters.easyeda.execute_whitelisted_edit",
        "boardguard.adapters.easyeda.native_modify_attribute",
        "boardguard.workflow.session.confirm_plan_step",
        "boardguard.workflow.session.execute_and_verify_step",
    )
    for target in targets:
        mocks[target] = stack.enter_context(
            mock.patch(target, side_effect=AssertionError(f"规划或超时路径严禁调用写入入口: {target}"))
        )
    return mocks


class ModelTimeoutCoreTransportTests(unittest.TestCase):
    """覆盖场景 1~7：传输层超时控制、分块滴漏总时长 deadline、挂起、断连与状态码区分。"""

    def test_01_fast_response_generates_pending_plan(self):
        """场景 1：正常快速响应（0.05s 返回 -> 成功生成待确认计划）。"""
        suffix = " [快速响应通过]"

        def handler(req_idx, h, body, _auth, stop_event):
            if stop_event.wait(0.05):
                return
            payload = _build_standard_append_round_payload(req_idx, body, designator="R2", suffix=suffix)
            h.write_json(200, payload)

        with TemporaryDirectory(prefix="BG-Timeout-01-") as tmp, LocalTimeoutMockServer(handler) as srv:
            tmp_dir = Path(tmp)
            project = _create_five_file_project(tmp_dir / "proj")
            hashes_before = compute_manifest(project)
            self.assertEqual(len(hashes_before), 5)
            task_dir = tmp_dir / "task"

            with ExitStack() as stack:
                write_mocks = _enter_write_blockers(stack)
                summary = run_desktop_planning(
                    project_input=project / "demo.eprj3",
                    user_task=f"只在原理图 R2 的现有说明末尾追加{suffix}，其余保持原样。",
                    model_config={
                        "provider": MODEL_PROVIDER_CUSTOM,
                        "endpoint": srv.base_url,
                        "model": "mock-fast-model",
                    },
                    api_key="sk-fast-ok",
                    timeout=0.8,
                    task_dir=task_dir,
                    use_eda_probe=False,
                )

            self.assertEqual(summary["status"], "AWAITING_CONFIRMATION")
            self.assertEqual(summary["round_count"], 3)
            self.assertAlmostEqual(summary["timeout_seconds"], 0.8)
            self.assertTrue(summary["original_preserved"])
            self.assertEqual(summary["plan"]["status"], "PENDING_CONFIRMATION")
            self.assertEqual(summary["plan"]["target"]["designator"], "R2")
            self.assertEqual(summary["plan"]["target"]["new_value"], f"第二个电阻说明{suffix}")
            self.assertEqual(len(srv.requests), 3)
            self.assertTrue((task_dir / "03_plan.json").is_file())
            self.assertFalse((task_dir / "04_confirmation.json").exists())
            self.assertFalse((task_dir / "05_execution.json").exists())

            exchange = json.loads((task_dir / "03_model_exchange.json").read_text(encoding="utf-8"))
            self.assertAlmostEqual(exchange["timeout_seconds"], 0.8)
            self.assertEqual(compute_manifest(project), hashes_before)
            for m in write_mocks.values():
                self.assertEqual(m.call_count, 0)

    def test_02_exceeds_old_short_timeout_but_succeeds_within_new_timeout(self):
        """场景 2：超出旧短超时（0.25s）但在新配置（0.8s）范围内正常返回 -> 0.25s 超时、0.8s 完整 3 轮成功。"""
        suffix = " [新超时范围成功]"

        def handler(req_idx, h, body, _auth, stop_event):
            # 单轮 0.42s：大于旧短超时 0.25s，小于新配置 0.8s。
            if stop_event.wait(0.42):
                return
            payload = _build_standard_append_round_payload(req_idx, body, designator="R2", suffix=suffix)
            h.write_json(200, payload)

        with TemporaryDirectory(prefix="BG-Timeout-02-") as tmp, LocalTimeoutMockServer(handler) as srv:
            tmp_dir = Path(tmp)
            project = _create_five_file_project(tmp_dir / "proj")
            hashes_before = compute_manifest(project)
            task_short = tmp_dir / "task-short"
            task_new = tmp_dir / "task-new"

            with ExitStack() as stack:
                write_mocks = _enter_write_blockers(stack)
                # 1) 旧短超时 0.25s：第 1 轮直接触发 MODEL_TIMEOUT。
                with self.assertRaises(BoardGuardError) as ctx_short:
                    run_desktop_planning(
                        project_input=project / "demo.eprj3",
                        user_task=f"只在原理图 R2 的现有说明末尾追加{suffix}，其余保持原样。",
                        model_config={
                            "provider": MODEL_PROVIDER_CUSTOM,
                            "endpoint": srv.base_url,
                            "model": "mock-medium-latency",
                        },
                        api_key="sk-timeout-cmp",
                        timeout=0.25,
                        task_dir=task_short,
                        use_eda_probe=False,
                    )
                self.assertEqual(ctx_short.exception.code, "MODEL_TIMEOUT")
                self.assertAlmostEqual(ctx_short.exception.details["timeout_seconds"], 0.25)
                self.assertIn("0.25", ctx_short.exception.message)
                self.assertFalse((task_short / "03_plan.json").exists())
                short_summary = json.loads((task_short / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
                self.assertEqual(short_summary["status"], "FAILED")
                self.assertEqual(short_summary["stop_reason"], "MODEL_TIMEOUT")
                self.assertAlmostEqual(short_summary["timeout_seconds"], 0.25)
                self.assertEqual(len(srv.requests), 1)
                self.assertEqual(compute_manifest(project), hashes_before)

                # 2) 新配置超时 0.8s：同一服务延迟下完整 3 轮成功生成待确认计划。
                srv.reset_counter()
                summary = run_desktop_planning(
                    project_input=project / "demo.eprj3",
                    user_task=f"只在原理图 R2 的现有说明末尾追加{suffix}，其余保持原样。",
                    model_config={
                        "provider": MODEL_PROVIDER_CUSTOM,
                        "endpoint": srv.base_url,
                        "model": "mock-medium-latency",
                    },
                    api_key="sk-timeout-cmp",
                    timeout=0.8,
                    task_dir=task_new,
                    use_eda_probe=False,
                )

            self.assertEqual(summary["status"], "AWAITING_CONFIRMATION")
            self.assertEqual(summary["round_count"], 3)
            self.assertAlmostEqual(summary["timeout_seconds"], 0.8)
            self.assertEqual(summary["plan"]["status"], "PENDING_CONFIRMATION")
            self.assertEqual(summary["plan"]["target"]["new_value"], f"第二个电阻说明{suffix}")
            self.assertTrue((task_new / "03_plan.json").is_file())
            self.assertEqual(compute_manifest(project), hashes_before)
            for m in write_mocks.values():
                self.assertEqual(m.call_count, 0)

    def test_03_exceeds_configured_timeout_slow_and_trickle_body_enforces_deadline(self):
        """场景 3：慢响应与分块滴漏响应总时长超 deadline -> 准确抛出 MODEL_TIMEOUT（验证整体总时长受控）。"""
        # 构造 ~320 字节合法 JSON；若每次滴漏 16 字节间隔 0.10s，总时长约 2.0s，
        # 单片间隔 0.10s 远小于客户端 0.35s 超时，仅靠单次 socket timeout 会误放行。
        long_content = "OK-" + ("A" * 240)
        valid_body = json.dumps(_chat_text_payload("mock-trickle", content=long_content), ensure_ascii=False).encode("utf-8")

        cases = ("slow_before_headers", "trickle_content_length", "trickle_chunked")
        for mode in cases:
            with self.subTest(mode=mode):
                def handler(_idx, h, _body, _auth, stop_event, _mode=mode):
                    if _mode == "slow_before_headers":
                        if stop_event.wait(1.5):
                            return
                        h.write_raw(200, valid_body, content_type="application/json; charset=utf-8")
                    elif _mode == "trickle_content_length":
                        h.write_trickle_content_length(valid_body, chunk_size=16, interval=0.10)
                    else:
                        h.write_trickle_chunked(valid_body, chunk_size=16, interval=0.10)

                with LocalTimeoutMockServer(handler) as srv:
                    client = OpenAICompatibleClient(
                        "sk-trickle-secret",
                        model="mock-trickle",
                        endpoint=srv.base_url,
                        timeout=0.35,
                    )
                    t0 = time.monotonic()
                    with self.assertRaises(BoardGuardError) as ctx:
                        client.chat_completions([{"role": "user", "content": "hi"}], tools=None)
                    elapsed = time.monotonic() - t0

                self.assertEqual(ctx.exception.code, "MODEL_TIMEOUT")
                self.assertAlmostEqual(ctx.exception.details["timeout_seconds"], 0.35)
                # 必须在总 deadline 附近及时终止，绝不能拖满 ~1.5s–2.0s 才失败或误成功。
                self.assertGreaterEqual(elapsed, 0.25, msg=f"{mode} 过早结束 ({elapsed:.3f}s)")
                self.assertLess(elapsed, 1.10, msg=f"{mode} 未在总 deadline 截断 ({elapsed:.3f}s)")
                _assert_no_secret(self, ctx.exception.message, "sk-trickle-secret", context_label=mode)

        # 正向对照：分块慢速传输但总时长在 deadline 之内（约 0.2s < 1.2s）必须完整拼装响应体成功。
        for ok_mode in ("trickle_content_length_ok", "trickle_chunked_ok"):
            with self.subTest(mode=ok_mode):
                def ok_handler(_idx, h, _body, _auth, _stop_event, _mode=ok_mode):
                    if _mode == "trickle_content_length_ok":
                        h.write_trickle_content_length(valid_body, chunk_size=120, interval=0.04)
                    else:
                        h.write_trickle_chunked(valid_body, chunk_size=120, interval=0.04)

                with LocalTimeoutMockServer(ok_handler) as srv:
                    client = OpenAICompatibleClient(
                        "sk-trickle-ok",
                        model="mock-trickle",
                        endpoint=srv.base_url,
                        timeout=1.2,
                    )
                    res = client.chat_completions([{"role": "user", "content": "hi"}], tools=None)
                self.assertEqual(res["message"]["content"], long_content)

    def test_04_connection_hang_without_headers_triggers_model_timeout(self):
        """场景 4：连接建立后挂起不返回响应头（hang -> 触发 MODEL_TIMEOUT）。"""
        def handler(_idx, h, _body, _auth, _stop_event):
            h.hang_without_headers(max_wait=3.0)

        with LocalTimeoutMockServer(handler) as srv:
            clients = (
                (
                    "OpenAICompatibleClient",
                    OpenAICompatibleClient("sk-hang-oa", model="mock-hang", endpoint=srv.base_url, timeout=0.3),
                    "sk-hang-oa",
                ),
                (
                    "DeepSeekClient",
                    DeepSeekClient("sk-hang-ds", endpoint=srv.full_url, timeout=0.3),
                    "sk-hang-ds",
                ),
            )
            for label, client, secret in clients:
                with self.subTest(adapter=label):
                    t0 = time.monotonic()
                    with self.assertRaises(BoardGuardError) as ctx:
                        client.chat_completions([{"role": "user", "content": "hi"}], tools=None)
                    elapsed = time.monotonic() - t0
                    self.assertEqual(ctx.exception.code, "MODEL_TIMEOUT")
                    self.assertAlmostEqual(ctx.exception.details["timeout_seconds"], 0.3)
                    self.assertLess(elapsed, 1.1)
                    _assert_no_secret(self, ctx.exception.message, secret, context_label=label)

    def test_05_mid_body_disconnect_and_truncation_classified_as_network_error(self):
        """场景 5：读取响应体过程中服务端异常断开/截断（IncompleteRead / 连接重置 -> MODEL_NETWORK_ERROR）。"""
        modes = (
            "truncated_content_length",
            "truncated_chunked",
            "tcp_rst_mid_body",
            "remote_disconnected_no_status",
        )
        for mode in modes:
            with self.subTest(mode=mode):
                def handler(_idx, h, _body, _auth, _stop_event, _mode=mode):
                    if _mode == "truncated_content_length":
                        h.write_truncated_content_length(declared_length=500, partial_bytes=b'{"id":"cut","choices":[')
                    elif _mode == "truncated_chunked":
                        h.write_truncated_chunked(partial_chunk=b'{"id":"cut-chunked","choices":[')
                    elif _mode == "tcp_rst_mid_body":
                        h.write_rst_mid_body()
                    else:
                        h.close_without_response()

                with LocalTimeoutMockServer(handler) as srv:
                    client = OpenAICompatibleClient(
                        "sk-disconnect-secret",
                        model="mock-cut",
                        endpoint=srv.base_url,
                        timeout=1.5,
                    )
                    with self.assertRaises(BoardGuardError) as ctx:
                        client.chat_completions([{"role": "user", "content": "hi"}], tools=None)

                self.assertEqual(
                    ctx.exception.code,
                    "MODEL_NETWORK_ERROR",
                    msg=f"{mode} 应归类为 MODEL_NETWORK_ERROR，实际得到 {ctx.exception.code}: {ctx.exception.message}",
                )
                _assert_no_secret(self, ctx.exception.message, "sk-disconnect-secret", context_label=mode)

    def test_06_http_status_codes_accurately_classified_not_timeout(self):
        """场景 6：HTTP 401/403（MODEL_AUTH_FAILED）、429（MODEL_RATE_LIMITED）、500/502/503（MODEL_SERVICE_ERROR）准确区分。"""
        secret = "sk-status-secret-9911"
        expected_map = (
            (401, "MODEL_AUTH_FAILED"),
            (403, "MODEL_AUTH_FAILED"),
            (429, "MODEL_RATE_LIMITED"),
            (500, "MODEL_SERVICE_ERROR"),
            (502, "MODEL_SERVICE_ERROR"),
            (503, "MODEL_SERVICE_ERROR"),
        )
        for status_code, expected_code in expected_map:
            with self.subTest(http_status=status_code):
                def handler(_idx, h, _body, auth, _stop_event, _code=status_code):
                    token = auth.replace("Bearer ", "")
                    h.write_json(_code, {"error": {"message": f"Upstream HTTP {_code} for {token}"}})

                with LocalTimeoutMockServer(handler) as srv:
                    client = OpenAICompatibleClient(secret, model="mock-err", endpoint=srv.base_url, timeout=1.5)
                    with self.assertRaises(BoardGuardError) as ctx:
                        client.chat_completions([{"role": "user", "content": "hi"}], tools=None)

                self.assertEqual(ctx.exception.code, expected_code)
                self.assertNotEqual(ctx.exception.code, "MODEL_TIMEOUT")
                self.assertEqual(ctx.exception.details.get("http_status"), status_code)
                _assert_no_secret(self, ctx.exception.message, secret, context_label=f"HTTP {status_code}")

        # 补充对抗回归：HTTP 500 错误体慢速滴漏时，不得绕过总 deadline 长时间阻塞，且仍按原状态码归类为 MODEL_SERVICE_ERROR。
        slow_err_body = (b'{"error":{"message":"' + (b"E" * 100) + b'"}}')

        def trickle_500_handler(_idx, h, _body, _auth, _stop_event):
            h.write_trickle_content_length(slow_err_body, chunk_size=4, interval=0.05, status_code=500)

        with self.subTest(http_status="500_slow_trickle_body"):
            with LocalTimeoutMockServer(trickle_500_handler) as srv:
                client = OpenAICompatibleClient(secret, model="mock-500-trickle", endpoint=srv.base_url, timeout=0.3)
                t0 = time.monotonic()
                with self.assertRaises(BoardGuardError) as ctx_500:
                    client.chat_completions([{"role": "user", "content": "hi"}], tools=None)
                elapsed = time.monotonic() - t0
            self.assertEqual(ctx_500.exception.code, "MODEL_SERVICE_ERROR")
            self.assertEqual(ctx_500.exception.details.get("http_status"), 500)
            self.assertLess(elapsed, 1.0, msg=f"HTTP 500 慢滴漏体未受总 deadline 限制 ({elapsed:.3f}s)")
            _assert_no_secret(self, ctx_500.exception.message, secret, context_label="HTTP 500 trickle")

    def test_07_invalid_json_classified_as_response_invalid(self):
        """场景 7：无效 JSON（MODEL_RESPONSE_INVALID），绝不与 MODEL_TIMEOUT / MODEL_NETWORK_ERROR 混淆。"""
        bad_bodies = (
            ("malformed_braces", b"{not valid json", "application/json"),
            ("html_gateway_page", b"<html><body>Bad Gateway</body></html>", "text/html"),
            ("plain_text", b"plain non-json text", "text/plain"),
        )
        for label, raw, content_type in bad_bodies:
            with self.subTest(case=label):
                def handler(_idx, h, _body, _auth, _stop_event, _raw=raw, _ct=content_type):
                    h.write_raw(200, _raw, content_type=_ct)

                with LocalTimeoutMockServer(handler) as srv:
                    client = OpenAICompatibleClient("sk-bad-json", model="mock-bad-json", endpoint=srv.base_url, timeout=1.5)
                    with self.assertRaises(BoardGuardError) as ctx:
                        client.chat_completions([{"role": "user", "content": "hi"}], tools=None)

                self.assertEqual(ctx.exception.code, "MODEL_RESPONSE_INVALID")
                self.assertNotEqual(ctx.exception.code, "MODEL_TIMEOUT")


class ModelTimeoutMultiRoundAndDesktopTests(unittest.TestCase):
    """覆盖场景 8~12：第 2/3/4 轮（含自动纠正后）超时、超时后恢复重试、桌面端迟到响应序号防覆盖。"""

    def test_08_second_round_timeout_zero_plan_and_project_preserved(self):
        """场景 8：第二轮工具调用请求超时 -> MODEL_TIMEOUT，零计划、零写入、5 文件原件指纹不变。"""
        def handler(req_idx, h, body, _auth, stop_event):
            if req_idx == 1:
                if stop_event.wait(0.02):
                    return
                h.write_json(200, _build_standard_append_round_payload(1, body))
                return
            # 第 2 轮请求超时挂起。
            h.hang_without_headers(max_wait=2.0)

        with TemporaryDirectory(prefix="BG-Timeout-08-") as tmp, LocalTimeoutMockServer(handler) as srv:
            tmp_dir = Path(tmp)
            project = _create_five_file_project(tmp_dir / "proj")
            hashes_before = compute_manifest(project)
            task_dir = tmp_dir / "task"

            with ExitStack() as stack:
                write_mocks = _enter_write_blockers(stack)
                with self.assertRaises(BoardGuardError) as ctx:
                    run_desktop_planning(
                        project_input=project / "demo.eprj3",
                        user_task="只在原理图 R2 的现有说明末尾追加 [第二轮超时]，其余保持原样。",
                        model_config={"provider": MODEL_PROVIDER_CUSTOM, "endpoint": srv.base_url, "model": "mock-r2-timeout"},
                        api_key="sk-r2-timeout",
                        timeout=0.25,
                        task_dir=task_dir,
                        use_eda_probe=False,
                    )

            self.assertEqual(ctx.exception.code, "MODEL_TIMEOUT")
            self.assertEqual(len(srv.requests), 2, msg="超时后不得静默自动重试")
            self.assertTrue((task_dir / "01_find_component.json").is_file())
            self.assertFalse((task_dir / "02_get_attribute.json").exists())
            self.assertFalse((task_dir / "03_plan.json").exists())
            self.assertFalse((task_dir / "04_confirmation.json").exists())
            self.assertFalse((task_dir / "05_execution.json").exists())

            summary = json.loads((task_dir / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["status"], "FAILED")
            self.assertEqual(summary["stop_reason"], "MODEL_TIMEOUT")
            self.assertIsNone(summary["plan"])
            self.assertEqual(summary["round_count"], 1)
            self.assertTrue(summary["original_preserved"])
            self.assertEqual(compute_manifest(project), hashes_before)
            for m in write_mocks.values():
                self.assertEqual(m.call_count, 0)

    def test_09_third_round_timeout_after_get_attribute_zero_plan_and_preserved(self):
        """场景 9：已完成 find_component 与 get_attribute 后，第 3 轮提议前超时 -> MODEL_TIMEOUT，零计划、零写入、原件不变。"""
        def handler(req_idx, h, body, _auth, stop_event):
            if req_idx in (1, 2):
                if stop_event.wait(0.02):
                    return
                h.write_json(200, _build_standard_append_round_payload(req_idx, body))
                return
            # 第 3 轮请求超时。
            h.hang_without_headers(max_wait=2.0)

        with TemporaryDirectory(prefix="BG-Timeout-09-") as tmp, LocalTimeoutMockServer(handler) as srv:
            tmp_dir = Path(tmp)
            project = _create_five_file_project(tmp_dir / "proj")
            hashes_before = compute_manifest(project)
            task_dir = tmp_dir / "task"

            with ExitStack() as stack:
                write_mocks = _enter_write_blockers(stack)
                with self.assertRaises(BoardGuardError) as ctx:
                    run_desktop_planning(
                        project_input=project / "demo.eprj3",
                        user_task="只在原理图 R2 的现有说明末尾追加 [第三轮超时]，其余保持原样。",
                        model_config={"provider": MODEL_PROVIDER_CUSTOM, "endpoint": srv.base_url, "model": "mock-r3-timeout"},
                        api_key="sk-r3-timeout",
                        timeout=0.25,
                        task_dir=task_dir,
                        use_eda_probe=False,
                    )

            self.assertEqual(ctx.exception.code, "MODEL_TIMEOUT")
            self.assertEqual(len(srv.requests), 3, msg="第 3 轮超时后不得重试")
            self.assertTrue((task_dir / "01_find_component.json").is_file())
            self.assertTrue((task_dir / "02_get_attribute.json").is_file())
            self.assertFalse((task_dir / "03_plan.json").exists())
            self.assertFalse((task_dir / "04_confirmation.json").exists())
            self.assertFalse((task_dir / "05_execution.json").exists())

            summary = json.loads((task_dir / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["status"], "FAILED")
            self.assertEqual(summary["stop_reason"], "MODEL_TIMEOUT")
            self.assertIsNone(summary["plan"])
            self.assertEqual(summary["round_count"], 2)
            self.assertTrue(summary["original_preserved"])
            self.assertEqual(compute_manifest(project), hashes_before)
            for m in write_mocks.values():
                self.assertEqual(m.call_count, 0)

    def test_10_fourth_round_timeout_after_auto_correction_records_followup_timeout(self):
        """场景 10：自动纠正（1 次只读提醒）后第 4 轮请求超时 -> 记录 correction_triggered=True 且 followup_outcome='ERROR:MODEL_TIMEOUT'。"""
        premature_text = (
            "已确认 R2 当前说明内容，拟定**修改计划（等待你确认后再执行）**：\n"
            "仅在 R2 的 Description 末尾追加 ` [纠正后第4轮超时]`。\n"
            "请回复确认，我再提交这段追加内容。"
        )

        def handler(req_idx, h, body, _auth, stop_event):
            if req_idx in (1, 2):
                if stop_event.wait(0.02):
                    return
                h.write_json(200, _build_standard_append_round_payload(req_idx, body))
                return
            if req_idx == 3:
                if stop_event.wait(0.02):
                    return
                req_model = (body or {}).get("model") or "mock-r4-timeout"
                h.write_json(200, _chat_text_payload(req_model, content=premature_text, response_id="chatcmpl-premature-r3"))
                return
            # 第 4 轮（收到只读纠正提醒后的跟进请求）超时。
            h.hang_without_headers(max_wait=2.0)

        with TemporaryDirectory(prefix="BG-Timeout-10-") as tmp, LocalTimeoutMockServer(handler) as srv:
            tmp_dir = Path(tmp)
            project = _create_five_file_project(tmp_dir / "proj")
            hashes_before = compute_manifest(project)
            task_dir = tmp_dir / "task"

            with ExitStack() as stack:
                write_mocks = _enter_write_blockers(stack)
                with self.assertRaises(BoardGuardError) as ctx:
                    run_desktop_planning(
                        project_input=project / "demo.eprj3",
                        user_task=(
                            "只在原理图 R2 的现有说明末尾追加 ` [纠正后第4轮超时]`，"
                            "其余保持原样。请先展示修改计划，等待我确认后再执行。"
                        ),
                        model_config={"provider": MODEL_PROVIDER_CUSTOM, "endpoint": srv.base_url, "model": "mock-r4-timeout"},
                        api_key="sk-r4-timeout",
                        timeout=0.25,
                        task_dir=task_dir,
                        use_eda_probe=False,
                    )

            self.assertEqual(ctx.exception.code, "MODEL_TIMEOUT")
            self.assertEqual(len(srv.requests), 4, msg="纠正后第 4 轮超时必须立刻停止，严禁无限重试")
            self.assertTrue((task_dir / "01_find_component.json").is_file())
            self.assertTrue((task_dir / "02_get_attribute.json").is_file())
            self.assertFalse((task_dir / "03_plan.json").exists())
            self.assertFalse((task_dir / "05_execution.json").exists())

            summary = json.loads((task_dir / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
            exchange = json.loads((task_dir / "03_model_exchange.json").read_text(encoding="utf-8"))
            for doc_name, doc in (("summary", summary), ("exchange", exchange)):
                corr = doc["planning_correction"]
                self.assertTrue(corr["triggered"], msg=f"{doc_name} 应记录自动纠正已触发")
                self.assertEqual(corr["count"], 1, msg=f"{doc_name} 纠正次数应严格为 1")
                self.assertEqual(corr["correction_round"], 3)
                self.assertEqual(corr["followup_outcome"], "ERROR:MODEL_TIMEOUT")
                self.assertFalse(corr["plan_generated"])
            self.assertEqual(summary["status"], "FAILED")
            self.assertEqual(summary["stop_reason"], "MODEL_TIMEOUT")
            self.assertIsNone(summary["plan"])
            self.assertTrue(summary["original_preserved"])
            self.assertEqual(compute_manifest(project), hashes_before)
            for m in write_mocks.values():
                self.assertEqual(m.call_count, 0)

    def test_11_desktop_recovers_cleanly_after_timeout_and_succeeds_on_new_task(self):
        """场景 11：超时后重新发起新任务 -> 桌面端与规划器状态干净恢复，新任务正常生成待确认计划。"""
        server_state = {"mode": "timeout"}
        suffix = " [超时恢复后成功]"

        def handler(req_idx, h, body, _auth, stop_event):
            if server_state["mode"] == "timeout":
                h.hang_without_headers(max_wait=2.0)
                return
            if stop_event.wait(0.03):
                return
            h.write_json(200, _build_standard_append_round_payload(req_idx, body, designator="R2", suffix=suffix))

        with TemporaryDirectory(prefix="BG-Timeout-11-") as tmp, LocalTimeoutMockServer(handler) as srv:
            tmp_dir = Path(tmp)
            project = _create_five_file_project(tmp_dir / "proj")
            hashes_before = compute_manifest(project)
            task1_dir = tmp_dir / "task-1-timeout"
            task2_dir = tmp_dir / "task-2-success"
            run_counter = {"n": 0}
            cred_backing = {}

            def _local_planner(**kwargs):
                run_counter["n"] += 1
                target_dir = task1_dir if run_counter["n"] == 1 else task2_dir
                kwargs["timeout"] = 0.25 if run_counter["n"] == 1 else 0.9
                return run_desktop_planning(task_dir=target_dir, use_eda_probe=False, **kwargs)

            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(
                    root,
                    initial_project=str(project / "demo.eprj3"),
                    initial_task=f"只在原理图 R2 的现有说明末尾追加{suffix}，其余保持原样。",
                    planner_fn=_local_planner,
                    env={},
                    settings_store=InMemoryModelSettingsStore(),
                    credential_store_factory=lambda target: InMemoryCredentialStore(target, cred_backing),
                )
                app.model_provider_var.set(MODEL_PROVIDER_CUSTOM)
                app.custom_endpoint_var.set(srv.base_url)
                app.custom_model_var.set("mock-recover-model")
                app.api_key_var.set("sk-recover-secret")
                root.update()

                # 任务 1：触发超时
                self.assertTrue(app.start_planning())
                _wait_until(root, lambda: not app._running)

                self.assertEqual(app.stage_badge_var.get(), "执行失败")
                self.assertIn("MODEL_TIMEOUT", app.progress_detail_var.get())
                self.assertIsNone(app._pending_plan)
                self.assertIsNone(app._plan_input_signature)
                self.assertEqual(str(app.confirm_btn.cget("state")), "disabled")
                self.assertEqual(str(app.generate_btn.cget("state")), "normal")
                self.assertEqual(str(app.test_connection_btn.cget("state")), "normal")
                self.assertFalse((task1_dir / "03_plan.json").exists())
                _assert_no_secret(self, app.progress_detail_var.get(), "sk-recover-secret", context_label="UI timeout progress")

                # 任务 2：切换服务端为正常响应后立即在同一窗口重新发起规划
                server_state["mode"] = "ok"
                srv.reset_counter()
                self.assertTrue(app.start_planning())
                _wait_until(root, lambda: not app._running)

                self.assertEqual(app.stage_badge_var.get(), "等待确认")
                self.assertEqual(app.plan_status_var.get(), "等待确认")
                self.assertIsNotNone(app._pending_plan)
                self.assertEqual(app._pending_plan["task_dir"], str(task2_dir))
                self.assertEqual(app._current_task_dir, str(task2_dir))
                self.assertEqual(str(app.confirm_btn.cget("state")), "normal")
                self.assertIn(suffix, app.new_value_text.get("1.0", tk.END))
                self.assertTrue((task2_dir / "03_plan.json").is_file())
                self.assertEqual(compute_manifest(project), hashes_before)
            finally:
                root.destroy()

    def test_12_desktop_discards_stale_late_responses_without_overwriting_new_task(self):
        """场景 12：旧响应晚到 -> 旧任务迟到的 plan_done/plan_error/progress/connection_test_done 被丢弃，绝不覆盖新任务结果。"""
        with TemporaryDirectory(prefix="BG-Timeout-12-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_five_file_project(tmp_dir / "proj")
            hashes_before = compute_manifest(project)
            task1_dir = tmp_dir / "task-1"
            task2_dir = tmp_dir / "task-2"

            # 预先用真实本机 HTTP 服务分别生成合法的 task1 与 task2 摘要对象用于对比验证。
            def _make_real_summary(tdir, suffix_text):
                def _h(req_idx, h, body, _auth, _stop):
                    h.write_json(200, _build_standard_append_round_payload(req_idx, body, designator="R2", suffix=suffix_text))

                with LocalTimeoutMockServer(_h) as srv:
                    return run_desktop_planning(
                        project_input=project / "demo.eprj3",
                        user_task=f"只在原理图 R2 的现有说明末尾追加{suffix_text}，其余保持原样。",
                        model_config={"provider": MODEL_PROVIDER_CUSTOM, "endpoint": srv.base_url, "model": "mock-seq-model"},
                        api_key="sk-seq-test",
                        timeout=0.8,
                        task_dir=tdir,
                        use_eda_probe=False,
                    )

            stale_summary_1 = _make_real_summary(task1_dir, " [旧任务1迟到计划]")
            fresh_summary_2 = _make_real_summary(task2_dir, " [任务2新计划]")

            captured_progress_cb_1 = {"fn": None}
            task2_started = threading.Event()
            task2_allow_finish = threading.Event()
            call_no = {"n": 0}
            cred_backing = {}

            def _controlled_planner(**kwargs):
                call_no["n"] += 1
                if call_no["n"] == 1:
                    captured_progress_cb_1["fn"] = kwargs["on_progress"]
                    raise BoardGuardError("MODEL_TIMEOUT", "任务 1 模拟超时（超过 0.25 秒）", details={"task_dir": str(task1_dir)})
                task2_started.set()
                kwargs["on_progress"]("connecting_model", "任务 2 正常执行中...")
                task2_allow_finish.wait(timeout=3.0)
                return fresh_summary_2

            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(
                    root,
                    initial_project=str(project / "demo.eprj3"),
                    initial_task="只在原理图 R2 的现有说明末尾追加 [任务2新计划]，其余保持原样。",
                    planner_fn=_controlled_planner,
                    env={},
                    settings_store=InMemoryModelSettingsStore(),
                    credential_store_factory=lambda target: InMemoryCredentialStore(target, cred_backing),
                )
                app.api_key_var.set("sk-seq-test")
                root.update()

                # 启动并完成任务 1（超时失败），记录任务 1 序号
                self.assertTrue(app.start_planning())
                seq1 = app._active_plan_seq
                _wait_until(root, lambda: not app._running)
                self.assertIn("MODEL_TIMEOUT", app.progress_detail_var.get())
                self.assertIsNotNone(captured_progress_cb_1["fn"])

                # 启动任务 2（阻塞在执行中），记录任务 2 序号
                self.assertTrue(app.start_planning())
                seq2 = app._active_plan_seq
                self.assertGreater(seq2, seq1)
                self.assertTrue(task2_started.wait(timeout=3.0))
                root.update()

                ignored_before = app._ignored_stale_events

                # 阶段 A：任务 2 运行期间，任务 1 的真实 on_progress 回调以及迟到 plan_done / plan_error 到达。
                captured_progress_cb_1["fn"]("connecting_model", "旧任务1运行中迟到进度")
                app._events.put(("plan_done", stale_summary_1, seq1))
                app._events.put(("plan_error", "MODEL_TIMEOUT", "旧任务1运行中迟到错误", str(task1_dir), seq1))
                _wait_until(root, lambda: app._events.empty())

                # 必须全部丢弃，且任务 2 仍在运行、未被任务 1 强行结束或覆盖状态。
                self.assertEqual(app._ignored_stale_events, ignored_before + 3)
                self.assertTrue(app._running)
                self.assertNotIn("旧任务1", app.progress_detail_var.get())
                self.assertIsNone(app._pending_plan)

                # 放行任务 2 正常完成
                task2_allow_finish.set()
                _wait_until(root, lambda: not app._running)
                self.assertEqual(app.stage_badge_var.get(), "等待确认")
                self.assertEqual(app.plan_status_var.get(), "等待确认")
                self.assertIsNotNone(app._pending_plan)
                expected_plan2_sha = fresh_summary_2["plan"]["plan_sha256"]
                self.assertEqual(app._pending_plan["plan_sha256"], expected_plan2_sha)
                self.assertEqual(app._pending_plan["task_dir"], str(task2_dir))

                # 阶段 B：任务 2 完成后，旧任务 1 再次迟到发送 progress / plan_done / plan_error，以及重复的 seq2 plan_error。
                ignored_after_phase_a = app._ignored_stale_events
                captured_progress_cb_1["fn"]("failed", "旧任务1完成后迟到进度")
                app._events.put(("plan_done", stale_summary_1, seq1))
                app._events.put(("plan_error", "MODEL_TIMEOUT", "旧任务1完成后迟到错误", str(task1_dir), seq1))
                app._events.put(("plan_error", "MODEL_TIMEOUT", "任务2重复结束迟到错误", str(task2_dir), seq2))
                _wait_until(root, lambda: app._events.empty())

                self.assertEqual(app._ignored_stale_events, ignored_after_phase_a + 4)
                # 核验任务 2 的计划、证据目录、状态、按钮与正文纹丝不动。
                self.assertEqual(app._pending_plan["task_dir"], str(task2_dir))
                self.assertEqual(app._pending_plan["plan_sha256"], expected_plan2_sha)
                self.assertEqual(app._current_task_dir, str(task2_dir))
                self.assertEqual(app.evidence_dir_var.get(), str(task2_dir))
                self.assertEqual(app.stage_badge_var.get(), "等待确认")
                self.assertEqual(app.plan_status_var.get(), "等待确认")
                self.assertEqual(str(app.confirm_btn.cget("state")), "normal")
                self.assertIn("[任务2新计划]", app.new_value_text.get("1.0", tk.END))
                self.assertNotIn("旧任务1", app.new_value_text.get("1.0", tk.END))
                self.assertNotIn("旧任务1", app.progress_detail_var.get())

                # 阶段 C：连接测试迟到事件（connection_test_done）同样按序号丢弃，不覆盖最新测试结果。
                with mock.patch("boardguard.desktop.app.DeepSeekClient") as mock_ds:
                    self.assertTrue(app.start_connection_test())
                    conn_seq1 = app._active_conn_test_seq
                    _wait_until(root, lambda: not app._connection_testing)

                    self.assertTrue(app.start_connection_test())
                    conn_seq2 = app._active_conn_test_seq
                    self.assertGreater(conn_seq2, conn_seq1)
                    _wait_until(root, lambda: not app._connection_testing)
                    self.assertEqual(mock_ds.return_value.test_connection.call_count, 2)

                latest_feedback = app._model_feedback
                self.assertIn("连接成功", latest_feedback)
                ignored_before_conn = app._ignored_stale_events
                app._events.put(("connection_test_done", "旧连接测试迟到超时错误", conn_seq1))
                _wait_until(root, lambda: app._events.empty())

                self.assertEqual(app._ignored_stale_events, ignored_before_conn + 1)
                self.assertEqual(app._model_feedback, latest_feedback)
                self.assertNotIn("旧连接测试迟到超时错误", app.model_status_var.get())

                # 阶段 D：拉取模型列表迟到事件（model_discovery_done）同样按序号丢弃。
                app.model_provider_var.set(MODEL_PROVIDER_CUSTOM)
                app.custom_endpoint_var.set("http://127.0.0.1:9999/v1")
                app.api_key_var.set("sk-seq-discovery")
                root.update()
                with mock.patch("boardguard.desktop.app.list_openai_models", side_effect=[["m-old"], ["m-new"]]):
                    self.assertTrue(app.start_model_discovery())
                    fetch_seq1 = app._active_model_fetch_seq
                    _wait_until(root, lambda: not app._fetching_models)
                    self.assertTrue(app.start_model_discovery())
                    fetch_seq2 = app._active_model_fetch_seq
                    self.assertGreater(fetch_seq2, fetch_seq1)
                    _wait_until(root, lambda: not app._fetching_models)

                self.assertEqual(tuple(app.custom_model_entry["values"]), ("m-new",))
                ignored_before_fetch = app._ignored_stale_events
                app._events.put(
                    (
                        "model_discovery_done",
                        "http://127.0.0.1:9999/v1/chat/completions",
                        ["m-stale-overwrite"],
                        "旧模型列表迟到结果",
                        fetch_seq1,
                    )
                )
                _wait_until(root, lambda: app._events.empty())
                self.assertEqual(app._ignored_stale_events, ignored_before_fetch + 1)
                self.assertEqual(tuple(app.custom_model_entry["values"]), ("m-new",))
                self.assertNotIn("旧模型列表迟到结果", app.model_status_var.get())
                self.assertEqual(compute_manifest(project), hashes_before)
            finally:
                root.destroy()


class ModelTimeoutAdaptersConfigAndSecurityTests(unittest.TestCase):
    """覆盖场景 13~16：双适配器超时分离、边界与非法值校验、旧配置兼容、凭据脱敏与 5 文件原件保护。"""

    def test_13_both_adapters_separate_connection_and_planning_timeouts_no_model_switch(self):
        """场景 13：DeepSeekClient 与 OpenAICompatibleClient 均验证连接测试超时与规划超时分离，且不自动切换模型。"""
        # 1) 验证统一常量导出与默认值契约。
        self.assertEqual(SHORT_TIMEOUT_BASELINE_SECONDS, 30.0)
        self.assertEqual(DEFAULT_PLANNING_TIMEOUT_SECONDS, 90.0)
        self.assertEqual(DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS, 30.0)
        self.assertEqual(DEFAULT_TIMEOUT_SECONDS, 90.0)
        self.assertEqual(MIN_TIMEOUT_SECONDS, 5.0)
        self.assertEqual(MAX_TIMEOUT_SECONDS, 300.0)
        self.assertEqual(MIN_RUNTIME_TIMEOUT_SECONDS, 0.05)

        for export_name in (
            "SHORT_TIMEOUT_BASELINE_SECONDS",
            "DEFAULT_PLANNING_TIMEOUT_SECONDS",
            "DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS",
            "DEFAULT_TIMEOUT_SECONDS",
            "MIN_TIMEOUT_SECONDS",
            "MAX_TIMEOUT_SECONDS",
            "MIN_RUNTIME_TIMEOUT_SECONDS",
            "validate_timeout_seconds",
        ):
            self.assertTrue(hasattr(adapters_pkg, export_name), msg=f"boardguard.adapters 缺少导出 {export_name}")

        ds_default = DeepSeekClient("sk-ds-default")
        self.assertEqual(ds_default.timeout, 90.0)
        self.assertEqual(ds_default.connection_timeout, 30.0)
        self.assertEqual(ds_default.model, DEEPSEEK_MODEL)

        oa_default = OpenAICompatibleClient("sk-oa-default", model="strict-custom-model", endpoint="http://127.0.0.1:9999/v1")
        self.assertEqual(oa_default.timeout, 90.0)
        self.assertEqual(oa_default.connection_timeout, 30.0)
        self.assertEqual(oa_default.model, "strict-custom-model")

        # 短 timeout 且未传 connection_timeout 时，connection_timeout 自动取 min(timeout, 30.0)。
        self.assertAlmostEqual(DeepSeekClient("sk-ds-short", timeout=0.5).connection_timeout, 0.5)
        self.assertAlmostEqual(
            OpenAICompatibleClient("sk-oa-short", model="m", endpoint="http://127.0.0.1:9999/v1", timeout=0.5).connection_timeout,
            0.5,
        )

        # 2) 真实本机 HTTP 服务延迟 0.42s：连接测试超时设 0.2s 应超时，正式规划/对话超时设 0.9s 应成功，且绝不切换模型。
        def post_handler(_idx, h, body, _auth, stop_event):
            if stop_event.wait(0.42):
                return
            req_model = (body or {}).get("model") or "unexpected"
            h.write_json(200, _chat_text_payload(req_model, content="OK"))

        def get_handler(h, _auth, stop_event):
            if stop_event.wait(0.42):
                return
            h.write_json(200, {"object": "list", "data": [{"id": "strict-custom-model"}]})

        with LocalTimeoutMockServer(post_handler, get_handler=get_handler) as srv:
            ds_client = DeepSeekClient("sk-ds-sep", endpoint=srv.full_url, timeout=0.9, connection_timeout=0.2)
            oa_client = OpenAICompatibleClient(
                "sk-oa-sep",
                model="strict-custom-model",
                endpoint=srv.base_url,
                timeout=0.9,
                connection_timeout=0.2,
            )

            for label, client, expected_model in (
                ("DeepSeekClient", ds_client, DEEPSEEK_MODEL),
                ("OpenAICompatibleClient", oa_client, "strict-custom-model"),
            ):
                with self.subTest(adapter=label):
                    before_count = len(srv.requests)
                    # 连接测试走 connection_timeout=0.2s -> 超时，且仅发送 1 次请求不切模型。
                    with self.assertRaises(BoardGuardError) as ctx:
                        client.test_connection()
                    self.assertEqual(ctx.exception.code, "MODEL_TIMEOUT")
                    self.assertAlmostEqual(ctx.exception.details["timeout_seconds"], 0.2)
                    self.assertEqual(len(srv.requests), before_count + 1)
                    self.assertEqual(srv.requests[-1]["body"]["model"], expected_model)

                    # 正式对话走 planning timeout=0.9s -> 成功，模型名保持一致。
                    res = client.chat_completions([{"role": "user", "content": "ping"}], tools=None)
                    self.assertEqual(res["request_model"], expected_model)
                    self.assertEqual(res["response_model"], expected_model)
                    self.assertEqual(res["message"]["content"], "OK")
                    self.assertEqual(srv.requests[-1]["body"]["model"], expected_model)

            # list_openai_models 支持独立短超时（0.2s 超时、0.9s 成功）。
            with self.assertRaises(BoardGuardError) as ctx_list:
                list_openai_models(srv.base_url, "sk-oa-sep", timeout=0.2)
            self.assertEqual(ctx_list.exception.code, "MODEL_TIMEOUT")
            self.assertEqual(list_openai_models(srv.base_url, "sk-oa-sep", timeout=0.9), ["strict-custom-model"])

        # 3) 验证桌面端从设置持久化正确透传自定义 planning_timeout_seconds 与 connection_test_timeout_seconds。
        with TemporaryDirectory(prefix="BG-Timeout-13-Desktop-") as tmp:
            settings_store = ModelSettingsStore(Path(tmp) / "model_settings.json")
            settings_store.save(
                {
                    "settings_version": 1,
                    "provider": MODEL_PROVIDER_DEEPSEEK,
                    "custom_endpoint": "",
                    "custom_model": "",
                    "planning_timeout_seconds": 120.0,
                    "connection_test_timeout_seconds": 15.0,
                }
            )
            seen_model_configs = []

            def _capture_planner(**kwargs):
                seen_model_configs.append(dict(kwargs.get("model_config") or {}))
                return {"status": "NEEDS_CLARIFICATION", "clarification": "ok"}

            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(
                    root,
                    initial_project="demo.eprj3",
                    initial_task="查询 R2",
                    env={},
                    settings_store=settings_store,
                    credential_store_factory=lambda target: InMemoryCredentialStore(target, {}),
                    planner_fn=_capture_planner,
                )
                app.api_key_var.set("sk-desktop-timeout-prop")
                root.update()

                with mock.patch("boardguard.desktop.app.DeepSeekClient") as mock_ds:
                    self.assertTrue(app.start_connection_test())
                    _wait_until(root, lambda: not app._connection_testing)
                    mock_ds.assert_called_once_with("sk-desktop-timeout-prop", connection_timeout=15.0)

                self.assertTrue(app.start_planning())
                _wait_until(root, lambda: not app._running)
                self.assertEqual(len(seen_model_configs), 1)
                self.assertEqual(seen_model_configs[0]["planning_timeout_seconds"], 120.0)
            finally:
                root.destroy()

    def test_14_invalid_timeout_values_and_boundaries(self):
        """场景 14：不合法配置与边界值（0、负数、4.9、300.1、bool、NaN、Inf、字符串、空值）全面校验。"""
        # 合法边界
        self.assertEqual(validate_timeout_seconds(5), 5.0)
        self.assertEqual(validate_timeout_seconds(5.0), 5.0)
        self.assertEqual(validate_timeout_seconds(90), 90.0)
        self.assertEqual(validate_timeout_seconds(300), 300.0)
        self.assertEqual(validate_timeout_seconds(300.0), 300.0)
        self.assertEqual(validate_timeout_seconds(None, default=90.0), 90.0)
        self.assertEqual(
            validate_timeout_seconds(0.05, min_seconds=MIN_RUNTIME_TIMEOUT_SECONDS, max_seconds=MAX_TIMEOUT_SECONDS),
            0.05,
        )

        # validate_timeout_seconds 拒绝所有非法值与越界值
        invalid_config_values = (
            0,
            0.0,
            -1,
            -0.05,
            4.9,
            300.1,
            301,
            True,
            False,
            float("nan"),
            float("inf"),
            float("-inf"),
            10**400,
            -(10**400),
            "abc",
            "60",
            "90s",
            "",
            "   ",
            None,
            [],
            {},
        )
        for bad in invalid_config_values:
            with self.subTest(validate_bad=repr(bad)):
                with self.assertRaises(BoardGuardError) as ctx:
                    validate_timeout_seconds(bad)
                self.assertEqual(ctx.exception.code, "INVALID_TIMEOUT")

        # 运行时最小边界 0.049 也必须被拒绝
        with self.assertRaises(BoardGuardError) as ctx_min:
            validate_timeout_seconds(0.049, min_seconds=MIN_RUNTIME_TIMEOUT_SECONDS)
        self.assertEqual(ctx_min.exception.code, "INVALID_TIMEOUT")

        # 客户端构造（OpenAICompatibleClient & DeepSeekClient）与单次覆盖、list_openai_models 均拒绝非法值
        invalid_runtime_values = (
            0,
            -1,
            0.01,
            300.1,
            True,
            False,
            float("nan"),
            float("inf"),
            float("-inf"),
            "invalid",
            "",
        )
        for bad in invalid_runtime_values:
            with self.subTest(client_bad=repr(bad)):
                with self.assertRaises(BoardGuardError) as c1:
                    OpenAICompatibleClient("sk-x", model="m", endpoint="http://127.0.0.1:9999/v1", timeout=bad)
                self.assertEqual(c1.exception.code, "INVALID_TIMEOUT")

                with self.assertRaises(BoardGuardError) as c2:
                    OpenAICompatibleClient("sk-x", model="m", endpoint="http://127.0.0.1:9999/v1", connection_timeout=bad)
                self.assertEqual(c2.exception.code, "INVALID_TIMEOUT")

                with self.assertRaises(BoardGuardError) as c3:
                    DeepSeekClient("sk-x", timeout=bad)
                self.assertEqual(c3.exception.code, "INVALID_TIMEOUT")

                with self.assertRaises(BoardGuardError) as c4:
                    DeepSeekClient("sk-x", connection_timeout=bad)
                self.assertEqual(c4.exception.code, "INVALID_TIMEOUT")

                with self.assertRaises(BoardGuardError) as c5:
                    list_openai_models("http://127.0.0.1:9999/v1", "sk-x", timeout=bad)
                self.assertEqual(c5.exception.code, "INVALID_TIMEOUT")

        valid_client = OpenAICompatibleClient("sk-x", model="m", endpoint="http://127.0.0.1:9999/v1", timeout=10.0)
        with self.assertRaises(BoardGuardError) as c_override:
            valid_client.chat_completions([{"role": "user", "content": "hi"}], tools=None, timeout=-5)
        self.assertEqual(c_override.exception.code, "INVALID_TIMEOUT")

        # ModelSettingsStore.save() 严格校验并保护原磁盘文件不被破坏
        with TemporaryDirectory(prefix="BG-Timeout-14-") as tmp:
            settings_path = Path(tmp) / "model_settings.json"
            store = ModelSettingsStore(settings_path)
            saved_ok = store.save(
                {
                    "settings_version": 1,
                    "provider": MODEL_PROVIDER_DEEPSEEK,
                    "custom_endpoint": "",
                    "custom_model": "",
                    "planning_timeout_seconds": 120.0,
                    "connection_test_timeout_seconds": 25.0,
                }
            )
            self.assertEqual(saved_ok["planning_timeout_seconds"], 120.0)
            self.assertEqual(saved_ok["connection_test_timeout_seconds"], 25.0)
            disk_snapshot = settings_path.read_text(encoding="utf-8")

            for field in ("planning_timeout_seconds", "connection_test_timeout_seconds"):
                for bad in invalid_config_values:
                    with self.subTest(store_field=field, bad=repr(bad)):
                        candidate = dict(saved_ok)
                        candidate[field] = bad
                        with self.assertRaises(BoardGuardError) as ctx_s:
                            store.save(candidate)
                        self.assertEqual(ctx_s.exception.code, "INVALID_TIMEOUT")
                        # 拒绝落盘，磁盘原有配置完好无损。
                        self.assertEqual(settings_path.read_text(encoding="utf-8"), disk_snapshot)

    def test_15_legacy_v1_settings_and_corrupted_timeout_fallback(self):
        """场景 15：旧版无超时字段 v1 model_settings.json 自动补默认；损坏超时字段安全回退默认不崩溃。"""
        with TemporaryDirectory(prefix="BG-Timeout-15-") as tmp:
            tmp_dir = Path(tmp)

            # A. 旧版 v1 配置（无 planning_timeout_seconds / connection_test_timeout_seconds）
            legacy_path = tmp_dir / "legacy_v1.json"
            legacy_path.write_text(
                json.dumps(
                    {
                        "settings_version": 1,
                        "provider": MODEL_PROVIDER_CUSTOM,
                        "custom_endpoint": "https://example.com/v1",
                        "custom_model": "legacy-model-1",
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            legacy_store = ModelSettingsStore(legacy_path)
            loaded = legacy_store.load()
            self.assertEqual(loaded["provider"], MODEL_PROVIDER_CUSTOM)
            self.assertEqual(loaded["custom_endpoint"], "https://example.com/v1")
            self.assertEqual(loaded["custom_model"], "legacy-model-1")
            self.assertEqual(loaded["planning_timeout_seconds"], DEFAULT_PLANNING_TIMEOUT_SECONDS)
            self.assertEqual(loaded["connection_test_timeout_seconds"], DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS)

            defaults = default_model_settings()
            self.assertEqual(defaults["planning_timeout_seconds"], 90.0)
            self.assertEqual(defaults["connection_test_timeout_seconds"], 30.0)

            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(root, env={}, settings_store=legacy_store)
                self.assertEqual(app._persisted_settings["planning_timeout_seconds"], 90.0)
                self.assertEqual(app._persisted_settings["connection_test_timeout_seconds"], 30.0)
            finally:
                root.destroy()

            # B. 含损坏/越界超时字段的配置文件：加载与桌面端启动均安全回退默认值不崩溃
            corrupt_cases = (
                {"planning_timeout_seconds": -5, "connection_test_timeout_seconds": "bad"},
                {"planning_timeout_seconds": True, "connection_test_timeout_seconds": False},
                {"planning_timeout_seconds": 9999, "connection_test_timeout_seconds": 0},
                {"planning_timeout_seconds": None, "connection_test_timeout_seconds": 4.9},
                {"planning_timeout_seconds": "NaN", "connection_test_timeout_seconds": []},
            )
            for idx, corrupt_overrides in enumerate(corrupt_cases, start=1):
                with self.subTest(corrupt_case=idx):
                    corrupt_path = tmp_dir / f"corrupt_{idx}.json"
                    payload = {
                        "settings_version": 1,
                        "provider": MODEL_PROVIDER_CUSTOM,
                        "custom_endpoint": "https://example.com/v1",
                        "custom_model": f"model-{idx}",
                        **corrupt_overrides,
                    }
                    corrupt_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                    corrupt_store = ModelSettingsStore(corrupt_path)
                    recovered = corrupt_store.load()
                    self.assertEqual(recovered["provider"], MODEL_PROVIDER_CUSTOM)
                    self.assertEqual(recovered["custom_model"], f"model-{idx}")
                    self.assertEqual(recovered["planning_timeout_seconds"], DEFAULT_PLANNING_TIMEOUT_SECONDS)
                    self.assertEqual(recovered["connection_test_timeout_seconds"], DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS)

                    root_c = tk.Tk()
                    root_c.withdraw()
                    try:
                        app_c = BoardGuardDesktopApp(root_c, env={}, settings_store=corrupt_store)
                        self.assertEqual(app_c._persisted_settings["planning_timeout_seconds"], 90.0)
                        self.assertEqual(app_c._persisted_settings["connection_test_timeout_seconds"], 30.0)
                    finally:
                        root_c.destroy()

    def test_16_credential_redaction_and_five_file_project_integrity(self):
        """场景 16：凭据与 5 文件工程原件保护（超时/网络/401/500 零密钥残留、5 文件指纹不变、零写入调用）。"""
        secret = "sk-sensitive-998877/XYZ+secret"

        with TemporaryDirectory(prefix="BG-Timeout-16-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_five_file_project(tmp_dir / "proj")
            hashes_before = compute_manifest(project)
            self.assertEqual(len(hashes_before), 5, msg="测试工程必须精确包含 5 个文件以校验全量指纹")

            failure_cases = (
                ("timeout", "MODEL_TIMEOUT"),
                ("network_truncated", "MODEL_NETWORK_ERROR"),
                ("http_401_echo", "MODEL_AUTH_FAILED"),
                ("http_500_echo", "MODEL_SERVICE_ERROR"),
            )

            for case_name, expected_code in failure_cases:
                with self.subTest(case=case_name):
                    task_dir = tmp_dir / f"task-{case_name}"

                    def handler(_idx, h, _body, auth, _stop_event, _case=case_name):
                        token = auth.replace("Bearer ", "")
                        if _case == "timeout":
                            h.hang_without_headers(max_wait=2.0)
                        elif _case == "network_truncated":
                            h.write_truncated_content_length(declared_length=500, partial_bytes=b'{"choices":[')
                        elif _case == "http_401_echo":
                            h.write_json(401, {"error": {"message": f"Invalid key {token} and encoded {quote(token, safe='')}"}})
                        elif _case == "http_500_echo":
                            h.write_raw(500, f"Internal error leaking {token}".encode("utf-8"))

                    with ExitStack() as stack, LocalTimeoutMockServer(handler) as srv:
                        write_mocks = _enter_write_blockers(stack)
                        with self.assertRaises(BoardGuardError) as ctx:
                            run_desktop_planning(
                                project_input=project / "demo.eprj3",
                                user_task="只在原理图 R2 的现有说明末尾追加 [安全核验]，其余保持原样。",
                                model_config={
                                    "provider": MODEL_PROVIDER_CUSTOM,
                                    "endpoint": srv.base_url,
                                    "model": "mock-sec-model",
                                },
                                api_key=secret,
                                timeout=0.25 if case_name == "timeout" else 1.5,
                                task_dir=task_dir,
                                use_eda_probe=False,
                            )

                        self.assertEqual(ctx.exception.code, expected_code)
                        _assert_no_secret(self, ctx.exception.message, secret, context_label=f"{case_name}.message")
                        _assert_no_secret(
                            self,
                            json.dumps(ctx.exception.details, ensure_ascii=False),
                            secret,
                            context_label=f"{case_name}.details",
                        )
                        _assert_no_secret_in_task_dir(self, task_dir, secret)

                        # 确认无计划、无确认、无契约、无写入。
                        self.assertFalse((task_dir / "03_plan.json").exists())
                        self.assertFalse((task_dir / "04_confirmation.json").exists())
                        self.assertFalse((task_dir / "04_contract.json").exists())
                        self.assertFalse((task_dir / "05_execution.json").exists())
                        self.assertFalse((task_dir / "05_candidate_copy").exists())

                        summary = json.loads((task_dir / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
                        self.assertEqual(summary["status"], "FAILED")
                        self.assertEqual(summary["stop_reason"], expected_code)
                        self.assertTrue(summary["original_preserved"])
                        self.assertEqual(len(summary["original_hashes_before"]), 5)
                        self.assertEqual(summary["original_hashes_before"], hashes_before)
                        self.assertEqual(summary["original_hashes_after"], hashes_before)
                        self.assertEqual(compute_manifest(project), hashes_before)

                        for m in write_mocks.values():
                            self.assertEqual(m.call_count, 0)

            # 补充验证：当底层网络异常原因本身包含密钥（如代理/URLError 文本夹带凭据）时也必须脱敏。
            def _leak_urlerror(_req, timeout=None):
                raise URLError(f"proxy error token={secret}")

            leak_client = OpenAICompatibleClient(
                secret,
                model="mock-leak",
                endpoint="http://127.0.0.1:9999/v1",
                timeout=1.0,
                urlopen_fn=_leak_urlerror,
            )
            with self.assertRaises(BoardGuardError) as ctx_net:
                leak_client.chat_completions([{"role": "user", "content": "hi"}], tools=None)
            self.assertEqual(ctx_net.exception.code, "MODEL_NETWORK_ERROR")
            _assert_no_secret(self, ctx_net.exception.message, secret, context_label="URLError.message")


def _start_raw_tcp_timeout_server(handler_fn):
    """启动本机 127.0.0.1 原始 TCP 模拟服务，精确控制慢响应头/逐字节/断连并观测对端 socket 关闭。"""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    port = srv.getsockname()[1]
    stop_event = threading.Event()
    worker_threads = []
    state = {"connections": 0, "peer_closed_events": 0, "lock": threading.Lock()}

    def _accept_loop():
        srv.settimeout(0.1)
        while not stop_event.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with state["lock"]:
                state["connections"] += 1
                conn_idx = state["connections"]
            t = threading.Thread(target=_handle_conn, args=(conn, conn_idx), daemon=True)
            worker_threads.append(t)
            t.start()

    def _handle_conn(conn, conn_idx):
        try:
            conn.settimeout(1.5)
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
            if b"\r\n\r\n" in buf:
                hdr_bytes, body_bytes = buf.split(b"\r\n\r\n", 1)
                content_length = 0
                for line in hdr_bytes.decode("iso-8859-1", errors="replace").split("\r\n")[1:]:
                    if line.lower().startswith("content-length:"):
                        try:
                            content_length = max(0, int(line.split(":", 1)[1].strip()))
                        except ValueError:
                            content_length = 0
                        break
                while len(body_bytes) < content_length:
                    chunk = conn.recv(min(4096, content_length - len(body_bytes)))
                    if not chunk:
                        break
                    body_bytes += chunk
                buf = hdr_bytes + b"\r\n\r\n" + body_bytes
            peer_closed = bool(handler_fn(conn, conn_idx, buf, stop_event))
            if peer_closed:
                with state["lock"]:
                    state["peer_closed_events"] += 1
        except OSError:
            with state["lock"]:
                state["peer_closed_events"] += 1
        finally:
            try:
                conn.close()
            except OSError:
                pass

    accept_thread = threading.Thread(target=_accept_loop, daemon=True)
    accept_thread.start()

    def _shutdown():
        stop_event.set()
        try:
            srv.close()
        except OSError:
            pass
        accept_thread.join(timeout=2.0)
        for wt in worker_threads:
            wt.join(timeout=2.0)

    return port, state, stop_event, _shutdown


class ModelTimeoutRemediationRegressionTests(unittest.TestCase):
    """P1 慢响应头总时长与资源释放、P2 旧客户端审计与用户配置下界一致性正式回归。"""

    def test_17_slow_multiline_and_bytewise_headers_enforced_within_deadline(self):
        """场景 17：8 行慢响应头（0.15s×8=1.2s）与逐字节慢响应头在 0.35s 整体 deadline 内准确超时。"""
        body = json.dumps(_chat_text_payload("mock-slow-hdr", "should-timeout"), ensure_ascii=False).encode("utf-8")

        def slow_8_headers(conn, _idx, _req, stop_ev):
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n")
            for i in range(8):
                if stop_ev.wait(0.15):
                    return False
                try:
                    conn.sendall(f"X-Slow-Pad-{i}: value\r\n".encode("ascii"))
                except OSError:
                    return True
            try:
                conn.sendall(f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii") + body)
            except OSError:
                return True
            return False

        # A. OpenAICompatibleClient 与 DeepSeekClient 均在 0.35s 内截断 8 行慢响应头（不再拖至 1.2s）
        port, state, _stop_ev, shutdown = _start_raw_tcp_timeout_server(slow_8_headers)
        try:
            clients = (
                (
                    "openai_compatible",
                    OpenAICompatibleClient(
                        "sk-slow-hdr-oa",
                        model="mock-slow-hdr",
                        endpoint=f"http://127.0.0.1:{port}/v1",
                        timeout=0.35,
                    ),
                ),
                (
                    "deepseek",
                    DeepSeekClient(
                        "sk-slow-hdr-ds",
                        endpoint=f"http://127.0.0.1:{port}/v1/chat/completions",
                        timeout=0.35,
                    ),
                ),
            )
            for label, client in clients:
                with self.subTest(adapter=label):
                    t0 = time.monotonic()
                    with self.assertRaises(BoardGuardError) as ctx:
                        client.chat_completions([{"role": "user", "content": "hi"}], tools=None)
                    elapsed = time.monotonic() - t0
                    self.assertEqual(ctx.exception.code, "MODEL_TIMEOUT")
                    self.assertAlmostEqual(ctx.exception.details["timeout_seconds"], 0.35)
                    self.assertGreaterEqual(elapsed, 0.25)
                    self.assertLess(elapsed, 0.75, msg=f"{label} 慢响应头耗时 {elapsed:.3f}s 超出预期总时长窗口")
                    _assert_no_secret(self, ctx.exception.message, client._api_key, context_label=f"{label}.hdr")
            # 等服务端发下一行探测客户端已实际关闭底层 socket
            deadline_wait = time.monotonic() + 1.0
            while time.monotonic() < deadline_wait and state["peer_closed_events"] < 2:
                time.sleep(0.05)
            self.assertEqual(state["peer_closed_events"], 2)
        finally:
            shutdown()

        # B. 单行逐字节 Slowloris 响应头（每 0.05s 发 1 字节，总 > 1.5s）在 0.30s 内准确截断
        def slow_bytewise_header(conn, _idx, _req, stop_ev):
            conn.sendall(b"HTTP/1.1 200 OK\r\nX-Drip: ")
            for _ in range(30):
                if stop_ev.wait(0.05):
                    return False
                try:
                    conn.sendall(b"a")
                except OSError:
                    return True
            return False

        port_b, state_b, _stop_b, shutdown_b = _start_raw_tcp_timeout_server(slow_bytewise_header)
        try:
            client_b = OpenAICompatibleClient(
                "sk-byte-hdr",
                model="mock-byte-hdr",
                endpoint=f"http://127.0.0.1:{port_b}/v1",
                timeout=0.30,
            )
            t0 = time.monotonic()
            with self.assertRaises(BoardGuardError) as ctx_b:
                client_b.chat_completions([{"role": "user", "content": "hi"}], tools=None)
            elapsed_b = time.monotonic() - t0
            self.assertEqual(ctx_b.exception.code, "MODEL_TIMEOUT")
            self.assertGreaterEqual(elapsed_b, 0.20)
            self.assertLess(elapsed_b, 0.70)
            deadline_wait = time.monotonic() + 0.8
            while time.monotonic() < deadline_wait and state_b["peer_closed_events"] < 1:
                time.sleep(0.03)
            self.assertGreaterEqual(state_b["peer_closed_events"], 1)
        finally:
            shutdown_b()

        # C. 慢速 500 响应头（状态行已发送但响应头迟迟不结束）在总 deadline 内报 MODEL_TIMEOUT
        def slow_500_headers(conn, _idx, _req, stop_ev):
            conn.sendall(b"HTTP/1.1 500 Internal Server Error\r\n")
            for i in range(8):
                if stop_ev.wait(0.15):
                    return False
                try:
                    conn.sendall(f"X-Err-Pad-{i}: slow\r\n".encode("ascii"))
                except OSError:
                    return True
            return False

        port_c, _state_c, _stop_c, shutdown_c = _start_raw_tcp_timeout_server(slow_500_headers)
        try:
            client_c = OpenAICompatibleClient(
                "sk-500-hdr",
                model="mock-500-hdr",
                endpoint=f"http://127.0.0.1:{port_c}/v1",
                timeout=0.35,
            )
            t0 = time.monotonic()
            with self.assertRaises(BoardGuardError) as ctx_c:
                client_c.chat_completions([{"role": "user", "content": "hi"}], tools=None)
            elapsed_c = time.monotonic() - t0
            self.assertEqual(ctx_c.exception.code, "MODEL_TIMEOUT")
            self.assertLess(elapsed_c, 0.75)
        finally:
            shutdown_c()

    def test_18_consecutive_timeouts_release_sockets_bound_threads_and_desktop_recovers(self):
        """场景 18：连续多次超时后底层 socket 确定性释放、后台线程不持续累积，DNS 超时有界隔离且后续任务正常恢复。"""
        ok_body = json.dumps(_chat_text_payload("mock-consec", "RECOVERED_OK"), ensure_ascii=False).encode("utf-8")

        def alternating_handler(conn, conn_idx, _req, stop_ev):
            if conn_idx <= 6:
                if conn_idx % 2 == 1:
                    # 奇数次：慢响应头
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n")
                    for i in range(8):
                        if stop_ev.wait(0.10):
                            return False
                        try:
                            conn.sendall(f"X-Hdr-{i}: wait\r\n".encode("ascii"))
                        except OSError:
                            return True
                else:
                    # 偶数次：慢响应体滴漏
                    conn.sendall(
                        f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(ok_body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    )
                    for offset in range(0, len(ok_body), 8):
                        if stop_ev.wait(0.08):
                            return False
                        try:
                            conn.sendall(ok_body[offset : offset + 8])
                        except OSError:
                            return True
                return False
            # 第 7 次：正常快速返回
            conn.sendall(
                f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(ok_body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                + ok_body
            )
            return False

        # A. 连续 6 次超时（3 次慢响应头 + 3 次慢响应体）+ 第 7 次快速恢复
        port, state, _stop_ev, shutdown = _start_raw_tcp_timeout_server(alternating_handler)
        try:
            client = OpenAICompatibleClient(
                "sk-consec-tmo",
                model="mock-consec",
                endpoint=f"http://127.0.0.1:{port}/v1",
                timeout=0.22,
            )
            threads_before = threading.active_count()
            for i in range(6):
                t0 = time.monotonic()
                with self.assertRaises(BoardGuardError) as ctx:
                    client.chat_completions([{"role": "user", "content": f"ping-{i}"}], tools=None)
                elapsed = time.monotonic() - t0
                self.assertEqual(ctx.exception.code, "MODEL_TIMEOUT")
                self.assertLess(elapsed, 0.60)

            # 等服务端全部观测到客户端已关闭的底层 socket
            deadline_wait = time.monotonic() + 1.2
            while time.monotonic() < deadline_wait and state["peer_closed_events"] < 6:
                time.sleep(0.04)
            self.assertEqual(state["peer_closed_events"], 6)
            # 确认客户端未额外派生常驻后台线程
            self.assertLessEqual(threading.active_count(), threads_before + 6)

            # 第 7 次立即正常成功
            resp = client.chat_completions([{"role": "user", "content": "recover"}], tools=None)
            self.assertEqual(resp["message"]["content"], "RECOVERED_OK")
        finally:
            shutdown()

        # B. 连续 5 次 DNS 阻塞超时：用户均在 ~0.15s 内收到 MODEL_TIMEOUT、DNS 线程硬上限 <=2、零 TCP 连接发出、迟到结果被丢弃
        dns_release = threading.Event()
        connect_attempts = {"count": 0}
        orig_socket_connect = socket.socket.connect

        def _slow_getaddrinfo(host, port_arg, *args, **kwargs):
            if host == "slow-dns-boundary.invalid":
                dns_release.wait(timeout=1.0)
                return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port_arg))]
            return orig_getaddrinfo(host, port_arg, *args, **kwargs)

        def _spy_connect(self_sock, addr):
            if addr == ("127.0.0.1", 443):
                connect_attempts["count"] += 1
            return orig_socket_connect(self_sock, addr)

        orig_getaddrinfo = socket.getaddrinfo
        stats_before = _get_dns_resolver_stats()
        dns_client = OpenAICompatibleClient(
            "sk-dns-hang",
            model="mock-dns",
            endpoint="https://slow-dns-boundary.invalid/v1",
            timeout=0.15,
        )
        try:
            with mock.patch("socket.getaddrinfo", side_effect=_slow_getaddrinfo), mock.patch.object(
                socket.socket, "connect", new=_spy_connect
            ):
                for _ in range(5):
                    t0 = time.monotonic()
                    with self.assertRaises(BoardGuardError) as ctx_dns:
                        dns_client.chat_completions([{"role": "user", "content": "hi"}], tools=None)
                    self.assertEqual(ctx_dns.exception.code, "MODEL_TIMEOUT")
                    self.assertLess(time.monotonic() - t0, 0.50)

                mid_stats = _get_dns_resolver_stats()
                self.assertLessEqual(mid_stats["alive_workers"], mid_stats["max_workers"])
                self.assertEqual(mid_stats["max_workers"], 2)
                self.assertEqual(connect_attempts["count"], 0)
                dns_release.set()

                # 等待阻塞中的 2 个 DNS 槽位归还并丢弃迟到结果
                wait_end = time.monotonic() + 1.5
                while time.monotonic() < wait_end:
                    st = _get_dns_resolver_stats()
                    if st["in_flight"] == 0 and st["pending_queue"] == 0:
                        break
                    time.sleep(0.03)
                after_stats = _get_dns_resolver_stats()
                self.assertEqual(after_stats["in_flight"], 0)
                self.assertEqual(after_stats["pending_queue"], 0)
                self.assertLessEqual(after_stats["alive_workers"], 2)
                discarded_delta = (after_stats["discarded_stale"] - stats_before["discarded_stale"]) + (
                    after_stats["skipped_expired"] - stats_before["skipped_expired"]
                )
                self.assertGreaterEqual(discarded_delta, 5)
                self.assertEqual(connect_attempts["count"], 0)
        finally:
            dns_release.set()

        # C. 桌面端连续 2 次真实慢响应头超时后，第 3 次启动新任务正常生成待确认计划且线程回收干净
        suffix = " [连续超时后恢复]"
        desktop_state = {"mode": "slow_headers"}

        def desktop_raw_handler(conn, _idx, req_bytes, stop_ev):
            if desktop_state["mode"] == "slow_headers":
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n")
                for i in range(8):
                    if stop_ev.wait(0.12):
                        return False
                    try:
                        conn.sendall(f"X-Desk-Slow-{i}: 1\r\n".encode("ascii"))
                    except OSError:
                        return True
                return False
            # 解析真实请求 JSON 驱动 3 轮工具链
            raw_str = req_bytes.decode("utf-8", errors="replace")
            body_text = raw_str.split("\r\n\r\n", 1)[1] if "\r\n\r\n" in raw_str else "{}"
            body_json = json.loads(body_text) if body_text.strip() else {}
            msgs = body_json.get("messages") or []
            tool_count = sum(1 for m in msgs if m.get("role") == "tool")
            payload = _build_standard_append_round_payload(tool_count + 1, body_json, designator="R2", suffix=suffix)
            encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            conn.sendall(
                f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(encoded)}\r\nConnection: close\r\n\r\n".encode("ascii")
                + encoded
            )
            return False

        port_d, _state_d, _stop_d, shutdown_d = _start_raw_tcp_timeout_server(desktop_raw_handler)
        try:
            with TemporaryDirectory(prefix="BG-Timeout-18-") as tmp:
                tmp_dir = Path(tmp)
                project = _create_five_file_project(tmp_dir / "proj")
                hashes_before = compute_manifest(project)
                cred_backing = {}
                call_n = {"n": 0}

                def _planner_wrapper(**kwargs):
                    call_n["n"] += 1
                    tdir = tmp_dir / f"desk-task-{call_n['n']}"
                    kwargs["timeout"] = 0.25 if call_n["n"] <= 2 else 1.5
                    return run_desktop_planning(task_dir=tdir, use_eda_probe=False, **kwargs)

                root = tk.Tk()
                root.withdraw()
                try:
                    app = BoardGuardDesktopApp(
                        root,
                        initial_project=str(project / "demo.eprj3"),
                        initial_task=f"只在原理图 R2 的现有说明末尾追加{suffix}，其余保持原样。",
                        planner_fn=_planner_wrapper,
                        env={},
                        settings_store=InMemoryModelSettingsStore(),
                        credential_store_factory=lambda target: InMemoryCredentialStore(target, cred_backing),
                    )
                    app.model_provider_var.set(MODEL_PROVIDER_CUSTOM)
                    app.custom_endpoint_var.set(f"http://127.0.0.1:{port_d}/v1")
                    app.custom_model_var.set("mock-desk-recover")
                    app.api_key_var.set("sk-desk-recover")
                    root.update()

                    for _ in range(2):
                        self.assertTrue(app.start_planning())
                        _wait_until(root, lambda: not app._running)
                        self.assertEqual(app.stage_badge_var.get(), "执行失败")
                        self.assertIn("MODEL_TIMEOUT", app.progress_detail_var.get())
                        self.assertIsNone(app._pending_plan)

                    desktop_state["mode"] = "ok"
                    self.assertTrue(app.start_planning())
                    _wait_until(root, lambda: not app._running)
                    self.assertEqual(app.stage_badge_var.get(), "等待确认")
                    self.assertIsNotNone(app._pending_plan)
                    self.assertIn(suffix, app.new_value_text.get("1.0", tk.END))
                    self.assertEqual(compute_manifest(project), hashes_before)
                finally:
                    root.destroy()
        finally:
            shutdown_d()

    def test_19_legacy_client_timeout_audit_distinguishes_requested_passed_and_unknown(self):
        """场景 19：旧式客户端不支持 timeout 参数时，审计摘要与模型往返一致区分请求值、实传值与 UNKNOWN 生效状态。"""

        def _parsed_text_reply(content, *, model):
            return {
                "request_model": model,
                "response_model": model,
                "response_id": "legacy-resp-1",
                "finish_reason": "stop",
                "usage": None,
                "message": {"role": "assistant", "content": content, "tool_calls": []},
            }

        class LegacyClientWithAttr:
            model = "legacy-model"
            provider = MODEL_PROVIDER_CUSTOM
            timeout = 90
            credential_source = "test"
            endpoint = "http://127.0.0.1:9999/v1/chat/completions"

            def __init__(self, fail_error=None):
                self.calls = 0
                self._fail_error = fail_error

            def chat_completions(self, messages, tools):
                self.calls += 1
                if self._fail_error is not None:
                    raise self._fail_error
                return _parsed_text_reply("请明确指定器件位号。", model="legacy-model")

        class LegacyClientNoAttr:
            model = "legacy-no-attr"
            provider = MODEL_PROVIDER_CUSTOM
            credential_source = "test"
            endpoint = "http://127.0.0.1:9999/v1/chat/completions"

            def chat_completions(self, messages, tools):
                return _parsed_text_reply("请明确指定器件位号。", model="legacy-no-attr")

        class ModernExternalClient:
            model = "modern-ext"
            provider = MODEL_PROVIDER_CUSTOM
            timeout = 90
            credential_source = "test"
            endpoint = "http://127.0.0.1:9999/v1/chat/completions"

            def __init__(self):
                self.seen_timeouts = []

            def chat_completions(self, messages, tools, *, timeout=None):
                self.seen_timeouts.append(timeout)
                return _parsed_text_reply("请明确指定器件位号。", model="modern-ext")

        def _assert_exchange_and_summary_agree(task_dir):
            summary = json.loads((task_dir / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
            exchange = json.loads((task_dir / "03_model_exchange.json").read_text(encoding="utf-8"))
            for key in ("timeout_seconds", "requested_timeout_seconds", "passed_timeout_seconds", "timeout_audit"):
                self.assertEqual(summary[key], exchange[key], msg=f"字段 {key} 在 summary 与 exchange 间不一致")
            return summary, exchange

        with TemporaryDirectory(prefix="BG-Timeout-19-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_five_file_project(tmp_dir / "proj")
            eprj = project / "demo.eprj3"

            # A. Codex 原始反例：旧式客户端 timeout=90、不支持 timeout 参数，run_desktop_planning 显式传 timeout=15
            legacy_a = LegacyClientWithAttr()
            tdir_a = tmp_dir / "case_a_legacy_explicit"
            res_a = run_desktop_planning(
                project_input=eprj,
                user_task="帮我随便改一下",
                model_client=legacy_a,
                timeout=15.0,
                task_dir=tdir_a,
                use_eda_probe=False,
            )
            self.assertEqual(legacy_a.calls, 1)
            sum_a, _ = _assert_exchange_and_summary_agree(tdir_a)
            self.assertEqual(res_a["timeout_seconds"], "UNKNOWN")
            self.assertEqual(sum_a["timeout_seconds"], "UNKNOWN")
            self.assertNotEqual(sum_a["timeout_seconds"], 15.0)
            self.assertEqual(sum_a["requested_timeout_seconds"], 15.0)
            self.assertIsNone(sum_a["passed_timeout_seconds"])
            self.assertEqual(sum_a["timeout_audit"]["client_declared_timeout_seconds"], 90.0)
            self.assertEqual(sum_a["timeout_audit"]["effective_timeout_seconds"], "UNKNOWN")
            self.assertFalse(sum_a["timeout_audit"]["effective_timeout_known"])
            self.assertFalse(sum_a["timeout_audit"]["client_accepts_timeout_kwarg"])
            self.assertEqual(sum_a["timeout_audit"]["timeout_source"], "unknown_legacy_client_no_timeout_kwarg")

            # B. 旧式客户端无 timeout 属性且显式传入 timeout=15 -> 同样记录 UNKNOWN 且 client_declared=None
            tdir_b = tmp_dir / "case_b_legacy_no_attr"
            run_desktop_planning(
                project_input=eprj,
                user_task="帮我随便改一下",
                model_client=LegacyClientNoAttr(),
                timeout=15.0,
                task_dir=tdir_b,
                use_eda_probe=False,
            )
            sum_b, _ = _assert_exchange_and_summary_agree(tdir_b)
            self.assertEqual(sum_b["timeout_seconds"], "UNKNOWN")
            self.assertEqual(sum_b["requested_timeout_seconds"], 15.0)
            self.assertIsNone(sum_b["passed_timeout_seconds"])
            self.assertIsNone(sum_b["timeout_audit"]["client_declared_timeout_seconds"])

            # C. 旧式客户端未传入显式 timeout -> requested=None, passed=None, effective=UNKNOWN（不冒充 90 生效）
            tdir_c = tmp_dir / "case_c_legacy_no_override"
            run_desktop_planning(
                project_input=eprj,
                user_task="帮我随便改一下",
                model_client=LegacyClientWithAttr(),
                task_dir=tdir_c,
                use_eda_probe=False,
            )
            sum_c, _ = _assert_exchange_and_summary_agree(tdir_c)
            self.assertEqual(sum_c["timeout_seconds"], "UNKNOWN")
            self.assertIsNone(sum_c["requested_timeout_seconds"])
            self.assertIsNone(sum_c["passed_timeout_seconds"])
            self.assertEqual(sum_c["timeout_audit"]["client_declared_timeout_seconds"], 90.0)
            self.assertFalse(sum_c["timeout_audit"]["effective_timeout_known"])

            # D. 旧式客户端在执行失败路径（如抛出 MODEL_NETWORK_ERROR）下同样双文件一致记录 UNKNOWN
            tdir_d = tmp_dir / "case_d_legacy_error_path"
            with self.assertRaises(BoardGuardError):
                run_desktop_planning(
                    project_input=eprj,
                    user_task="帮我随便改一下",
                    model_client=LegacyClientWithAttr(fail_error=BoardGuardError("MODEL_NETWORK_ERROR", "连接失败")),
                    timeout=15.0,
                    task_dir=tdir_d,
                    use_eda_probe=False,
                )
            sum_d, _ = _assert_exchange_and_summary_agree(tdir_d)
            self.assertEqual(sum_d["timeout_seconds"], "UNKNOWN")
            self.assertEqual(sum_d["requested_timeout_seconds"], 15.0)
            self.assertIsNone(sum_d["passed_timeout_seconds"])

            # E. 支持 timeout 参数的外部客户端显式传 timeout=15 -> 确实传递 15.0 且双文件一致记录 15.0
            modern_e = ModernExternalClient()
            tdir_e = tmp_dir / "case_e_modern_kwarg"
            run_desktop_planning(
                project_input=eprj,
                user_task="帮我随便改一下",
                model_client=modern_e,
                timeout=15.0,
                task_dir=tdir_e,
                use_eda_probe=False,
            )
            self.assertEqual(modern_e.seen_timeouts, [15.0])
            sum_e, _ = _assert_exchange_and_summary_agree(tdir_e)
            self.assertEqual(sum_e["timeout_seconds"], 15.0)
            self.assertEqual(sum_e["requested_timeout_seconds"], 15.0)
            self.assertEqual(sum_e["passed_timeout_seconds"], 15.0)
            self.assertTrue(sum_e["timeout_audit"]["effective_timeout_known"])
            self.assertEqual(sum_e["timeout_audit"]["timeout_source"], "call_kwarg_passed")

            # F. 内置 OpenAICompatibleClient 直接注入（不覆盖 timeout）-> 确认生效为其自身 validated timeout
            def _fast_ok(_idx, h, _body, _auth, _stop):
                h.write_json(200, _chat_text_payload("builtin-ok", "请明确指定器件位号。"))

            with LocalTimeoutMockServer(_fast_ok) as srv:
                builtin_f = OpenAICompatibleClient(
                    "sk-builtin",
                    model="builtin-ok",
                    endpoint=srv.base_url,
                    timeout=12.0,
                )
                tdir_f = tmp_dir / "case_f_builtin_default"
                run_desktop_planning(
                    project_input=eprj,
                    user_task="帮我随便改一下",
                    model_client=builtin_f,
                    task_dir=tdir_f,
                    use_eda_probe=False,
                )
                sum_f, _ = _assert_exchange_and_summary_agree(tdir_f)
                self.assertEqual(sum_f["timeout_seconds"], 12.0)
                self.assertIsNone(sum_f["requested_timeout_seconds"])
                self.assertIsNone(sum_f["passed_timeout_seconds"])
                self.assertTrue(sum_f["timeout_audit"]["effective_timeout_known"])
                self.assertEqual(sum_f["timeout_audit"]["timeout_source"], "builtin_client_default")

    def test_20_user_settings_file_bounds_5_to_300_and_desktop_runtime_consistency(self):
        """场景 20：真实用户配置文件加载/保存与桌面端运行时均严格执行 5~300s 边界（拒绝 1s/0/负/NaN/Inf/超大值），保留旧版兼容与底层 0.05s 测试接口。"""
        with TemporaryDirectory(prefix="BG-Timeout-20-") as tmp:
            tmp_dir = Path(tmp)
            settings_path = tmp_dir / "model_settings.json"
            store = ModelSettingsStore(settings_path)

            # 1) 配置文件中的非法与越界值（含 1 秒、0 秒、负数、NaN、Infinity、超大数值）：load 回退默认，save 严格拒绝
            raw_json_invalid_cases = (
                ("one_second", '{"settings_version": 1, "provider": "deepseek", "planning_timeout_seconds": 1, "connection_test_timeout_seconds": 1}'),
                ("zero", '{"settings_version": 1, "provider": "deepseek", "planning_timeout_seconds": 0, "connection_test_timeout_seconds": 0}'),
                ("negative", '{"settings_version": 1, "provider": "deepseek", "planning_timeout_seconds": -10, "connection_test_timeout_seconds": -1}'),
                ("bare_nan", '{"settings_version": 1, "provider": "deepseek", "planning_timeout_seconds": NaN, "connection_test_timeout_seconds": NaN}'),
                ("bare_inf", '{"settings_version": 1, "provider": "deepseek", "planning_timeout_seconds": Infinity, "connection_test_timeout_seconds": -Infinity}'),
                ("huge_1e500", '{"settings_version": 1, "provider": "deepseek", "planning_timeout_seconds": 1e500, "connection_test_timeout_seconds": 301}'),
                ("huge_int", '{"settings_version": 1, "provider": "deepseek", "planning_timeout_seconds": ' + ("9" * 420) + ', "connection_test_timeout_seconds": 4.99}'),
            )
            for label, raw_json in raw_json_invalid_cases:
                with self.subTest(disk_invalid=label):
                    settings_path.write_text(raw_json, encoding="utf-8")
                    loaded = store.load()
                    self.assertEqual(loaded["planning_timeout_seconds"], DEFAULT_PLANNING_TIMEOUT_SECONDS)
                    self.assertEqual(loaded["connection_test_timeout_seconds"], DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS)
                    root = tk.Tk()
                    root.withdraw()
                    try:
                        app = BoardGuardDesktopApp(root, env={}, settings_store=store)
                        self.assertEqual(app._get_planning_timeout_seconds(), DEFAULT_PLANNING_TIMEOUT_SECONDS)
                        self.assertEqual(app._get_connection_test_timeout_seconds(), DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS)
                    finally:
                        root.destroy()

            # save() 同样严格拒绝 1、0、负数、NaN、Inf、10**400 等非法值，且保留磁盘原有合法配置
            baseline_saved = store.save(
                {
                    "provider": MODEL_PROVIDER_DEEPSEEK,
                    "custom_endpoint": "",
                    "custom_model": "",
                    "planning_timeout_seconds": 90.0,
                    "connection_test_timeout_seconds": 30.0,
                }
            )
            self.assertEqual(baseline_saved["planning_timeout_seconds"], 90.0)
            disk_before = settings_path.read_text(encoding="utf-8")
            for bad_val in (1, 1.0, 0, -5, float("nan"), float("inf"), float("-inf"), 10**400, 300.1, True):
                with self.subTest(save_invalid=bad_val):
                    with self.assertRaises(BoardGuardError) as ctx_s:
                        store.save(
                            {
                                "provider": MODEL_PROVIDER_DEEPSEEK,
                                "planning_timeout_seconds": bad_val,
                                "connection_test_timeout_seconds": 30.0,
                            }
                        )
                    self.assertEqual(ctx_s.exception.code, "INVALID_TIMEOUT")
                    self.assertEqual(settings_path.read_text(encoding="utf-8"), disk_before)

            # 2) 合法边界值（5、30、90、300 秒）：真实磁盘保存、重新加载与桌面运行时透传全部一致
            for valid_plan, valid_conn in ((5, 5), (30, 30), (90, 30), (300, 300)):
                with self.subTest(valid_pair=(valid_plan, valid_conn)):
                    saved = store.save(
                        {
                            "provider": MODEL_PROVIDER_DEEPSEEK,
                            "custom_endpoint": "",
                            "custom_model": "",
                            "planning_timeout_seconds": valid_plan,
                            "connection_test_timeout_seconds": valid_conn,
                        }
                    )
                    self.assertEqual(saved["planning_timeout_seconds"], float(valid_plan))
                    self.assertEqual(saved["connection_test_timeout_seconds"], float(valid_conn))
                    reloaded = store.load()
                    self.assertEqual(reloaded["planning_timeout_seconds"], float(valid_plan))
                    self.assertEqual(reloaded["connection_test_timeout_seconds"], float(valid_conn))

                    root = tk.Tk()
                    root.withdraw()
                    try:
                        app = BoardGuardDesktopApp(root, env={}, settings_store=store)
                        self.assertEqual(app._get_planning_timeout_seconds(), float(valid_plan))
                        self.assertEqual(app._get_connection_test_timeout_seconds(), float(valid_conn))
                        # 即使内存被篡改为 1 秒，桌面运行时用户配置读取同样回退默认而非接受 1 秒
                        app._persisted_settings["planning_timeout_seconds"] = 1.0
                        app._persisted_settings["connection_test_timeout_seconds"] = 1.0
                        self.assertEqual(app._get_planning_timeout_seconds(), DEFAULT_PLANNING_TIMEOUT_SECONDS)
                        self.assertEqual(app._get_connection_test_timeout_seconds(), DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS)
                    finally:
                        root.destroy()

            # 3) 旧版本无超时字段配置：自动补齐 90s / 30s
            settings_path.write_text(
                json.dumps({"settings_version": 1, "provider": MODEL_PROVIDER_DEEPSEEK}, ensure_ascii=False),
                encoding="utf-8",
            )
            legacy_loaded = store.load()
            self.assertEqual(legacy_loaded["planning_timeout_seconds"], 90.0)
            self.assertEqual(legacy_loaded["connection_test_timeout_seconds"], 30.0)

            # 4) 底层程序/测试接口继续保留 0.05s 下界供快速离线时间边界测试使用
            short_client = OpenAICompatibleClient(
                "sk-runtime-min",
                model="mock-min",
                endpoint="http://127.0.0.1:9999/v1",
                timeout=MIN_RUNTIME_TIMEOUT_SECONDS,
            )
            self.assertAlmostEqual(short_client.timeout, 0.05)

    def _make_three_round_append_handler(self, proposed_suffix, *, model_name="mock-guard-model"):
        def _handler(req_idx, h, body, _auth, _stop):
            if req_idx == 1:
                h.write_json(200, _chat_tool_payload(model_name, "call-1", "find_component", {"designator": "R2"}))
                return
            if req_idx == 2:
                last = _extract_last_tool_payload(body) or {}
                h.write_json(
                    200,
                    _chat_tool_payload(
                        model_name,
                        "call-2",
                        "get_attribute",
                        {"component_id": last["component_id"], "field": "Description"},
                    ),
                )
                return
            h.write_json(
                200,
                _chat_tool_payload(model_name, "call-3", "propose_description_append", {"suffix": proposed_suffix}),
            )

        return _handler

    def _assert_proposal_rejected_safely(self, task_dir, summary, project, hashes_before, write_mocks):
        exchange = json.loads((task_dir / "03_model_exchange.json").read_text(encoding="utf-8"))
        disk_summary = json.loads((task_dir / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
        for key in ("timeout_seconds", "requested_timeout_seconds", "passed_timeout_seconds", "timeout_audit"):
            self.assertEqual(summary[key], disk_summary[key], msg=f"返回摘要与落盘摘要字段 {key} 不一致")
            self.assertEqual(disk_summary[key], exchange[key], msg=f"摘要与往返日志字段 {key} 不一致")
        self.assertEqual(disk_summary["status"], "PLAN_NOT_GENERATED")
        self.assertEqual(disk_summary["stop_reason"], "TARGET_TEXT_MISMATCH")
        self.assertTrue(disk_summary["designator_check"]["authorized"])
        self.assertEqual(disk_summary["designator_check"]["auth_status"], "AUTHORIZED")
        self.assertFalse(disk_summary["designator_check"]["planning_passed"])
        self.assertFalse((task_dir / "03_plan.json").exists())
        self.assertFalse((task_dir / "04_confirmation.json").exists())
        self.assertFalse((task_dir / "04_contract.json").exists())
        self.assertFalse((task_dir / "05_execution.json").exists())
        self.assertFalse((task_dir / "05_candidate_copy").exists())
        self.assertEqual(compute_manifest(project), hashes_before)
        for m in write_mocks.values():
            self.assertEqual(m.call_count, 0)
        return disk_summary, exchange

    def test_21_proposal_blocked_a1_legacy_explicit_timeout_audit(self):
        """场景 21（A1）：旧式客户端 timeout=90 且不支持 timeout 参数，传入 timeout=15 触发 TARGET_TEXT_MISMATCH 时保留完整审计。"""

        class _LegacyAppendClient:
            model = "legacy-a1"
            provider = MODEL_PROVIDER_CUSTOM
            timeout = 90
            credential_source = "test"
            endpoint = "http://127.0.0.1:9999/v1/chat/completions"

            def __init__(self, proposed_suffix):
                self._round = 0
                self._suffix = proposed_suffix

            def chat_completions(self, messages, tools):
                self._round += 1
                if self._round == 1:
                    tc = {"id": "c1", "type": "function", "function": {"name": "find_component", "arguments": '{"designator": "R2"}'}}
                elif self._round == 2:
                    last = json.loads(messages[-1]["content"])
                    tc = {
                        "id": "c2",
                        "type": "function",
                        "function": {
                            "name": "get_attribute",
                            "arguments": json.dumps({"component_id": last["component_id"], "field": "Description"}),
                        },
                    }
                else:
                    tc = {
                        "id": "c3",
                        "type": "function",
                        "function": {
                            "name": "propose_description_append",
                            "arguments": json.dumps({"suffix": self._suffix}, ensure_ascii=False),
                        },
                    }
                return {
                    "request_model": self.model,
                    "response_model": self.model,
                    "response_id": f"legacy-a1-r{self._round}",
                    "finish_reason": "tool_calls",
                    "usage": None,
                    "message": {"role": "assistant", "content": None, "tool_calls": [tc]},
                }

        with TemporaryDirectory(prefix="BG-Timeout-21-A1-") as tmp, ExitStack() as stack:
            tmp_dir = Path(tmp)
            project = _create_five_file_project(tmp_dir / "proj")
            hashes_before = compute_manifest(project)
            write_mocks = _enter_write_blockers(stack)
            task_dir = tmp_dir / "task_a1"

            summary = run_desktop_planning(
                project_input=project / "demo.eprj3",
                user_task="只在原理图 R2 的现有说明末尾追加“【目标期望文案】”，其余保持原样。",
                model_client=_LegacyAppendClient("【篡改后的错误文案】"),
                timeout=15.0,
                task_dir=task_dir,
                use_eda_probe=False,
            )
            disk_summary, _ = self._assert_proposal_rejected_safely(task_dir, summary, project, hashes_before, write_mocks)
            self.assertEqual(disk_summary["requested_timeout_seconds"], 15.0)
            self.assertIsNone(disk_summary["passed_timeout_seconds"])
            self.assertEqual(disk_summary["timeout_seconds"], "UNKNOWN")
            self.assertEqual(disk_summary["timeout_audit"]["client_declared_timeout_seconds"], 90.0)
            self.assertFalse(disk_summary["timeout_audit"]["effective_timeout_known"])
            self.assertFalse(disk_summary["timeout_audit"]["client_accepts_timeout_kwarg"])
            self.assertEqual(disk_summary["timeout_audit"]["timeout_source"], "unknown_legacy_client_no_timeout_kwarg")

    def test_22_proposal_blocked_a2_planner_constructed_timeout_audit(self):
        """场景 22（A2）：规划器自行构造内置客户端（timeout=2.0）走本机 HTTP 触发 TARGET_TEXT_MISMATCH 时，timeout_source 为 constructor_passed。"""
        with TemporaryDirectory(prefix="BG-Timeout-22-A2-") as tmp, ExitStack() as stack, LocalTimeoutMockServer(
            self._make_three_round_append_handler("【错误文字】")
        ) as srv:
            tmp_dir = Path(tmp)
            project = _create_five_file_project(tmp_dir / "proj")
            hashes_before = compute_manifest(project)
            write_mocks = _enter_write_blockers(stack)
            task_dir = tmp_dir / "task_a2"

            summary = run_desktop_planning(
                project_input=project / "demo.eprj3",
                user_task="只在原理图 R2 的现有说明末尾追加“【目标期望文案】”，其余保持原样。",
                model_config={"provider": MODEL_PROVIDER_CUSTOM, "endpoint": srv.base_url, "model": "mock-guard-model"},
                api_key="sk-a2-key",
                timeout=2.0,
                task_dir=task_dir,
                use_eda_probe=False,
            )
            disk_summary, _ = self._assert_proposal_rejected_safely(task_dir, summary, project, hashes_before, write_mocks)
            self.assertEqual(disk_summary["requested_timeout_seconds"], 2.0)
            self.assertEqual(disk_summary["passed_timeout_seconds"], 2.0)
            self.assertEqual(disk_summary["timeout_seconds"], 2.0)
            self.assertTrue(disk_summary["timeout_audit"]["effective_timeout_known"])
            self.assertEqual(disk_summary["timeout_audit"]["timeout_source"], "constructor_passed")

    def test_23_proposal_blocked_a3_injected_builtin_default_timeout_audit(self):
        """场景 23（A3）：外部注入 OpenAICompatibleClient(timeout=12.0) 未传覆盖超时，触发 TARGET_TEXT_MISMATCH 时准确记录 builtin_client_default。"""
        with TemporaryDirectory(prefix="BG-Timeout-23-A3-") as tmp, ExitStack() as stack, LocalTimeoutMockServer(
            self._make_three_round_append_handler("【错误文字】")
        ) as srv:
            tmp_dir = Path(tmp)
            project = _create_five_file_project(tmp_dir / "proj")
            hashes_before = compute_manifest(project)
            write_mocks = _enter_write_blockers(stack)
            task_dir = tmp_dir / "task_a3"
            client = OpenAICompatibleClient(
                "sk-a3-key",
                model="mock-guard-model",
                endpoint=srv.base_url,
                timeout=12.0,
            )

            summary = run_desktop_planning(
                project_input=project / "demo.eprj3",
                user_task="只在原理图 R2 的现有说明末尾追加“【目标期望文案】”，其余保持原样。",
                model_client=client,
                task_dir=task_dir,
                use_eda_probe=False,
            )
            disk_summary, _ = self._assert_proposal_rejected_safely(task_dir, summary, project, hashes_before, write_mocks)
            self.assertIsNone(disk_summary["requested_timeout_seconds"])
            self.assertIsNone(disk_summary["passed_timeout_seconds"])
            self.assertEqual(disk_summary["timeout_seconds"], 12.0)
            self.assertEqual(disk_summary["timeout_audit"]["client_declared_timeout_seconds"], 12.0)
            self.assertTrue(disk_summary["timeout_audit"]["effective_timeout_known"])
            self.assertEqual(disk_summary["timeout_audit"]["timeout_source"], "builtin_client_default")

    def test_24_timeout_audit_consistency_between_success_and_rejected_paths(self):
        """场景 24：同一客户端与超时配置下，正常生成计划路径与提议被护栏拒绝路径的超时审计字段必须完全一致。"""
        user_task = "只在原理图 R2 的现有说明末尾追加“【一致对照文案】”，其余保持原样。"
        audit_keys = ("timeout_seconds", "requested_timeout_seconds", "passed_timeout_seconds", "timeout_audit")

        with TemporaryDirectory(prefix="BG-Timeout-24-Consistency-") as tmp, ExitStack() as stack:
            tmp_dir = Path(tmp)
            project = _create_five_file_project(tmp_dir / "proj")
            hashes_before = compute_manifest(project)
            write_mocks = _enter_write_blockers(stack)

            # 对照 1：规划器自建客户端 timeout=2.5s，成功 vs 拒绝
            with LocalTimeoutMockServer(self._make_three_round_append_handler("【一致对照文案】")) as srv_ok, LocalTimeoutMockServer(
                self._make_three_round_append_handler("【被拒对照文案】")
            ) as srv_rej:
                t_ok = tmp_dir / "built_ok"
                t_rej = tmp_dir / "built_rej"
                sum_ok = run_desktop_planning(
                    project_input=project / "demo.eprj3",
                    user_task=user_task,
                    model_config={"provider": MODEL_PROVIDER_CUSTOM, "endpoint": srv_ok.base_url, "model": "mock-guard-model"},
                    api_key="sk-cons-1",
                    timeout=2.5,
                    task_dir=t_ok,
                    use_eda_probe=False,
                )
                sum_rej = run_desktop_planning(
                    project_input=project / "demo.eprj3",
                    user_task=user_task,
                    model_config={"provider": MODEL_PROVIDER_CUSTOM, "endpoint": srv_rej.base_url, "model": "mock-guard-model"},
                    api_key="sk-cons-1",
                    timeout=2.5,
                    task_dir=t_rej,
                    use_eda_probe=False,
                )
                self.assertEqual(sum_ok["status"], "AWAITING_CONFIRMATION")
                self.assertTrue((t_ok / "03_plan.json").is_file())
                disk_rej, _ = self._assert_proposal_rejected_safely(t_rej, sum_rej, project, hashes_before, write_mocks)
                ex_ok = json.loads((t_ok / "03_model_exchange.json").read_text(encoding="utf-8"))
                for key in audit_keys:
                    self.assertEqual(sum_ok[key], ex_ok[key])
                    self.assertEqual(sum_ok[key], disk_rej[key], msg=f"自建客户端成功与拒绝路径字段 {key} 不一致")
                self.assertEqual(sum_ok["timeout_audit"]["timeout_source"], "constructor_passed")

            # 对照 2：外部注入 OpenAICompatibleClient(timeout=12.0) 无覆盖，成功 vs 拒绝
            with LocalTimeoutMockServer(self._make_three_round_append_handler("【一致对照文案】")) as srv_ok2, LocalTimeoutMockServer(
                self._make_three_round_append_handler("【被拒对照文案】")
            ) as srv_rej2:
                t_ok2 = tmp_dir / "ext_ok"
                t_rej2 = tmp_dir / "ext_rej"
                sum_ok2 = run_desktop_planning(
                    project_input=project / "demo.eprj3",
                    user_task=user_task,
                    model_client=OpenAICompatibleClient("sk-cons-2", model="mock-guard-model", endpoint=srv_ok2.base_url, timeout=12.0),
                    task_dir=t_ok2,
                    use_eda_probe=False,
                )
                sum_rej2 = run_desktop_planning(
                    project_input=project / "demo.eprj3",
                    user_task=user_task,
                    model_client=OpenAICompatibleClient("sk-cons-2", model="mock-guard-model", endpoint=srv_rej2.base_url, timeout=12.0),
                    task_dir=t_rej2,
                    use_eda_probe=False,
                )
                self.assertEqual(sum_ok2["status"], "AWAITING_CONFIRMATION")
                disk_rej2, _ = self._assert_proposal_rejected_safely(t_rej2, sum_rej2, project, hashes_before, write_mocks)
                ex_ok2 = json.loads((t_ok2 / "03_model_exchange.json").read_text(encoding="utf-8"))
                for key in audit_keys:
                    self.assertEqual(sum_ok2[key], ex_ok2[key])
                    self.assertEqual(sum_ok2[key], disk_rej2[key], msg=f"外部内置客户端成功与拒绝路径字段 {key} 不一致")
                self.assertEqual(sum_ok2["timeout_audit"]["timeout_source"], "builtin_client_default")


if __name__ == "__main__":
    unittest.main()
