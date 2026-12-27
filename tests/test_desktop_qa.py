"""G-3.2d 离线桌面专项。只替换采集传输与模型，不接触系统凭据或真实网络。"""

from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from boardguard.adapters.engineering_snapshot import _session
from boardguard.adapters.openai_compatible import MODEL_PROVIDER_CUSTOM
from boardguard.desktop.app import BoardGuardDesktopApp
from tests.test_desktop_overview import body, wait_for
from tests.test_engineering_graph import _heater, _pair, _sensor
from tests.test_engineering_snapshot_local import Board
from tests.test_readonly_qa import Model, call, final, response
from tests.test_readonly_qa_fixture import strict_project


PIN = response(call("read_pin", "pin", ref="X7", number="A"))
PART = response(call("read_part", "part", ref="X7"))
QUESTION = "X7 的 A 脚连到哪个网，有几个焊盘？"
DUMMY = "offline-placeholder-32d"


class DesktopQuestions(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        self.path, self.cli = strict_project(self.folder / "输入", _sensor())
        self.enterContext(patch.object(_session, "resolve_cli", return_value="offline"))
        self.enterContext(patch.object(_session, "_execute", lambda *args: self.cli(*args)))
        self.enterContext(patch("boardguard.adapters.engineering_snapshot._files.get_default_archive_root",
                                return_value=self.folder / "采集"))
        self.network = self.enterContext(patch("boardguard.adapters.openai_compatible.no_redirect_urlopen",
                                               side_effect=AssertionError("禁止连接真实服务")))
        self.root = tk.Tk()
        self.root.withdraw()
        self.errors = []
        self.root.report_callback_exception = lambda *args: self.errors.append(args)
        self.release = threading.Event()
        self.entered = threading.Event()
        self.store = Mock()
        self.store.load.return_value = None
        self.factory = Mock()
        self.model = Model(PIN, final("net"))
        self.factory.return_value = self.model
        self.planner, self.confirm, self.open_file, self.review = (Mock() for _ in range(4))
        self.app = BoardGuardDesktopApp(
            self.root, initial_project=str(self.path), env={}, credential_store=self.store,
            defer_model_credentials=True, qa_client_factory=self.factory, planner_fn=self.planner,
            confirm_execute_fn=self.confirm, open_candidate_fn=self.open_file, review_fn=self.review,
        )
        self.owner = self.app.overview
        self.d = self.app.open_overview_dialog()
        self.d.window.withdraw()
        self.root.update()
        self.jobs = []

    def tearDown(self):
        self.release.set()
        for job in self.jobs:
            job.worker.join(5)
            self.assertFalse(job.worker.is_alive())
        if self.app._poll_job is not None:
            try:
                self.idle()
            finally:
                self.root.destroy()
        self.assertEqual(self.errors, [])
        self.network.assert_not_called()
        for fn in self.planner, self.confirm, self.open_file, self.review:
            fn.assert_not_called()

    def idle(self):
        wait_for(self.root, lambda: not self.owner.busy and self.owner.qa_job is None)

    def load(self, *, key=True):
        self.d.path.set(str(self.path))
        self.cli.owner = self.cli.active = None
        self.d.read_btn.invoke()
        self.idle()
        self.assertIsNotNone(self.d.view, self.d.status["text"])
        if self.owner.reader is None:
            self.assertEqual(self.cli.owner["status"], "closed")
        self.captures = len(self.cli.calls)
        self.d.qa_btn.invoke()
        self.q = self.d.qa
        self.q.window.withdraw()
        if key:
            self.app.api_key_var.set(DUMMY)

    def local(self):
        board = Board(self.folder / "内嵌库")
        board.override("Value", "33nF")
        board.save()
        self.path, self.cli = board.index, board.client
        self.load()

    def custom(self):
        self.app.model_provider_var.set(MODEL_PROVIDER_CUSTOM)
        self.app.custom_endpoint_var.set("https://QA.Example.Invalid/v1/")
        self.app.custom_model_var.set("test-model")
        self.app.api_key_var.set(DUMMY)

    def prepare(self, question=QUESTION):
        self.q.question.set(question)
        self.assertTrue(self.q.preview(), body(self.q.output))
        return body(self.q.output)

    def send(self):
        self.assertTrue(self.q.send(), body(self.q.output))
        job = self.owner.qa_job
        self.jobs.append(job)
        return job

    def ask(self, question=QUESTION, *steps):
        if steps:
            self.model = self.factory.return_value = Model(*steps)
        self.prepare(question)
        job = self.send()
        self.idle()
        self.assertEqual(len(self.cli.calls), self.captures)
        self.assertFalse(self.owner.asking)
        self.assertFalse(self.q.send())
        return job.result, body(self.q.output)

    def block(self, _):
        self.entered.set()
        if not self.release.wait(5):
            raise AssertionError("未释放模型")
        return PIN

    def delayed(self):
        self.factory.return_value = self.model = Model(self.block, final("net"))
        self.prepare()
        job = self.send()
        self.assertTrue(self.entered.wait(3))
        return job

    def test_no_auto_send_keyless_local_search_and_preview(self):
        self.assertIsNone(self.d.open_qa())
        self.load(key=False)
        self.assertIs(self.d.open_qa(), self.q)
        self.q.window.withdraw()
        self.d.key.set("X7")
        self.d.query_btn.invoke()
        self.idle()
        self.assertIn("25 mV", body(self.d.results))
        preview = self.prepare()
        for fragment in ("https://api.deepseek.com/chat/completions", "deepseek-flash", QUESTION,
                         "按需发送", "型号和料号", "原始证据", "密钥"):
            self.assertIn(fragment, preview)
        self.q.entry.event_generate("<Return>")
        self.root.update()
        self.store.load.assert_not_called()
        self.factory.assert_not_called()
        self.send()
        self.idle()
        self.assertIn("密钥", body(self.q.output))
        self.assertFalse(self.q.send())
        self.factory.assert_not_called()
        self.assertTrue(self.d.search())
        self.idle()
        self.assertIn("25 mV", body(self.d.results))
        self.assertEqual(len(self.cli.calls), self.captures)

    def test_strict_two_rounds_evidence_split_and_no_history(self):
        self.load()
        result, text = self.ask()
        self.assertEqual(result.status, "COMPLETED")
        self.assertEqual(result.limitations["mode"], "STRICT")
        self.assertFalse(result.live or result.write)
        self.assertEqual(result.evidence[result.points[0].id].generation, self.owner.generation)
        self.assertIn('网名为 "DATA"', text)
        self.assertIn("2 个实体焊盘", text)
        self.assertIn("未核实实际采购", text)
        self.assertIn("不能证明铜箔导通", text)
        self.assertIn("raw.json#schematic/netlist", text)
        self.assertIn(".epcb2#L", text)
        self.assertLess(text.index("工程事实"), text.index("模型分析"))
        self.assertLess(text.index("模型分析"), text.index(result.points[0].explanation))
        self.assertGreaterEqual(text.count(result.points[0].id), 3)
        self.assertEqual(len(self.model.requests), 2)
        self.assertEqual(self.model.requests[0]["messages"][1], dict(role="user", content=QUESTION))
        for hidden in (str(self.path), ".eprj3", "raw.json", ".esch2", ".epcb2", "chip-a", "snapshot.json",
                       DUMMY, "sku-probe", str(self.folder), self.d.view.snapshot.scope["snapshot"]):
            self.assertNotIn(hidden, str(self.model.requests))
        self.assertNotIn(DUMMY, text)
        self.assertNotIn(DUMMY, str(result))
        self.assertFalse(self.jobs[0].worker.is_alive())
        self.assertNotEqual(self.jobs[0].worker.ident, threading.get_ident())
        other, text = self.ask("X7 的标注值？", PART, final("value"))
        self.assertEqual(other.status, "COMPLETED")
        self.assertIn("25 mV", text)
        self.assertNotIn(QUESTION, str(self.model.requests))
        self.assertNotIn(result.points[0].id, text + str(self.model.requests))

    def test_local_only_value_and_purchase_refusal(self):
        self.local()
        self.custom()
        preview = self.prepare("X1 的标注值")
        self.assertIn("https://qa.example.invalid/v1/chat/completions", preview)
        self.assertIn("test-model", preview)
        self.assertIn("隐藏型号和料号", preview)
        self.factory.assert_not_called()
        part = response(call("a", "part", ref="X1"))
        for question, field, status in (("X1 的标注值", "value", "COMPLETED"),
                                         ("X1 的采购料号", "part", "INSUFFICIENT_EVIDENCE")):
            result, text = self.ask(question, part, final(field))
            self.assertEqual(result.status, status)
            self.assertEqual(result.limitations["mode"], "LOCAL_ONLY")
            self.assertIn("33nF", text)
            self.assertIn("外部器件库来源未知", text)
            self.assertIsNone(result.cards[0].facts["part"])
            for hidden in ("fixture-stock", "hidden-", "22nF", DUMMY):
                self.assertNotIn(hidden, str(self.model.requests) + text)
        self.assertIn("证据不足", self.q.status["text"])

    def test_truncated_rows_are_not_a_complete_list(self):
        data = _sensor()
        for i in range(12):
            _pair(data, f"R{i}", f"uid{i}", f"S{i}", f"P{i}", "probe",
                  [("1", "IN", "DATA", ["-pad"])])
        self.path, self.cli = strict_project(self.folder / "多端", data)
        self.load()
        out, text = self.ask("DATA 网络接了哪些器件？", response(call("n", "net", name="DATA")), final("pinCount"))
        self.assertEqual(out.status, "PARTIAL")
        self.assertIn("截断", self.q.status["text"])
        self.assertIn("10/14", text)
        self.assertIn("部分数据已省略", text)

    def test_wrong_object_missing_malformed_and_electrical_not_conclusions(self):
        self.load()
        cases = [
            ("AMP8 的标注值？", PART, final("value")),
            ("X7 的 B 脚连到哪个网？", PIN, final("net")),
            ("X7 的 A 脚和 DATA 导通吗？", PIN, final("net")),
            ("Q99 的型号", response(call("q", "part", ref="Q99")), final("found")),
            ("X7 的标注值", PART, response(content="不应展示这句模型编造的结论")),
        ]
        for question, first, last in cases:
            with self.subTest(question=question):
                out, text = self.ask(question, first, last)
                self.assertEqual(out.status, "INSUFFICIENT_EVIDENCE")
                self.assertIn("证据不足", self.q.status["text"])
                self.assertNotIn("不应展示这句", text)
                if "Q99" in question:
                    self.assertIn("未找到", text)
                    self.assertIn("当前对象的外部来源未知", text)
                else:
                    self.assertNotIn("模型分析", text)

    def test_edit_and_private_questions_rejected_before_model_or_key_load(self):
        self.load(key=False)
        for question in ("修改 X7 的说明", "请删除 X7", "同步 PCB", r"读取 C:\private", "项目.eprj3",
                         "sk-offline", "raw.json#pcb/123", "图.esch2#L12", " ", "字" * 1025,
                         '{"format":"folder","profile":{}}', '{"pinInfoMap":{"A":{}}}',
                         '{"type":"COMPONENT","ticket":1}||{"attrs":{}}|'):
            self.q.question.set(question)
            self.assertFalse(self.q.preview(), question)
            self.assertFalse(self.q.send())
            if len(question.strip()) > 4:
                self.assertNotIn(question.strip(), body(self.q.output))
        self.store.load.assert_not_called()
        self.factory.assert_not_called()

    def test_timeout_forbidden_tool_and_client_failure_never_touch_plan(self):
        self.load()
        pending = self.app._pending_plan = dict(plan_sha256="original")
        self.app._sync_action_buttons()
        for failure, code, hint in ((TimeoutError(), "MODEL_TIMEOUT", "超时"),
                                    (RuntimeError(DUMMY), "MODEL_ERROR", "模型服务"),
                                    (response(call("a", "execute")), "TOOL_NOT_ALLOWED", "未授权")):
            result, text = self.ask(QUESTION, failure)
            self.assertEqual(result.reason, code)
            self.assertIn(hint, text)
            self.assertNotIn(DUMMY, text)
            self.assertNotIn("工程事实", text)
            self.assertIs(self.app._pending_plan, pending)
            self.assertEqual(str(self.app.confirm_btn["state"]), "normal")
        self.assertTrue(self.d.view.snapshot.recheck(self.path))

    def test_normal_clients_with_memory_transport_and_bound_key(self):
        self.load(key=False)
        self.owner.qa_client_factory = None
        self.store.load.return_value = DUMMY
        for custom in (False, True):
            if custom:
                self.custom()
            sent = []
            model = Model(PIN, final("net"))

            def transport(req, timeout):
                sent.append(req)
                body = json.loads(req.data)
                choice = model.chat_completions(body["messages"], body["tools"], timeout=timeout)
                return BytesIO(json.dumps({"choices": [choice]}).encode())

            with (patch("boardguard.adapters.deepseek.urlopen", transport),
                  patch("boardguard.adapters.openai_compatible.no_redirect_urlopen", transport)):
                preview = self.prepare()
                job = self.send()
                self.idle()
            self.assertEqual(job.result.status, "COMPLETED")
            self.assertEqual(len(sent), 2)
            for req in sent:
                self.assertIn(req.full_url, preview)
                self.assertIn(json.loads(req.data)["model"], preview)
                self.assertEqual(req.get_header("Authorization"), "Bearer " + DUMMY)
                for marker in (DUMMY, ".eprj3", "raw.json", ".esch2", "chip-a", "source.json"):
                    self.assertNotIn(marker, req.data.decode())
        self.app.custom_endpoint_var.set("https://second.example.invalid/v1")
        self.prepare()
        self.send()
        self.idle()
        self.assertIn("密钥", body(self.q.output))

    def test_invalid_custom_service_and_change_before_confirmation(self):
        self.load()
        self.prepare()
        self.custom()
        self.assertFalse(self.q.send())
        self.app.custom_endpoint_var.set("https://bad.example.invalid?key=" + DUMMY)
        self.assertFalse(self.q.preview())
        self.assertNotIn(DUMMY, body(self.q.output))
        self.custom()
        self.prepare()
        self.q.question.set("换一个问题")
        self.q.question.set(QUESTION)
        self.assertFalse(self.q.send())
        self.factory.assert_not_called()

    def test_no_key_in_question_or_summary_even_when_not_a_typical_key_format(self):
        self.load()
        self.q.question.set("帮我查 " + DUMMY)
        self.assertFalse(self.q.preview())
        self.assertNotIn(DUMMY, body(self.q.output))
        self.assertEqual(len(self.model.requests), 0)
        self.app.api_key_var.set("sku-probe")
        self.prepare("X7 的标注值？")
        self.model = self.factory.return_value = Model(PART, final("value"))
        self.send()
        self.idle()
        self.assertEqual(len(self.model.requests), 1)
        self.assertNotIn("sku-probe", str(self.model.requests) + body(self.q.output))
        self.assertIn("敏感", body(self.q.output))

    def test_busy_local_query_duplicate_click_and_write_interlock(self):
        self.load()
        pending = self.app._pending_plan = dict(plan_sha256="frozen")
        job = self.delayed()
        self.assertIsNotNone(job.current())
        self.assertFalse(self.q.send())
        self.q.send_btn.invoke()
        self.assertFalse(self.q.preview())
        self.assertFalse(self.app.start_planning())
        self.assertFalse(self.app.confirm_and_execute())
        self.assertEqual(str(self.app.confirm_btn["state"]), "disabled")
        self.d.key.set("AMP8")
        self.assertTrue(self.d.search())
        wait_for(self.root, lambda: not self.owner.busy)
        self.assertIn("driver", body(self.d.results))
        self.assertTrue(job.worker.is_alive())
        self.release.set()
        self.idle()
        self.assertIs(self.app._pending_plan, pending)
        self.assertEqual(self.factory.call_count, 1)
        self.assertEqual(len(self.model.requests), 2)
        self.assertIn("DATA", body(self.q.output))

    def test_injected_archive_reference_in_label_stops_before_second_call(self):
        data = _sensor()
        data["schematic"][0]["details"]["value"] = "raw.json#pcb/1"
        self.path, self.cli = strict_project(self.folder / "敏感标注", data)
        self.load()
        _, text = self.ask("X7 的标注值？", PART, final("value"))
        self.assertEqual(len(self.model.requests), 1)
        self.assertNotIn("raw.json", text + str(self.model.requests))
        self.assertIn("敏感", text)

    def test_config_changed_between_worker_and_display_discards_result(self):
        self.load()
        self.prepare()
        job = self.send()
        job.worker.join(4)
        self.assertEqual(job.result.status, "COMPLETED")
        self.owner.poll()
        self.assertEqual(self.owner._action, "qa_check")
        self.app.api_key_var.set("offline-changed")
        self.app.api_key_var.set(DUMMY)
        self.idle()
        self.assertNotIn("DATA", body(self.q.output))
        self.assertFalse(self.q.send())
        self.assertEqual(len(self.model.requests), 2)

    def test_stale_before_first_request_during_call_and_after_worker(self):
        for stage in ("before", "during", "after"):
            with self.subTest(stage=stage):
                self.release.clear()
                self.entered.clear()
                self.load()
                self.factory.return_value = self.model = Model(PIN, final("net"))
                pcb = next(self.path.parent.rglob("*.epcb2"))
                original = pcb.read_bytes()
                if stage == "during":
                    job = self.delayed()
                else:
                    self.prepare()
                if stage == "after":
                    job = self.send()
                    job.worker.join(4)
                    self.assertEqual(job.result.status, "COMPLETED")
                pcb.write_bytes(original + b"\n")
                if stage == "before":
                    job = self.send()
                self.release.set()
                self.idle()
                self.assertIsNone(self.d.view)
                self.assertIsNone(self.d.qa)
                self.assertIn("过期", self.d.status["text"])
                self.assertEqual(len(self.model.requests), {"before": 0, "during": 1, "after": 2}[stage])
                pcb.write_bytes(original)

    def test_model_config_switch_away_and_back_drops_delayed_and_visible_answers(self):
        self.load()
        self.custom()
        for var, change in ((self.app.custom_model_var, "other"), (self.app.api_key_var, "changed"),
                            (self.app.custom_endpoint_var, "https://new.example.invalid"),
                            (self.app.model_provider_var, "deepseek"), (self.q.question, "别的问题")):
            with self.subTest(change=change):
                self.release.clear()
                self.entered.clear()
                self.custom()
                job = self.delayed()
                original = var.get()
                var.set(change)
                var.set(original)
                self.assertIsNone(job.current())
                self.release.set()
                self.idle()
                self.assertNotIn("DATA", body(self.q.output))
                self.assertEqual(len(self.model.requests), 1)
                self.assertFalse(self.q.send())
        self.custom()
        self.ask(QUESTION, PIN, final("net"))
        self.assertIn("DATA", body(self.q.output))
        self.app.custom_model_var.set("third")
        self.assertNotIn("DATA", body(self.q.output))

    def test_saved_credential_removed_while_waiting(self):
        self.store.load.return_value = DUMMY
        self.load(key=False)
        self.app._on_key_click(None)
        job = self.delayed()
        self.assertTrue(self.app.clear_saved_model_key())
        self.assertIsNone(job.current())
        self.release.set()
        self.idle()
        self.assertEqual(len(self.model.requests), 1)
        self.assertNotIn("DATA", body(self.q.output))

    def test_client_ignoring_deadline_cannot_replace_newer_answer(self):
        self.load()
        job = self.delayed()
        slow = self.model
        job.deadline = 0
        self.owner.poll()
        self.assertIn("超时", self.q.status["text"])
        self.assertIsNone(job.current())
        self.assertTrue(job.worker.is_alive())
        different, _ = self.ask("X7 的标注值？", PART, final("value"))
        self.assertEqual(different.status, "COMPLETED")
        self.release.set()
        job.worker.join(4)
        self.owner.poll()
        self.assertEqual(len(slow.requests), 1)
        self.assertIn("25 mV", body(self.q.output))
        self.assertNotIn("DATA", body(self.q.output))

    def test_slow_credential_read_and_close_before_dispatch(self):
        self.load(key=False)

        def delayed_key():
            self.entered.set()
            self.release.wait(5)
            return DUMMY

        self.store.load.side_effect = delayed_key
        self.prepare()
        self.store.load.assert_not_called()
        job = self.send()
        self.assertTrue(self.entered.wait(3))
        self.assertTrue(job.worker.is_alive())
        self.q.window.destroy()
        self.release.set()
        self.idle()
        job.worker.join(3)
        self.factory.assert_not_called()

    def test_narrow_window_long_question_cost_and_limits(self):
        self.load()
        self.custom()
        question = "X7 的标注值？" * 80
        text = self.prepare(question)
        self.assertIn(question, text)
        self.assertIn("按需发送", text)
        win = self.q.window
        win.attributes("-alpha", 0.0)
        win.deiconify()
        for size in ("620x450", "900x710"):
            win.geometry(size)
            self.root.update()
            for widget in (self.q.cost, self.q.limit, self.q.preview_btn, self.q.send_btn):
                self.assertGreaterEqual(widget.winfo_width(), widget.winfo_reqwidth())
                self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(),
                                     win.winfo_rootx() + win.winfo_width())
                self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(),
                                     win.winfo_rooty() + win.winfo_height())
            self.q.output.yview_moveto(1)
            self.root.update()
            self.assertIsNotNone(self.q.output.bbox("end-3c"))
        self.factory.assert_not_called()

    def test_refresh_same_path_new_generation_and_aba_switch(self):
        self.load()
        for refresh in (True, False):
            old = self.d.view.snapshot
            self.release.clear()
            self.entered.clear()
            job = self.delayed()
            if not refresh:
                self.app.project_var.set("另一个工程.eprj3")
                self.app.project_var.set(str(self.path))
            self.cli.owner = self.cli.active = None
            self.assertTrue(self.d.read())
            self.assertIsNone(job.current())
            self.assertFalse(old.recheck(self.path))
            wait_for(self.root, lambda: not self.owner.busy)
            self.assertIsNotNone(self.d.view)
            self.assertGreater(self.owner.generation, job.selection.generation)
            self.q = self.d.open_qa()
            self.q.window.withdraw()
            self.release.set()
            self.idle()
            self.assertEqual(len(self.model.requests), 1)
            self.assertNotIn("DATA", body(self.q.output))

    def test_close_qa_and_overview_and_main_while_pending(self):
        self.load()
        for window in ("question", "overview", "main"):
            with self.subTest(window=window):
                self.release.clear()
                self.entered.clear()
                job = self.delayed()
                if window == "question":
                    self.q.window.destroy()
                    self.q = self.d.open_qa()
                    self.q.window.withdraw()
                elif window == "overview":
                    self.d.window.destroy()
                    self.d = self.app.open_overview_dialog()
                    self.d.window.withdraw()
                else:
                    self.assertTrue(self.app._on_close_request())
                self.assertIsNone(job.current())
                self.release.set()
                job.worker.join(4)
                self.assertEqual(len(self.model.requests), 1)
                if window != "main":
                    self.idle()
                    if window == "overview":
                        self.load()
                    self.assertNotIn("DATA", body(self.q.output))

    def test_delayed_valid_response_must_not_cross_projects_with_identical_designator(self):
        self.load()
        job = self.delayed()
        self.path, self.cli = strict_project(self.folder / "温控", _heater())
        self.d.path.set(str(self.path))
        self.assertTrue(self.d.read())
        wait_for(self.root, lambda: not self.owner.busy)
        self.captures = len(self.cli.calls)
        self.assertIsNone(job.current())
        self.q = self.d.open_qa()
        self.q.window.withdraw()
        self.release.set()
        self.idle()
        self.assertNotIn("DATA", body(self.q.output))
        self.assertEqual(len(self.model.requests), 1)
        result, text = self.ask("X7 的 11 脚连到哪个网？", response(call("p", "pin", ref="X7", number="11")),
                                final("net"))
        self.assertEqual(result.status, "COMPLETED")
        self.assertIn("热区/一", text)
        self.assertNotIn("DATA", text)

    def test_declared_snapshot_not_accepted_even_with_same_index(self):
        from boardguard.adapters.engineering_snapshot import EngineeringSnapshot

        self.load()
        old = self.d.view.snapshot
        data = json.loads((old.archive / "snapshot.json").read_bytes())
        self.owner.reader = lambda index: EngineeringSnapshot(index, old.archive, old.manifest, data)
        self.load()
        self.prepare()
        job = self.send()
        self.idle()
        self.assertEqual(job.result.reason, "UNVERIFIED_SNAPSHOT")
        self.assertFalse(self.model.requests)
        self.assertIsNone(self.d.view)
        self.assertIsNone(self.d.qa)
