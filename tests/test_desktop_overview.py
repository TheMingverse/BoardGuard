"""本地概览专项。合成工程使用正式 EngineeringSnapshot、磁盘复核与查询核心。"""

from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from boardguard.adapters.engineering_snapshot import EngineeringSnapshot, _session
from boardguard.core.errors import BoardGuardError
from boardguard.desktop.app import BoardGuardDesktopApp
from boardguard.workflow.overview import read_overview
from tests.test_engineering_graph import _pair, _record, _snapshot
from tests.test_engineering_snapshot import make_fixture


class Samples:
    """两套同位号、不同身份与网络的工程。只替代采集，文件清单由测试独立生成。"""

    def __init__(self, root):
        self.root = root
        self.a = root / "合成样本甲" / "输入模块.eprj3"
        self.b = root / ("中文路径与窗口缩放检查" * 5) / "显示模块.eprj3"
        self.calls = []
        self.hook = lambda snapshot: None
        for path, name in ((self.a, "信号采集板"), (self.b, "矩阵显示板")):
            path.parent.mkdir()
            profile = dict(boards={"board": {"title": "主板"}},
                           schematics={"drawing-" + name: {"name": "电路图"}},
                           sheets={"page": {"title": "接口页"}},
                           pcbs={"boardview": {"title": "双层板"}})
            path.write_text(json.dumps(dict(name=name, profile=profile)), encoding="utf8")

    def __call__(self, path):
        self.calls.append((path, threading.get_ident()))
        raw = path.read_bytes()
        name = json.loads(raw)["name"]
        data = _snapshot(name, "board", "page", "boardview", f"sample-{len(self.calls)}")
        if path == self.a:
            _pair(data, "U12", "sample-a", "sym", "chip", "测量模块", [
                ("1", "OUT", "采样/信号", ["A1", "A2"]),
                ("2", "GND", "地", ["A3"]),
                ("3", "NC", "", ["A4"]),
            ])
            data["schematic"][0]["details"] = dict(manufacturerPart="ADC-样本",
                                                   manufacturer="示例厂", value="12 bit")
            data["pcb"][0]["details"] = dict(footprintName="QFN-示例")
            _pair(data, "P8", "terminal", "conn", "plug", "排针", [
                ("A", "输入", "采样/信号", ["P1"]), ("B", "电源", "供电", ["P2"]),
            ])
            _pair(data, "D5", "led", "light", "diode", "指示灯", [("1", "正", "供电", ["D1"])])
            data["pcb"].append(dict(_record(data, "layout", "孤立标记"), ref="标记8", uid="",
                                    device="标记", part=None, footprint=None, pads=None, expected=None))
            data["schematic"].append(dict(_record(data, "sch", "图形"), ref=None, uid=None,
                                          device=None, part=None, footprint=None, pins=None, expected=None))
        elif path == self.b:
            _pair(data, "U12", "sample-b", "matrix", "display", "显示屏", [
                (str(i), f"像素{i}", "公共端", [f"像素焊盘-{i}"]) for i in range(1, 129)
            ])
            for side in ("schematic", "pcb"):
                data[side][0]["part"] = None
        else:
            raise AssertionError(path)
        info = path.stat()
        baseline = {path.name: dict(sha256=sha256(raw).hexdigest(), size=len(raw),
                                    inode=info.st_ino, device=info.st_dev, mtime_ns=info.st_mtime_ns)}
        run = self.root / f"合成归档-{len(self.calls)}"
        (run / "project").mkdir(parents=True)
        (run / "project" / path.name).write_bytes(raw)
        snapshot = EngineeringSnapshot(path, run, baseline, data)
        self.hook(snapshot)
        return snapshot


class ServiceTests(unittest.TestCase):
    def test_default_reader_with_fake_client_and_real_local_files(self):
        # 只在客户端边界替换解析和执行。正式默认入口、归档、索引、关系核对均真实运行。
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            index, client = make_fixture(root / "样本")
            with (patch.object(_session, "resolve_cli", return_value="fake"),
                  patch.object(_session, "_execute", client),
                  patch("boardguard.adapters.engineering_snapshot._files.get_default_archive_root",
                        return_value=root / "归档")):
                view = read_overview(index)
                self.assertEqual(client.owner["status"], "closed")
                calls = len(client.calls)
                self.assertEqual(view.names["工程"], "传感器")
                self.assertEqual(view.names["图页"], "图")
                self.assertEqual(view.counts["linked"], 2)
                part, near = view.lookup(index, "part", "X7")
                self.assertFalse(part["write"])
                self.assertFalse(part["live"])
                self.assertEqual(near["peers"][0]["ref"], "Y8")
                self.assertEqual(view.lookup(index, "net", "信号")[0]["data"]["padCount"], 3)
                pcb = next(index.parent.rglob("*.epcb2"))
                pcb.write_bytes(pcb.read_bytes() + b"\n")
                with self.assertRaises(BoardGuardError):
                    view.lookup(index, "net", "信号")
                self.assertEqual(len(client.calls), calls)

    def test_changed_copy_cannot_supply_a_title(self):
        with TemporaryDirectory() as tmp:
            samples = Samples(Path(tmp).resolve())
            samples.hook = lambda s: (s.archive / "project" / s.index.name).write_bytes(b"{}")
            with self.assertRaises(BoardGuardError) as caught:
                read_overview(samples.a, reader=samples)
            self.assertEqual(caught.exception.code, "COPY_CHANGED")

    def test_same_path_changed_during_lookup_discards_answer(self):
        with TemporaryDirectory() as tmp:
            samples = Samples(Path(tmp).resolve())
            view = read_overview(samples.a, reader=samples)
            original = view.snapshot.query

            def changed(request):
                reply = original(request)
                if request["op"] == "net":
                    (samples.a.parent / "新增文件").write_text("变动", encoding="utf8")
                return reply

            with patch.object(view.snapshot, "query", changed):
                with self.assertRaises(BoardGuardError) as caught:
                    view.lookup(samples.a, "net", "地")
            self.assertEqual(caught.exception.code, "STALE_SNAPSHOT")
            self.assertIsNone(original({"op": "stats"})["data"])


def body(box):
    return box.get("1.0", "end-1c")


def wait_for(root, condition):
    until = time.monotonic() + 6
    while not condition():
        if time.monotonic() >= until:
            raise AssertionError("后台操作未如期完成")
        root.update()
        time.sleep(.01)
    root.update_idletasks()


class WindowTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.samples = Samples(Path(temp.name).resolve())
        self.root = tk.Tk()
        self.root.withdraw()
        self.errors = []
        self.root.report_callback_exception = lambda *args: self.errors.append(args)
        self.release = threading.Event()
        self.entered = threading.Event()
        self.messages = []
        self.store = Mock()
        self.store.load.side_effect = AssertionError("概览不能读取凭据")
        self.planner, self.confirm, self.open_file, self.review = (Mock() for _ in range(4))
        self.app = BoardGuardDesktopApp(
            self.root, env={}, credential_store=self.store, defer_model_credentials=True,
            snapshot_reader=self.samples, on_close_blocked=self.messages.append,
            planner_fn=self.planner, confirm_execute_fn=self.confirm, open_candidate_fn=self.open_file,
            review_fn=self.review,
        )
        self.owner = self.app.overview
        self.d = self.app.open_overview_dialog()
        self.d.window.withdraw()
        self.root.update()

    def tearDown(self):
        self.release.set()
        try:
            self.idle()
            self.assertEqual(self.errors, [])
        finally:
            self.root.destroy()

    def idle(self):
        wait_for(self.root, lambda: not self.owner.busy)

    def load(self, path=None):
        self.d.path.set(str(path or self.samples.a))
        self.assertTrue(self.d.read())
        self.idle()
        self.assertIsNotNone(self.d.view, self.d.status["text"])

    def query(self, kind, key):
        self.d.kind.set(kind)
        self.d.key.set(key)
        self.assertTrue(self.d.search())
        self.idle()
        return body(self.d.results)

    def block(self, _):
        self.entered.set()
        if not self.release.wait(5):
            raise AssertionError("未收到测试释放信号")

    def assert_empty(self):
        self.assertIsNone(self.d.view)
        for box in (self.d.results, self.d.sources, self.d.objects):
            self.assertEqual(body(box), "")
        for label in self.d.metrics.values():
            self.assertEqual(label["text"], "—")
        self.assertEqual(str(self.d.query_btn["state"]), "disabled")

    def test_no_key_explicit_read_counts_connections_evidence_and_exact_queries(self):
        self.assertIn("未选择", self.d.status["text"])
        self.assertFalse(self.d.read())
        self.app.project_var.set(str(self.samples.a))
        self.assertIs(self.d, self.app.open_overview_dialog())
        self.assertEqual(self.d.path.get(), str(self.samples.a))
        self.assertEqual(self.samples.calls, [])
        with (patch("boardguard.desktop.app.DeepSeekClient") as deepseek,
              patch("boardguard.desktop.app.OpenAICompatibleClient") as custom):
            self.d.read_btn.invoke()
            self.idle()
            self.assertIn("静态快照", self.d.status["text"])
            self.assertIn("信号采集板", self.d.status["text"])
            self.assertIn("接口页", body(self.d.summary))
            self.assertEqual([str(m["text"]) for m in self.d.metrics.values()], ["4", "3", "6", "7", "3"])
            self.assertIn("1 个焊盘没有网络名", body(self.d.summary))
            self.assertIn("图形", body(self.d.objects))
            self.assertIn("孤立标记", body(self.d.objects))
            self.assertIn("焊盘 未知", body(self.d.objects))
            self.assertIn("缺少唯一标识", body(self.d.objects))
            self.assertEqual(self.d.archive.get(), str(self.d.view.snapshot.archive))
            result = self.query("part", "U12")
            for fragment in ("ADC-样本", "sku-测量模块", "QFN-示例", "OUT", "A1、A2", "P8", "空网名"):
                self.assertIn(fragment, result)
            self.assertNotIn("D5", result)
            self.assertIn("symbol/sym:1", body(self.d.sources))
            self.assertIn("land/A2", body(self.d.sources))
            self.assertIn("symbol/conn:A", body(self.d.sources))
            self.assertNotIn("symbol/conn:B", body(self.d.sources))
            result = self.query("net", "采样/信号")
            self.assertIn("2 个引脚  /  3 个焊盘", result)
            self.assertIn("P8", result)
            self.assertIn("U12", result)
            self.assertNotIn("ADC-样本", result)
            self.assertIn("证据不足", self.query("part", "标记8"))
            self.assertIn("孤立标记", body(self.d.results))
            self.assertIn("未找到", self.query("part", "u12"))
            self.assertIn("未找到", self.query("net", "不存在"))
            self.d.key.set("  ")
            self.assertFalse(self.d.search())
            self.assertNotIn("未找到", body(self.d.results))
            for fn in (self.store.load, self.planner, self.confirm, self.open_file, self.review, deepseek, custom):
                fn.assert_not_called()
        self.assertEqual(len(self.samples.calls), 1)
        self.assertNotEqual(self.samples.calls[0][1], threading.get_ident())

    def test_switch_same_ref_long_path_resize_scroll_and_independent_selection(self):
        self.app.project_var.set(str(self.samples.a))
        self.load()
        old = self.d.view.snapshot
        self.query("part", "U12")
        with patch("boardguard.desktop.overview_dialog.filedialog.askopenfilename",
                   return_value=str(self.samples.b)):
            self.d.browse()
        self.assert_empty()
        self.assertFalse(old.recheck(self.samples.a))
        self.assertEqual(self.app.project_var.get(), str(self.samples.a))
        self.assertEqual(self.d.entry.get(), str(self.samples.b))
        self.assertTrue(self.d.read())
        self.idle()
        result = self.query("part", "U12")
        self.assertNotIn("ADC-样本", result)
        self.assertIn("供应商料号  未知", result)
        self.assertIn("像素焊盘-128", result)
        self.assertLess(result.index("像素焊盘-99"), result.index("像素焊盘-128"))
        self.assertIn("128 个引脚", self.query("net", "公共端"))
        self.d.window.attributes("-alpha", 0.0)
        self.d.window.deiconify()
        for size in ("760x540", "920x668"):
            self.d.window.geometry(size)
            self.root.update()
            for widget in (self.d.entry, self.d.read_btn, self.d.query_btn, self.d.results):
                self.assertGreater(widget.winfo_width(), 5)
                for axis in ("x", "y"):
                    end = (widget.winfo_rootx() - self.d.window.winfo_rootx() + widget.winfo_width()
                           if axis == "x" else widget.winfo_rooty() - self.d.window.winfo_rooty() + widget.winfo_height())
                    self.assertLessEqual(end, self.d.window.winfo_width() if axis == "x" else self.d.window.winfo_height())
            self.d.results.yview_moveto(1)
            self.root.update()
            self.assertGreater(self.d.results.yview()[0], 0)
        self.d.main_btn.invoke()
        self.assert_empty()
        self.assertEqual(self.d.path.get(), str(self.samples.a))
        self.load()
        self.app.project_var.set(str(self.samples.b))
        self.assert_empty()
        self.assertEqual(self.d.path.get(), str(self.samples.b))
        self.app.project_var.set("")
        self.assertFalse(self.d.read())
        self.assertIn("未选择", self.d.status["text"])

    def test_stale_before_query_and_periodic_recheck(self):
        self.load()
        self.query("net", "地")
        (self.samples.a.parent / "额外").write_bytes(b"x")
        self.query("part", "U12")
        self.assert_empty()
        self.assertIn("已过期", self.d.status["text"])
        self.load(self.samples.b)
        self.samples.b.unlink()
        self.owner.next_check = 0
        self.owner.poll()
        self.idle()
        self.assert_empty()
        self.assertIn("已过期", self.d.status["text"])

    def test_refresh_clears_immediately_and_failure_never_reuses_data(self):
        for error, status in ((RuntimeError("不应显示的原始输出"), "读取失败"),
                              (BoardGuardError("NET_MISMATCH", "细节"), "证据不足")):
            self.samples.hook = lambda _: None
            self.load()
            self.query("part", "U12")
            self.samples.hook = Mock(side_effect=error)
            self.assertTrue(self.d.read())
            self.assert_empty()
            self.assertIn("正在读取", self.d.status["text"])
            self.idle()
            self.assert_empty()
            self.assertIn(status, self.d.status["text"])
            self.assertNotIn("原始输出", body(self.d.summary))
            self.assertEqual(str(self.d.read_btn["state"]), "normal")

    def test_late_capture_after_switch_away_and_back_is_never_visible(self):
        self.samples.hook = self.block
        self.d.path.set(str(self.samples.a))
        self.assertTrue(self.d.read())
        self.assertTrue(self.entered.wait(2))
        self.d.path.set(str(self.samples.b))
        self.d.path.set(str(self.samples.a))
        self.assert_empty()
        self.assertFalse(self.d.read())
        self.release.set()
        self.idle()
        self.assert_empty()
        self.load(self.samples.b)

    def test_close_reopen_keeps_exclusion_and_preserves_plan(self):
        from tests.test_phase_a_unit import _create_synthetic_project
        from tests.test_phase_b2_desktop import _make_fake_r2_planner

        project = _create_synthetic_project(self.samples.root / "改版基线")
        self.app.project_var.set(str(project / "demo.eprj3"))
        self.app.task_text.insert("1.0", "只在原理图 R2 的现有说明末尾追加 [B2测试]，其余保持原样。")
        self.store.load.side_effect = None
        self.store.load.return_value = None
        counter = {"plan_runs": 0}
        self.app.planner_fn = _make_fake_r2_planner(self.samples.root, counter)
        self.assertTrue(self.app.start_planning())
        wait_for(self.root, lambda: not self.app._running)
        pending = self.app._pending_plan
        self.assertIsNotNone(pending)
        task = Path(pending["task_dir"])
        saved = (task / "03_plan.json").read_bytes()
        signature = self.app._plan_input_signature
        original = body(self.app.new_value_text)
        review = self.app.open_review_dialog()
        review.window.withdraw()
        self.samples.hook = self.block
        self.d.path.set(str(self.samples.b))
        self.assertTrue(self.d.read())
        self.assertTrue(self.entered.wait(2))
        self.assertFalse(self.d.read())
        self.assertFalse(review.start_review())
        self.d.window.destroy()
        self.d = self.app.open_overview_dialog()
        self.d.window.withdraw()
        review.window.destroy()
        review = self.app.open_review_dialog()
        review.window.withdraw()
        for widget in (self.d.read_btn, self.app.confirm_btn, self.app.generate_btn, review.start_btn):
            self.assertEqual(str(widget["state"]), "disabled")
        self.assertFalse(self.d.read())
        self.assertFalse(self.app.start_planning())
        self.assertFalse(self.app.confirm_and_execute())
        self.assertFalse(self.app.open_candidate_project())
        self.assertFalse(review.start_review())
        self.assertFalse(self.app._on_close_request())
        self.assertIn("采集", self.messages[-1])
        self.release.set()
        self.idle()
        self.assert_empty()
        self.assertEqual(len(self.samples.calls), 1)
        self.assertIs(self.app._pending_plan, pending)
        self.assertEqual(self.app._plan_input_signature, signature)
        self.assertEqual(self.app.plan_status_var.get(), "等待确认")
        for widget in (self.d.read_btn, self.app.confirm_btn, self.app.generate_btn, review.start_btn):
            self.assertEqual(str(widget["state"]), "normal")
        self.load()
        self.assertIs(self.app._pending_plan, pending)
        self.assertEqual(counter["plan_runs"], 1)
        self.assertEqual(body(self.app.new_value_text), original)
        self.assertEqual((task / "03_plan.json").read_bytes(), saved)
        self.assertFalse((task / "04_confirmation.json").exists())
        self.assertFalse((task / "05_execution.json").exists())
        for fn in (self.confirm, self.open_file, self.review):
            fn.assert_not_called()

    def test_cancel_file_picker_and_thread_start_failure(self):
        self.load()
        saved = self.d.view
        with patch("boardguard.desktop.overview_dialog.filedialog.askopenfilename", return_value=""):
            self.d.browse()
        self.assertIs(self.d.view, saved)
        with patch.object(threading.Thread, "start", side_effect=RuntimeError):
            self.assertFalse(self.d.read())
        self.assert_empty()
        self.assertFalse(self.app._eda_busy())
        self.assertIn("读取失败", self.d.status["text"])
        self.load()

    def test_eligible_candidate_remains_available_after_capture(self):
        from tests.test_phase_a_unit import _create_synthetic_project
        from tests.test_phase_b2_desktop import _build_synthetic_verified_result

        project = _create_synthetic_project(self.samples.root / "候选基线")
        audit = _build_synthetic_verified_result(self.samples.root / "已完成", project)["summary"]
        self.app._last_audit_summary = audit
        self.app._sync_action_buttons()
        self.assertEqual(str(self.app.open_candidate_btn["state"]), "normal")
        self.samples.hook = self.block
        self.d.path.set(str(self.samples.a))
        self.assertTrue(self.d.read())
        self.assertTrue(self.entered.wait(2))
        self.assertFalse(self.app.open_candidate_project())
        self.assertEqual(str(self.app.open_candidate_btn["state"]), "disabled")
        self.open_file.assert_not_called()
        self.release.set()
        self.idle()
        self.assertIs(self.app._last_audit_summary, audit)
        self.assertEqual(str(self.app.open_candidate_btn["state"]), "normal")

    def test_closed_window_does_not_hide_unconfirmed_session(self):
        def unconfirmed(snapshot):
            self.block(snapshot)
            raise BoardGuardError("CLOSE_UNCONFIRMED", "模拟关闭回执缺失")

        self.samples.hook = unconfirmed
        self.d.path.set(str(self.samples.a))
        self.assertTrue(self.d.read())
        self.assertTrue(self.entered.wait(2))
        self.d.window.destroy()
        self.release.set()
        self.idle()
        self.assertIn("会话", self.app.overview_notice["text"])
        self.assertFalse(self.app.start_planning())
        self.assertFalse(self.app.open_review_dialog().start_review())
        self.d = self.app.open_overview_dialog()
        self.assertFalse(self.d.read())
        self.assertIn("重启", self.d.activity["text"])
        self.assert_empty()

    def test_query_edited_before_completion_and_after_error(self):
        self.load()
        snapshot = self.d.view.snapshot
        actual = snapshot.query

        def slow(request):
            if request["op"] == "part":
                self.block(request)
            return actual(request)

        with patch.object(snapshot, "query", slow):
            self.d.key.set("U12")
            self.assertTrue(self.d.search())
            self.assertTrue(self.entered.wait(2))
            self.d.key.set("P8")
            self.d.key.set("U12")  # 即使改回原文，编辑前的查询也已取消。
            self.release.set()
            self.idle()
            self.assertNotIn("ADC-样本", body(self.d.results))
            self.assertNotIn("sample-a", body(self.d.sources))
        self.assertIn("sku-排针", self.query("part", "P8"))
        with patch.object(snapshot, "recheck", side_effect=OSError):
            self.assertTrue(self.d.search())
            self.idle()
            self.assert_empty()
            self.assertIn("失败", self.d.status["text"])
        self.load()

    def test_actual_review_and_main_workers_prevent_capture(self):
        self.d.path.set(str(self.samples.a))
        review = self.app.open_review_dialog()
        review.window.withdraw()

        def review_work(**kwargs):
            self.block(None)
            return {"verdict": "UNKNOWN"}

        self.review.side_effect = review_work
        self.assertTrue(review.start_review())
        self.assertTrue(self.entered.wait(2))
        self.assertFalse(self.d.read())
        self.assertFalse(self.app.start_planning())
        self.release.set()
        wait_for(self.root, lambda: not review._running)
        self.entered.clear()
        self.release.clear()
        self.store.load.side_effect = None
        self.store.load.return_value = None
        self.app.project_var.set(str(self.samples.a))
        self.app.task_text.insert("1.0", "离线模拟")

        def planner_work(**kwargs):
            self.block(None)
            return {"status": "READONLY_QUERY_COMPLETED"}

        self.planner.side_effect = planner_work
        self.assertTrue(self.app.start_planning())
        self.assertTrue(self.entered.wait(2))
        self.assertFalse(self.d.read())
        self.assertFalse(review.start_review())
        self.assertEqual(self.samples.calls, [])
        self.release.set()
        wait_for(self.root, lambda: not self.app._running)
        self.load()

    def test_query_runs_off_thread_and_switch_discards_response(self):
        self.load()
        seen = []
        snapshot = self.d.view.snapshot
        actual = snapshot.recheck

        def slow(path):
            seen.append(threading.get_ident())
            self.block(path)
            return actual(path)

        with patch.object(snapshot, "recheck", slow):
            self.d.key.set("U12")
            self.assertTrue(self.d.search())
            self.assertTrue(self.entered.wait(2))
            self.d.path.set(str(self.samples.b))
            self.release.set()
            self.idle()
            self.assert_empty()
        self.assertNotIn(threading.get_ident(), seen)
        self.load(self.samples.b)


class StartupTests(unittest.TestCase):
    def test_desktop_entry_with_formal_reader_is_local_without_credentials(self):
        from boardguard.desktop import app

        with TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            index, client = make_fixture(folder / "输入")
            windows = []
            status = []
            original = app.BoardGuardDesktopApp

            def create(root, **kwargs):
                root.withdraw()
                desktop = original(root, **kwargs)
                windows.append(desktop)
                return desktop

            def check(root):
                desktop = windows[0]
                desktop.open_overview_btn.invoke()
                dialog = desktop.overview.dialog
                self.assertEqual(client.calls, [])
                dialog.read_btn.invoke()
                wait_for(root, lambda: not desktop.overview.busy)
                self.assertEqual(dialog.view.names["工程"], "传感器")
                self.assertIn("原理", body(dialog.summary))
                dialog.key.set("X7")
                dialog.query_btn.invoke()
                wait_for(root, lambda: not desktop.overview.busy)
                self.assertIn("sku-传感器0", body(dialog.results))
                self.assertIn("raw.json", body(dialog.sources))
                status.append(desktop._on_close_request())

            with (patch.object(app, "BoardGuardDesktopApp", create),
                  patch.object(app, "_enable_windows_dpi_awareness"),
                  patch.object(app, "WindowsCredentialStore") as store,
                  patch.object(app, "ModelSettingsStore") as settings,
                  patch.object(app, "DeepSeekClient") as model,
                  patch.object(app, "OpenAICompatibleClient") as other,
                  patch.object(app.tk.Tk, "mainloop", check),
                  patch.object(_session, "resolve_cli", return_value="fake"),
                  patch.object(_session, "_execute", client),
                  patch("boardguard.adapters.engineering_snapshot._files.get_default_archive_root",
                        return_value=folder / "归档")):
                settings.return_value.load.return_value = {}
                with patch.object(app.os.environ, "get", wraps=app.os.environ.get) as env_get:
                    self.assertEqual(app.main(["--project", str(index)]), 0)
                    self.assertNotIn(app.API_KEY_ENV_NAME, [c.args[0] for c in env_get.call_args_list])
                store.return_value.load.assert_not_called()
                model.assert_not_called()
                other.assert_not_called()
                self.assertEqual(status, [True])


if __name__ == "__main__":
    unittest.main()
