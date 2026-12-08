"""BoardGuard 桌面「审查已有改版」独立审查小窗口（Tkinter/ttk，无需 DeepSeek 密钥）。"""

import json
import os
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from boardguard.core.errors import BoardGuardError
from boardguard.workflow.review import DEFAULT_RULES_DIR, run_standalone_review

REVIEW_STAGE_LABELS = {
    "idle": ("空闲", "#4B5563"),
    "validating": ("校验输入", "#1D4ED8"),
    "reviewing": ("审查中", "#1D4ED8"),
    "review_pass": ("审查通过", "#047857"),
    "review_fail": ("审查未通过", "#B91C1C"),
    "review_unknown": ("证据不足", "#B45309"),
    "inputs_changed": ("待重新审查", "#B45309"),
    "input_error": ("输入有误", "#B91C1C"),
}

INPUT_VALIDATION_CODES = frozenset(
    {
        "INVALID_BASELINE_PATH",
        "INVALID_CANDIDATE_PATH",
        "INVALID_RULE_FILE",
        "INVALID_OUTPUT_DIR",
    }
)


def show_json_report_window(parent, report_path, existing_window=None):
    """通用只读 JSON 验收报告弹窗，供主窗口与独立审查窗口共用。"""
    if existing_window is not None:
        try:
            if existing_window.winfo_exists():
                existing_window.destroy()
        except tk.TclError:
            pass

    path = Path(report_path)
    win = tk.Toplevel(parent)
    win.title(f"独立验收报告 · {path.name}")
    win.geometry("760x560")
    win.configure(bg="#FFFFFF")

    top = ttk.Frame(win, padding=(10, 8))
    top.pack(fill=tk.X)
    ttk.Label(top, text=str(path), style="Hint.TLabel").pack(side=tk.LEFT, fill=tk.X, expand=True)
    if hasattr(os, "startfile"):
        ttk.Button(top, text="用系统打开", command=lambda p=str(path): os.startfile(p)).pack(side=tk.RIGHT, padx=(8, 0))
    ttk.Button(top, text="关闭", command=win.destroy).pack(side=tk.RIGHT)

    body = ttk.Frame(win, padding=(10, 0, 10, 10))
    body.pack(fill=tk.BOTH, expand=True)
    body.columnconfigure(0, weight=1)
    body.rowconfigure(0, weight=1)

    text = tk.Text(body, wrap=tk.NONE, font=("Consolas", 10), bg="#F9FAFB", fg="#111827")
    ybar = ttk.Scrollbar(body, orient=tk.VERTICAL, command=text.yview)
    xbar = ttk.Scrollbar(body, orient=tk.HORIZONTAL, command=text.xview)
    text.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)
    text.grid(row=0, column=0, sticky="nsew")
    ybar.grid(row=0, column=1, sticky="ns")
    xbar.grid(row=1, column=0, sticky="ew")

    try:
        raw_text = path.read_text(encoding="utf-8")
        formatted = json.dumps(json.loads(raw_text), ensure_ascii=False, indent=2)
    except Exception:
        formatted = path.read_text(encoding="utf-8", errors="replace")
    text.insert("1.0", formatted)
    text.configure(state=tk.DISABLED)
    return win


class StandaloneReviewDialog:
    """独立审查小窗口：选择原工程、改版工程与验收规则，后台调用独立验收器并直白展示结论。"""

    def __init__(
        self,
        parent,
        *,
        cli=None,
        review_fn=run_standalone_review,
        open_report_fn=None,
        on_close_blocked=None,
        initial_baseline="",
        initial_candidate="",
        initial_rule="",
    ):
        self.parent = parent
        self.cli = cli
        self.review_fn = review_fn
        self.open_report_fn = open_report_fn
        self.on_close_blocked = on_close_blocked

        self._events = queue.Queue()
        self._running = False
        self._poll_job = None
        self._current_review_dir = ""
        self._current_report_path = ""
        self._report_view_allowed = False
        self._last_result = None
        self._report_window = None
        self._active_input_signature = None
        self._review_input_signature = None
        self._has_displayed_outcome = False

        self.window = tk.Toplevel(parent)
        self.window.title("BoardGuard · 审查已有改版（独立验收）")
        self.window.configure(bg="#F5F7FA")
        self.window.protocol("WM_DELETE_WINDOW", self._on_close_request)

        self.baseline_var = tk.StringVar(value=initial_baseline)
        self.candidate_var = tk.StringVar(value=initial_candidate)
        self.rule_var = tk.StringVar(value=initial_rule)
        self.stage_badge_var = tk.StringVar(value="空闲")
        self.progress_detail_var = tk.StringVar(value="请选择原工程、改版工程（.eprj3）和验收规则（.json），点击「开始审查」。")
        self.verdict_var = tk.StringVar(value="尚未审查")
        self.report_dir_var = tk.StringVar(value="-")

        self._build_layout()
        self.baseline_var.trace_add("write", self._on_inputs_changed)
        self.candidate_var.trace_add("write", self._on_inputs_changed)
        self.rule_var.trace_add("write", self._on_inputs_changed)
        self._clear_result_view()
        self._fit_geometry()
        self.window.bind("<Destroy>", self._on_destroy, add="+")
        self._poll_job = self.window.after(80, self._poll_events)

    def _fit_geometry(self):
        self.window.update_idletasks()
        req_w = self.window.winfo_reqwidth()
        req_h = self.window.winfo_reqheight()
        screen_w = max(800, self.window.winfo_screenwidth())
        screen_h = max(600, self.window.winfo_screenheight())
        width = min(max(820, req_w + 24), screen_w - 80)
        height = min(max(560, req_h + 24), screen_h - 100)
        self.window.geometry(f"{width}x{height}")
        self.window.minsize(min(700, width), min(480, height))

    def _build_layout(self):
        outer = ttk.Frame(self.window, style="App.TFrame", padding=(12, 10))
        outer.pack(fill=tk.BOTH, expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(2, weight=1)

        # 1. 输入选择区域（无需 DeepSeek 凭证）
        input_card = ttk.LabelFrame(outer, text="1. 选择工程与验收规则", style="Card.TLabelframe")
        input_card.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        input_card.columnconfigure(1, weight=1)

        ttk.Label(input_card, text="原工程：", style="FieldLabel.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=3)
        self.baseline_entry = ttk.Entry(input_card, textvariable=self.baseline_var)
        self.baseline_entry.grid(row=0, column=1, sticky="ew", pady=3)
        self.baseline_browse_btn = ttk.Button(input_card, text="选择 .eprj3...", command=self._choose_baseline)
        self.baseline_browse_btn.grid(row=0, column=2, sticky="e", padx=(8, 0), pady=3)

        ttk.Label(input_card, text="改版工程：", style="FieldLabel.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=3)
        self.candidate_entry = ttk.Entry(input_card, textvariable=self.candidate_var)
        self.candidate_entry.grid(row=1, column=1, sticky="ew", pady=3)
        self.candidate_browse_btn = ttk.Button(input_card, text="选择 .eprj3...", command=self._choose_candidate)
        self.candidate_browse_btn.grid(row=1, column=2, sticky="e", padx=(8, 0), pady=3)

        ttk.Label(input_card, text="验收规则：", style="FieldLabel.TLabel").grid(row=2, column=0, sticky="w", padx=(0, 8), pady=3)
        self.rule_entry = ttk.Entry(input_card, textvariable=self.rule_var)
        self.rule_entry.grid(row=2, column=1, sticky="ew", pady=3)
        self.rule_browse_btn = ttk.Button(input_card, text="选择规则...", command=self._choose_rule)
        self.rule_browse_btn.grid(row=2, column=2, sticky="e", padx=(8, 0), pady=3)

        action_row = ttk.Frame(input_card, style="CardInner.TFrame")
        action_row.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        ttk.Label(
            action_row,
            text="独立审查仅在临时副本读回核验，不修改原工程与改版工程，无需 DeepSeek 密钥。",
            style="Hint.TLabel",
        ).pack(side=tk.LEFT)
        self.start_btn = ttk.Button(
            action_row,
            text="开始审查",
            style="Primary.TButton",
            command=self.start_review,
        )
        self.start_btn.pack(side=tk.RIGHT)

        # 2. 审查进度区域
        progress_card = ttk.LabelFrame(outer, text="2. 审查进度", style="Card.TLabelframe")
        progress_card.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        progress_card.columnconfigure(1, weight=1)

        self.stage_badge = tk.Label(
            progress_card,
            textvariable=self.stage_badge_var,
            font=("Microsoft YaHei UI", 10, "bold"),
            fg="#FFFFFF",
            bg="#4B5563",
            padx=10,
            pady=2,
        )
        self.stage_badge.grid(row=0, column=0, sticky="w", padx=(0, 10), pady=2)

        self.progress_label = ttk.Label(
            progress_card,
            textvariable=self.progress_detail_var,
            style="ValueText.TLabel",
            wraplength=640,
        )
        self.progress_label.grid(row=0, column=1, sticky="w", pady=2)
        progress_card.bind(
            "<Configure>",
            lambda event: self.progress_label.configure(wraplength=max(260, event.width - 140)),
        )

        self.progress_bar = ttk.Progressbar(progress_card, mode="indeterminate")
        self.progress_bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 0))

        # 3. 审查结果区域
        result_card = ttk.LabelFrame(outer, text="3. 审查结果", style="Card.TLabelframe")
        result_card.grid(row=2, column=0, sticky="nsew")
        result_card.columnconfigure(0, weight=1)
        result_card.rowconfigure(1, weight=1)

        header_row = ttk.Frame(result_card, style="CardInner.TFrame")
        header_row.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(header_row, text="结论：", style="FieldLabel.TLabel").pack(side=tk.LEFT)
        self.verdict_badge = tk.Label(
            header_row,
            textvariable=self.verdict_var,
            font=("Microsoft YaHei UI", 10, "bold"),
            fg="#374151",
            bg="#E5E7EB",
            padx=10,
            pady=2,
        )
        self.verdict_badge.pack(side=tk.LEFT, padx=(4, 12))

        text_box = ttk.Frame(result_card, style="CardInner.TFrame")
        text_box.grid(row=1, column=0, sticky="nsew")
        text_box.columnconfigure(0, weight=1)
        text_box.rowconfigure(0, weight=1)

        self.result_text = tk.Text(
            text_box,
            width=64,
            height=9,
            wrap=tk.WORD,
            font=("Microsoft YaHei UI", 10),
            bg="#F9FAFB",
            fg="#111827",
            relief=tk.SOLID,
            borderwidth=1,
            padx=8,
            pady=6,
            state=tk.DISABLED,
        )
        ybar = ttk.Scrollbar(text_box, orient=tk.VERTICAL, command=self.result_text.yview)
        self.result_text.configure(yscrollcommand=ybar.set)
        self.result_text.grid(row=0, column=0, sticky="nsew")
        ybar.grid(row=0, column=1, sticky="ns")

        footer_row = ttk.Frame(result_card, style="CardInner.TFrame")
        footer_row.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        footer_row.columnconfigure(1, weight=1)
        ttk.Label(footer_row, text="报告目录：", style="FieldLabel.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.report_dir_entry = ttk.Entry(footer_row, textvariable=self.report_dir_var, state="readonly")
        self.report_dir_entry.grid(row=0, column=1, sticky="ew")

        self.view_report_btn = ttk.Button(
            footer_row,
            text="查看验收报告",
            command=self.open_verification_report,
            state=tk.DISABLED,
        )
        self.view_report_btn.grid(row=0, column=2, sticky="e", padx=(8, 0))

        self.open_dir_btn = ttk.Button(
            footer_row,
            text="打开报告目录",
            command=self._open_report_dir,
            state=tk.DISABLED,
        )
        self.open_dir_btn.grid(row=0, column=3, sticky="e", padx=(6, 0))

    @staticmethod
    def _set_text(widget, text):
        widget.configure(state=tk.NORMAL)
        widget.delete("1.0", tk.END)
        widget.insert("1.0", text)
        widget.configure(state=tk.DISABLED)

    def _choose_baseline(self):
        selected = filedialog.askopenfilename(
            parent=self.window,
            title="选择原工程索引文件（.eprj3）",
            filetypes=[("嘉立创EDA 工程索引 (*.eprj3)", "*.eprj3"), ("所有文件", "*.*")],
        )
        if selected:
            self.baseline_var.set(selected)

    def _choose_candidate(self):
        selected = filedialog.askopenfilename(
            parent=self.window,
            title="选择改版工程索引文件（.eprj3）",
            filetypes=[("嘉立创EDA 工程索引 (*.eprj3)", "*.eprj3"), ("所有文件", "*.*")],
        )
        if selected:
            self.candidate_var.set(selected)

    def _choose_rule(self):
        init_dir = str(DEFAULT_RULES_DIR) if DEFAULT_RULES_DIR.is_dir() else None
        selected = filedialog.askopenfilename(
            parent=self.window,
            title="选择验收规则文件（.json）",
            initialdir=init_dir,
            filetypes=[("验收规则 (*.json)", "*.json"), ("所有文件", "*.*")],
        )
        if selected:
            self.rule_var.set(selected)

    def _set_stage(self, stage_key, detail_text):
        label, color = REVIEW_STAGE_LABELS.get(stage_key, ("处理中", "#1D4ED8"))
        self.stage_badge_var.set(label)
        self.stage_badge.configure(bg=color)
        self.progress_detail_var.set(detail_text)

    def _sync_buttons(self):
        if self._running:
            self.start_btn.configure(state=tk.DISABLED)
            self.view_report_btn.configure(state=tk.DISABLED)
            self.open_dir_btn.configure(state=tk.DISABLED)
            return

        self.start_btn.configure(state=tk.NORMAL)
        can_view_report = (
            self._report_view_allowed
            and bool(self._current_report_path and Path(self._current_report_path).is_file())
        )
        can_open_dir = bool(self._current_review_dir and Path(self._current_review_dir).is_dir())
        self.view_report_btn.configure(state=tk.NORMAL if can_view_report else tk.DISABLED)
        self.open_dir_btn.configure(state=tk.NORMAL if can_open_dir else tk.DISABLED)

    def _current_input_signature(self):
        return (
            self.baseline_var.get().strip(),
            self.candidate_var.get().strip(),
            self.rule_var.get().strip(),
        )

    def _close_report_window(self):
        if self._report_window is not None:
            try:
                if self._report_window.winfo_exists():
                    self._report_window.destroy()
            except tk.TclError:
                pass
            self._report_window = None

    def _on_inputs_changed(self, *_args):
        """审查结束后任一输入变化，立即清空旧结论、禁用旧报告入口并关闭旧报告弹窗。"""
        if self._running or not self._has_displayed_outcome:
            return
        if self._review_input_signature is None or self._current_input_signature() != self._review_input_signature:
            self._clear_result_view(status_text="待重新审查")
            self._set_stage("inputs_changed", "输入已变更，请重新审查。")
            self._set_text(self.result_text, "输入已变更，请重新审查。")

    def _set_controls_busy(self, busy):
        self._running = busy
        state = tk.DISABLED if busy else tk.NORMAL
        for widget in (
            self.baseline_entry,
            self.candidate_entry,
            self.rule_entry,
            self.baseline_browse_btn,
            self.candidate_browse_btn,
            self.rule_browse_btn,
        ):
            widget.configure(state=state)
        if busy:
            self.progress_bar.start(12)
        else:
            self.progress_bar.stop()
        self._sync_buttons()

    def _clear_result_view(self, status_text="尚未审查"):
        self._close_report_window()
        self._current_review_dir = ""
        self._current_report_path = ""
        self._report_view_allowed = False
        self._last_result = None
        self._review_input_signature = None
        self._has_displayed_outcome = False
        self.verdict_var.set(status_text)
        self.verdict_badge.configure(fg="#374151", bg="#E5E7EB")
        self.report_dir_var.set("-")
        self._set_text(self.result_text, "")
        self._sync_buttons()

    def start_review(self):
        """启动后台独立审查；运行期间禁用重复提交。"""
        if self._running:
            return False

        baseline_input = self.baseline_var.get().strip()
        candidate_input = self.candidate_var.get().strip()
        rule_input = self.rule_var.get().strip()

        self._clear_result_view("正在审查...")
        self._active_input_signature = (baseline_input, candidate_input, rule_input)
        self._set_controls_busy(True)
        self._set_stage("validating", "正在校验输入路径与验收规则...")
        self._set_text(self.result_text, "正在后台调用嘉立创EDA只读重开临时副本并执行独立验收，请稍候...")

        worker = threading.Thread(
            target=self._run_worker,
            args=(baseline_input, candidate_input, rule_input),
            daemon=True,
        )
        worker.start()
        return True

    def _run_worker(self, baseline_input, candidate_input, rule_input):
        def _on_progress(stage, text):
            self._events.put(("progress", stage, text))

        try:
            result = self.review_fn(
                baseline_input=baseline_input,
                candidate_input=candidate_input,
                contract_input=rule_input,
                cli=self.cli,
                on_progress=_on_progress,
            )
            self._events.put(("done", result))
        except BoardGuardError as exc:
            if exc.code in INPUT_VALIDATION_CODES:
                self._events.put(("input_error", exc.code, exc.message))
            else:
                self._events.put(("unknown_error", exc.code, exc.message))
        except Exception as exc:
            self._events.put(("unknown_error", "VERIFIER_UNEXPECTED_ERROR", f"审查过程发生异常：{exc}"))

    def _poll_events(self):
        self._poll_job = None
        try:
            while True:
                event = self._events.get_nowait()
                self._handle_event(event)
        except queue.Empty:
            pass
        try:
            if self.window.winfo_exists():
                self._poll_job = self.window.after(80, self._poll_events)
        except tk.TclError:
            pass

    def _handle_event(self, event):
        kind = event[0]
        if kind == "progress":
            _, stage, text = event
            self._set_stage(stage, text)
            return

        if kind == "done":
            self._render_result(event[1])
            self._set_controls_busy(False)
            return

        if kind == "input_error":
            _, code, message = event
            self._review_input_signature = self._active_input_signature or self._current_input_signature()
            self._has_displayed_outcome = True
            self._report_view_allowed = False
            self._set_stage("input_error", f"输入或规则有误 [{code}]：{message}")
            self.verdict_var.set("输入有误")
            self.verdict_badge.configure(fg="#FFFFFF", bg="#B91C1C")
            self._set_text(
                self.result_text,
                f"输入或规则校验未通过 [{code}]：\n{message}\n\n请修正路径或规则文件后重新点击「开始审查」。",
            )
            self._set_controls_busy(False)
            return

        if kind == "unknown_error":
            _, code, message = event
            self._review_input_signature = self._active_input_signature or self._current_input_signature()
            self._has_displayed_outcome = True
            self._report_view_allowed = False
            self._set_stage("review_unknown", f"证据不足 [{code}]：{message}")
            self.verdict_var.set("证据不足")
            self.verdict_badge.configure(fg="#FFFFFF", bg="#B45309")
            self._set_text(
                self.result_text,
                f"审查结论：证据不足（{code}）\n具体原因：{message}\n请检查嘉立创EDA客户端状态后重试。",
            )
            self._set_controls_busy(False)

    def _render_result(self, result):
        self._last_result = result
        self._review_input_signature = self._active_input_signature or self._current_input_signature()
        self._has_displayed_outcome = True
        verdict = result.get("verdict", "UNKNOWN")
        self._current_review_dir = result.get("review_dir", "")
        self._current_report_path = result.get("report_path", "")
        self._report_view_allowed = bool(result.get("report_view_allowed", verdict in {"PASS", "FAIL"}))
        if self._current_review_dir:
            self.report_dir_var.set(self._current_review_dir)

        self._set_text(self.result_text, result.get("formatted_text", ""))
        self.result_text.yview_moveto(0.0)

        if verdict == "PASS":
            self._set_stage("review_pass", "审查通过，原工程与改版工程文件均未被修改。")
            self.verdict_var.set("审查通过")
            self.verdict_badge.configure(fg="#FFFFFF", bg="#047857")
        elif verdict == "FAIL":
            self._set_stage("review_fail", "审查未通过，请查看具体发现的问题或验收报告。")
            self.verdict_var.set("审查未通过")
            self.verdict_badge.configure(fg="#FFFFFF", bg="#B91C1C")
        else:
            err_msg = result.get("error_message") or "读回失败或缺少有效验收报告"
            self._set_stage("review_unknown", f"证据不足：{err_msg}")
            self.verdict_var.set("证据不足")
            self.verdict_badge.configure(fg="#FFFFFF", bg="#B45309")

    def open_verification_report(self):
        if not self._report_view_allowed or not self._current_report_path or not Path(self._current_report_path).is_file():
            return False
        if self.open_report_fn is not None:
            self.open_report_fn(self._current_report_path)
            return True
        self._report_window = show_json_report_window(self.window, self._current_report_path, self._report_window)
        return True

    def _open_report_dir(self):
        if self._current_review_dir and Path(self._current_review_dir).is_dir() and hasattr(os, "startfile"):
            os.startfile(self._current_review_dir)

    def _on_close_request(self):
        if self._running:
            message = "独立审查正在后台执行，请等待本轮结束后再关闭窗口。"
            if self.on_close_blocked is not None:
                self.on_close_blocked(message)
            else:
                messagebox.showwarning("审查进行中", message, parent=self.window)
            return False
        self.window.destroy()
        return True

    def _on_destroy(self, event):
        if event.widget is self.window and self._poll_job is not None:
            try:
                self.window.after_cancel(self._poll_job)
            except tk.TclError:
                pass
            self._poll_job = None
