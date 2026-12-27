"""本地工程概览。主窗口管理任务寿命，子窗口只持有当前选择和结果。"""

from functools import partial
import queue
import threading
from time import monotonic
import tkinter as tk
from tkinter import filedialog, ttk

from boardguard.core.errors import BoardGuardError
from boardguard.core.paths import get_default_archive_root
from boardguard.desktop import overview_text as display
from boardguard.workflow.overview import read_overview

_BG = "#F3F6FA"
_INK = "#172B41"
_MUTED = "#50647B"
_ACCENT = "#07695F"
_WARN = "#994507"
_FONT = "Microsoft YaHei UI"
_CHECK_INTERVAL = 10
_SESSION_ERRORS = {"CLOSE_UNCONFIRMED", "SESSION_MISMATCH", "DUPLICATE_SESSION",
                   "AMBIGUOUS_NEW_SESSION", "OPEN_MISMATCH"}


def _run(work, results):
    # 工作线程只接收普通数据和只读操作，不保留窗口或把异常栈交给 Tk。
    try:
        results.put((work(), None, None))
    except BoardGuardError as exc:
        results.put((None, exc.code, exc.details.get("archive")))
    except Exception:
        results.put((None, "READ_ERROR", None))


class OverviewController:
    """与主窗共用事件轮询。关闭子窗只撤销显示资格，不能提前释放正在执行的采集。"""

    def __init__(self, app, reader, qa_client_factory=None):
        self.app = app
        self.reader = reader
        self.qa_client_factory = qa_client_factory
        self.generation = 0
        self.qa_job = None
        self.dialog = None
        self._worker = None
        self._results = queue.SimpleQueue()
        self._action = None
        self._token = None
        self.next_check = 0
        self.session_warning = False

    @property
    def capturing(self):
        return self._action == "read"

    @property
    def asking(self):
        return self.qa_job is not None and not self.qa_job.cancelled.is_set()

    def model_changed(self, *_):
        if self.dialog and self.dialog.qa:
            self.dialog.qa.reset("模型设置已变化，请重新预览。")

    @property
    def busy(self):
        return self._worker is not None

    def open(self):
        if self.dialog is None:
            self.dialog = OverviewDialog(self)
        window = self.dialog.window
        window.deiconify()
        window.lift()
        self.sync_buttons()
        return self.dialog

    def sync_buttons(self):
        if self.dialog is not None:
            self.dialog.sync_buttons()

    def start(self, action, work):
        if self.busy or (action == "read" and self.app._eda_busy(include_qa=False)):
            return False
        self._action, self._token = action, self.dialog.token
        try:
            self._worker = threading.Thread(target=_run, args=(work, self._results),
                                            name="BoardGuard-overview", daemon=False)
            self._worker.start()
        except RuntimeError:
            self._worker = self._action = self._token = None
            self.dialog.failed("THREAD_ERROR")
            return False
        if self.capturing:
            self.app._sync_action_buttons()
        else:
            self.sync_buttons()
        return True

    def poll(self):
        dialog = self.dialog
        job = self.qa_job
        if self.asking and job.worker.is_alive() and monotonic() >= job.deadline:
            job.cancelled.set()
            if dialog and dialog.qa:
                dialog.qa.timed_out()
        if job and job.cancelled.is_set() and self._action != "qa_check":
            # 不在销毁窗口的回调里刷新其他控件。过期线程无法再发起下一轮或领取答案。
            job = self.qa_job = None
            self.app._sync_action_buttons()
        if not self.busy:
            if job and not job.worker.is_alive():
                job.worker.join()
                # 问答结束至主窗消费之间也可能换图或改盘。再异步核对一次，仍不锁住界面。
                if self.asking and dialog and dialog.view and dialog.qa:
                    if self.start("qa_check", partial(dialog.view.check_current, dialog.path.get().strip())):
                        return
                self.qa_job = None
                self.app._sync_action_buttons()
            if dialog and dialog.view and monotonic() >= self.next_check:
                self.start("check", partial(dialog.view.check_current, dialog.path.get().strip()))
            return
        if self._worker.is_alive():
            return
        self._worker.join()
        action, token = self._action, self._token
        self._worker = self._action = self._token = None
        self.next_check = monotonic() + _CHECK_INTERVAL
        result, error, archive = self._results.get_nowait()
        # 即便原窗口已关闭，也不能忽略采集器明确报告的会话异常。不要猜测或强关任何会话。
        if action == "read" and error in _SESSION_ERRORS:
            self.session_warning = True
        try:
            if not dialog or token is not dialog.token:
                if action == "read" and result is not None:
                    result.snapshot.invalidate()
            elif error:
                dialog.failed(error, archive)
            elif action == "read":
                dialog.loaded(result)
            elif action == "query":
                dialog.show_query(*result)
            elif action == "qa_check" and self.asking and dialog.qa:
                dialog.qa.finish(self.qa_job)
        finally:
            if action == "qa_check":
                self.qa_job = None
            if action in ("read", "qa_check"):
                self.app._sync_action_buttons()
            else:
                self.sync_buttons()


def _page(notebook, name):
    frame = tk.Frame(notebook, bg="white")
    notebook.add(frame, text=f"  {name}  ")
    return _text_box(frame)


def _text_box(frame):
    box = tk.Text(frame, wrap="char", bg="white", fg=_INK, font=(_FONT, 10), padx=16, pady=10,
                  relief="flat", width=1, height=1, spacing1=3, spacing2=3, spacing3=4,
                  state="disabled", cursor="arrow")
    scroll = ttk.Scrollbar(frame, command=box.yview)
    scroll.pack(side="right", fill="y")
    box.configure(yscrollcommand=scroll.set)
    box.pack(fill="both", expand=True)
    box.tag_configure("title", font=(_FONT, 13, "bold"))
    box.tag_configure("warn", font=(_FONT, 12, "bold"), foreground=_WARN)
    box.tag_configure("head", font=(_FONT, 10, "bold"), foreground=_ACCENT, spacing1=9)
    box.tag_configure("hint", font=(_FONT, 9), foreground=_MUTED)
    return box


def _render(box, rows):
    box.configure(state="normal")
    box.delete("1.0", "end")
    for tag, text in rows:
        box.insert("end", text + "\n", (tag,))
    box.configure(state="disabled")
    box.yview_moveto(0)


class OverviewDialog:
    def __init__(self, controller):
        self.controller = controller
        self.main_path = controller.app.project_var
        self.window = win = tk.Toplevel(controller.app.root)
        win.title("BoardGuard · 工程概览与本地查询")
        win.configure(bg=_BG)
        self.view = None
        self.qa = None
        self.path = tk.StringVar(win, self.main_path.get().strip())
        self.archive = tk.StringVar(win)
        self.key = tk.StringVar(win)
        self.kind = tk.StringVar(win, "part")
        self._build()
        win.minsize(700, 480)
        win.geometry(f"{min(1040, win.winfo_screenwidth()-60)}x{min(820, win.winfo_screenheight()-100)}")
        self._reset()
        self.entry.bind("<Configure>", lambda _: self._show_filename())
        self._traces = [(var, var.trace_add("write", callback)) for var, callback in (
            (self.main_path, self.use_main), (self.path, self._reset),
            (self.key, self._clear_query), (self.kind, self._clear_query),
        )]
        win.bind("<Destroy>", self._destroy, add="+")
        win.protocol("WM_DELETE_WINDOW", self.window.destroy)

    def _build(self):
        body = tk.Frame(self.window, bg=_BG, padx=16, pady=12)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(5, weight=1)

        top = tk.Frame(body, bg=_BG)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        tk.Label(top, text="工程概览", font=(_FONT, 15, "bold"), fg=_INK, bg=_BG).pack(side="left")
        tk.Label(top, text="本地查询无需密钥", fg=_ACCENT, bg=_BG,
                 font=(_FONT, 10)).pack(side="left", padx=12)
        self.qa_btn = ttk.Button(top, text="AI 工程问答…", command=self.open_qa)
        self.qa_btn.pack(side="right", padx=(8, 0))
        self.activity = tk.Label(top, bg=_BG, fg=_WARN, font=(_FONT, 9))
        self.activity.pack(side="right")

        files = tk.Frame(body, bg=_BG)
        files.grid(row=1, column=0, sticky="ew")
        files.columnconfigure(0, weight=1)
        self.entry = ttk.Entry(files, textvariable=self.path, width=10)
        self.entry.grid(row=0, column=0, sticky="ew")
        self.main_btn = ttk.Button(files, text="用主窗口工程", command=self.use_main)
        self.main_btn.grid(row=0, column=1, padx=(8, 0))
        ttk.Button(files, text="另选工程…", command=self.browse).grid(row=0, column=2, padx=6)
        self.read_btn = ttk.Button(files, text="读取工程", style="Primary.TButton", command=self.read)
        self.read_btn.grid(row=0, column=3)
        self.status = tk.Label(body, anchor="w", width=1, font=(_FONT, 10, "bold"), bg=_BG)
        self.status.grid(row=2, column=0, sticky="ew", pady=(8, 6))

        strip = tk.Frame(body, bg="#DCE6EB", padx=1, pady=1)
        strip.grid(row=3, column=0, sticky="ew")
        self.metrics = {}
        for i, (key, name) in enumerate(display.METRICS):
            strip.columnconfigure(i, weight=1, uniform="metric")
            tile = tk.Frame(strip, bg="white", pady=6)
            tile.grid(row=0, column=i, sticky="ew", padx=(1 if i else 0, 0))
            self.metrics[key] = tk.Label(tile, fg=_ACCENT, bg="white", font=(_FONT, 16, "bold"))
            self.metrics[key].pack()
            tk.Label(tile, text=name, fg=_MUTED, bg="white", font=(_FONT, 9)).pack()

        find = tk.Frame(body, bg=_BG)
        find.grid(row=4, column=0, sticky="ew", pady=8)
        find.columnconfigure(2, weight=1)
        for i, (label, value) in enumerate((("器件位号", "part"), ("网络名称", "net"))):
            tk.Radiobutton(find, text=label, value=value, variable=self.kind, bg=_BG, fg=_INK,
                           font=(_FONT, 10)).grid(row=0, column=i, padx=(0, 8))
        self.search_entry = ttk.Entry(find, textvariable=self.key, width=10)
        self.search_entry.grid(row=0, column=2, sticky="ew")
        self.search_entry.bind("<Return>", lambda _: self.search())
        self.query_btn = ttk.Button(find, text="本地查询", command=self.search)
        self.query_btn.grid(row=0, column=3, padx=8)
        tk.Label(find, text="区分大小写", bg=_BG, fg=_MUTED, font=(_FONT, 9)).grid(row=0, column=4)

        self.tabs = ttk.Notebook(body)
        self.tabs.grid(row=5, column=0, sticky="nsew")
        self.summary = _page(self.tabs, "概览说明")
        self.results = _page(self.tabs, "查询结果")
        self.objects = _page(self.tabs, "未关联对象")
        self.sources = _page(self.tabs, "数据来源")

        footer = tk.Frame(body, bg=_BG)
        footer.grid(row=6, column=0, sticky="ew", pady=(10, 0))
        tk.Label(footer, text="读取会在本机保留工程副本和证据", font=(_FONT, 9),
                 fg=_MUTED, bg=_BG).pack(side="left", padx=(0, 8))
        ttk.Entry(footer, textvariable=self.archive, width=1, state="readonly").pack(fill="x", expand=True)

    def _destroy(self, event):
        if event.widget is self.window:
            for var, trace in self._traces:
                var.trace_remove("write", trace)
            self.controller.dialog = None
            self._discard()

    def _discard(self):
        self.token = object()
        self.controller.generation += 1
        if self.qa:
            self.qa.window.destroy()
        if self.view:
            self.view.snapshot.invalidate()
            self.view = None

    def open_qa(self):
        from boardguard.desktop.qa_dialog import QuestionDialog
        if not self.view:
            return None
        if not self.qa:
            self.qa = QuestionDialog(self)
        self.qa.window.deiconify()
        self.qa.window.lift()
        self.qa.entry.focus_set()
        return self.qa

    def _show_filename(self):
        if self.window.focus_get() != self.entry:
            self.entry.xview_moveto(1)

    def use_main(self, *_):
        self.path.set(self.main_path.get().strip())

    def browse(self):
        selected = filedialog.askopenfilename(
            parent=self.window, title="选择本地工程索引", filetypes=[("嘉立创工程", "*.eprj3")])
        if selected and self.controller.dialog is self:
            self.path.set(selected)

    def _reset(self, *_):
        self._discard()
        self.key.set("")
        self._request = None
        self.archive.set(str(get_default_archive_root()))
        self.read_btn.configure(text="读取工程")
        for metric in self.metrics.values():
            metric.configure(text="—")
        self.tabs.select(0)
        for i in (1, 2, 3):
            self.tabs.tab(i, state="disabled")
        self.tabs.tab(2, text="  未关联对象  ")
        for box in (self.results, self.objects, self.sources):
            _render(box, [])
        _render(self.summary, display.INTRO)
        self.status.configure(text="待读取  ·  仅查看已保存的版本" if self.path.get().strip()
                              else "未选择工程  ·  请选择本地 .eprj3 文件", fg=_MUTED)
        self._show_filename()
        self.sync_buttons()

    def sync_buttons(self):
        owner = self.controller
        blocked = owner.app._eda_busy(include_qa=False)
        available = not blocked and not owner.busy and self.path.get().strip()
        self.read_btn.configure(state="normal" if available else "disabled")
        self.main_btn.configure(state="normal" if self.main_path.get().strip() else "disabled")
        self.search_entry.configure(state="normal" if self.view else "disabled")
        self.query_btn.configure(state="normal" if self.view and not owner.busy else "disabled")
        self.qa_btn.configure(state="normal" if self.view else "disabled")
        if self.qa:
            self.qa.sync_buttons()
        notice = ""
        if owner.session_warning:
            notice = "会话未核实，请检查嘉立创后重启工作台"
        elif owner.capturing:
            notice = "采集结束前请勿退出主程序"
        elif owner.busy:
            notice = "正在核对本地版本…"
        elif blocked:
            notice = "改版或审查进行中，结束后可读取"
        self.activity.configure(text=notice)

    def read(self):
        path = self.path.get().strip()
        if not path or self.controller.app._eda_busy(include_qa=False) or self.controller.busy:
            return False
        self._reset()
        self.entry.xview_moveto(1)
        self.status.configure(text="正在读取  ·  核对已保存的工程和隔离副本，请稍候…", fg="#185ABD")
        _render(self.summary, [
            ("title", "正在采集原理图和 PCB"),
            ("body", "工程较大时可能需要一些时间。切换工程或关闭此窗口会丢弃本次结果，后台仍需完成会话清理。"),
        ])
        return self.controller.start("read", partial(read_overview, path, reader=self.controller.reader))

    def loaded(self, view):
        self.view = view
        self.archive.set(str(view.snapshot.archive))
        self.entry.xview_moveto(1)
        self.status.configure(
            text=f"读取成功  ·  已保存的静态快照    {view.captured_at:%Y-%m-%d %H:%M:%S}    |    {view.names['工程']}",
            fg=_ACCENT,
        )
        self.read_btn.configure(text="刷新概览")
        for key, metric in self.metrics.items():
            metric.configure(text=str(view.counts[key]))
        for i in (1, 2, 3):
            self.tabs.tab(i, state="normal")
        self.tabs.tab(2, text=f"  未关联对象  {len(view.unbound)}  ")
        _render(self.summary, display.summary(view))
        _render(self.objects, display.unbound(view))
        self._clear_query()

    def _clear_query(self, *_):
        if not self.view:
            return
        self._request = None
        _render(self.results, [("head", "输入完整位号或网络名，按回车查询。")])
        _render(self.sources, display.sources(self.view))

    def search(self):
        if not self.view or self.controller.busy:
            return False
        self._clear_query()
        self.tabs.select(1)
        key = self.key.get().strip()
        if not key or not key.isprintable():
            _render(self.results, [("warn", "请输入完整位号或网络名称。")])
            return False
        self._request = self.kind.get(), key
        _render(self.results, [("head", "正在复核磁盘版本并查询…")])
        return self.controller.start("query", partial(
            display.lookup_text, self.view, self.path.get().strip(), *self._request,
        ))

    def show_query(self, rows, evidence):
        if self._request is not None:
            _render(self.results, rows)
            _render(self.sources, evidence + display.sources(self.view))

    def failed(self, code, archive=None):
        if not archive and self.view:
            archive = self.view.snapshot.archive
        self._reset()
        if archive:
            self.archive.set(str(archive))
        if code in ("STALE_SNAPSHOT", "INPUT_CHANGED", "MANIFEST_MISMATCH", "CONTEXT_UNAVAILABLE",
                    "CONTEXT_CHANGED", "NO_CONTEXT"):
            title, hint = "数据已过期", "工程已变化或无法复核。请确认已保存，再重新读取。"
        elif code in ("CLI_FAILED", "CLI_NOT_FOUND", "SNAPSHOT_READ_FAILED", "READ_ERROR", "THREAD_ERROR"):
            title, hint = "读取失败", "请检查工程路径、文件权限和本机嘉立创专业版命令行工具，再重试。"
        elif code in _SESSION_ERRORS:
            title, hint = "证据不足", "无法确认嘉立创会话归属或关闭状态。已暂停本工作台的 EDA 操作，请检查客户端和本地证据后重启工作台。"
        elif code in ("UNSUPPORTED_PROJECT", "INVALID_INDEX", "LOCAL_ABSOLUTE_PATH_REQUIRED", "NONLOCAL_DRIVE"):
            title, hint = "读取失败", "请选择本机单板、单页、单 PCB 文件夹工程的 .eprj3 完整路径。"
        else:
            title, hint = "证据不足", "工程记录缺失、冲突或超出读取范围。请核对原理图和 PCB，保存后重读。"
        self.status.configure(text=f"{title}  ·  {code}", fg=_WARN)
        _render(self.summary, [("warn", title), ("body", hint),
                               ("hint", "已清除上次结果。本次不能确定工程数量或电气状态。")])
