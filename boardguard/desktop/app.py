"""BoardGuard B 阶段第一步 Windows 桌面单窗口（Tkinter/ttk）。

仅开放只读查询与生成待确认计划；确认后的写入与独立验收在下一工作包接入。
"""

import argparse
import ctypes
import os
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, ttk

from boardguard.adapters.deepseek import API_KEY_ENV_NAME, DEEPSEEK_MODEL
from boardguard.core.errors import BoardGuardError
from boardguard.workflow.planner import run_desktop_planning

STAGE_LABELS = {
    "idle": ("空闲", "#4B5563"),
    "initializing": ("准备中", "#1D4ED8"),
    "connecting_model": ("连接模型", "#1D4ED8"),
    "finding_component": ("查找器件", "#1D4ED8"),
    "reading_attribute": ("读取说明", "#1D4ED8"),
    "creating_plan": ("生成计划", "#1D4ED8"),
    "awaiting_confirmation": ("等待确认", "#047857"),
    "needs_clarification": ("需要澄清", "#B45309"),
    "failed": ("执行失败", "#B91C1C"),
}


def _enable_windows_dpi_awareness():
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


class BoardGuardDesktopApp:
    """BoardGuard 单窗口桌面应用：模型配置、工程与需求、当前进度、待确认修改计划。"""

    def __init__(
        self,
        root,
        *,
        initial_project="",
        initial_task="",
        cli=None,
        planner_fn=run_desktop_planning,
        env=None,
    ):
        self.root = root
        self.cli = cli
        self.planner_fn = planner_fn
        self.env = os.environ if env is None else env
        self._events = queue.Queue()
        self._running = False
        self._current_task_dir = ""

        self.root.title("BoardGuard · 嘉立创EDA 工程 AI 改版计划工作台（B 阶段第一步）")
        self.root.configure(bg="#F5F7FA")

        self._setup_styles()

        self.api_key_var = tk.StringVar(value="")
        self.project_var = tk.StringVar(value=initial_project)
        self.stage_badge_var = tk.StringVar(value="空闲")
        self.progress_detail_var = tk.StringVar(value="请选择 .eprj3 工程并输入改版要求，点击「生成计划」。")

        self.plan_status_var = tk.StringVar(value="尚未生成计划")
        self.plan_ref_var = tk.StringVar(value="-")
        self.plan_field_var = tk.StringVar(value="-")
        self.plan_meta_var = tk.StringVar(value="-")
        self.evidence_dir_var = tk.StringVar(value="-")

        self._build_layout(initial_task=initial_task)
        self._clear_plan_view()
        self._fit_window_geometry()
        self.root.after(80, self._poll_events)

    def _fit_window_geometry(self):
        self.root.update_idletasks()
        screen_w = max(800, self.root.winfo_screenwidth())
        screen_h = max(600, self.root.winfo_screenheight())
        req_w = self.root.winfo_reqwidth()
        req_h = self.root.winfo_reqheight()
        width = min(max(920, req_w + 24), screen_w - 80)
        height = min(max(760, req_h + 24), screen_h - 100)
        self.root.geometry(f"{width}x{height}")
        self.root.minsize(min(760, width), min(640, height))

    def _setup_styles(self):
        style = ttk.Style(self.root)
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        base_font = ("Microsoft YaHei UI", 10)
        bold_font = ("Microsoft YaHei UI", 10, "bold")
        title_font = ("Microsoft YaHei UI", 13, "bold")
        style.configure(".", font=base_font)
        style.configure("App.TFrame", background="#F5F7FA")
        style.configure("HeaderTitle.TLabel", font=title_font, background="#F5F7FA", foreground="#111827")
        style.configure("HeaderSub.TLabel", font=("Microsoft YaHei UI", 9), background="#F5F7FA", foreground="#4B5563")
        style.configure("Card.TLabelframe", background="#FFFFFF", padding=(12, 8))
        style.configure("Card.TLabelframe.Label", font=bold_font, background="#F5F7FA", foreground="#1F2937")
        style.configure("CardInner.TFrame", background="#FFFFFF")
        style.configure("FieldLabel.TLabel", font=bold_font, background="#FFFFFF", foreground="#374151")
        style.configure("ValueText.TLabel", font=base_font, background="#FFFFFF", foreground="#111827")
        style.configure("Hint.TLabel", font=("Microsoft YaHei UI", 9), background="#FFFFFF", foreground="#6B7280")
        style.configure("Primary.TButton", font=bold_font, padding=(14, 6))

    def _build_layout(self, *, initial_task):
        outer = ttk.Frame(self.root, style="App.TFrame", padding=(16, 12))
        outer.pack(fill=tk.BOTH, expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(4, weight=1)

        # 顶部说明
        header = ttk.Frame(outer, style="App.TFrame")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(header, text="BoardGuard · AI 受控改版工作台", style="HeaderTitle.TLabel").pack(anchor="w")
        ttk.Label(
            header,
            text="首版支持本地单板单页 .eprj3 工程的原理图 Description 说明字段；本轮仅生成待确认计划，不执行写入。",
            style="HeaderSub.TLabel",
        ).pack(anchor="w", pady=(2, 0))

        # 1. 模型区域
        model_frame = ttk.LabelFrame(outer, text="1. 模型", style="Card.TLabelframe")
        model_frame.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        model_frame.columnconfigure(1, weight=1)

        ttk.Label(model_frame, text="模型服务：", style="FieldLabel.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=3)
        ttk.Label(model_frame, text=f"DeepSeek · {DEEPSEEK_MODEL}", style="ValueText.TLabel").grid(
            row=0, column=1, sticky="w", pady=3
        )

        ttk.Label(model_frame, text="API 凭证：", style="FieldLabel.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=3)
        self.api_key_entry = ttk.Entry(model_frame, textvariable=self.api_key_var, show="*")
        self.api_key_entry.grid(row=1, column=1, sticky="ew", pady=3)

        has_env_key = bool(str(self.env.get(API_KEY_ENV_NAME, "")).strip())
        env_hint = (
            f"已检测到本机环境变量 {API_KEY_ENV_NAME}（上方留空时自动使用）；凭证仅在本次运行内存中使用，绝不写入日志或配置。"
            if has_env_key
            else f"优先使用上方输入的凭证，留空时读取环境变量 {API_KEY_ENV_NAME}（当前未检测到）；凭证仅在本次运行中使用。"
        )
        ttk.Label(model_frame, text=env_hint, style="Hint.TLabel", wraplength=760).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(2, 0)
        )

        # 2. 工程与需求区域
        input_frame = ttk.LabelFrame(outer, text="2. 工程与需求", style="Card.TLabelframe")
        input_frame.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        input_frame.columnconfigure(1, weight=1)

        ttk.Label(input_frame, text="工程文件：", style="FieldLabel.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=4)
        self.project_entry = ttk.Entry(input_frame, textvariable=self.project_var)
        self.project_entry.grid(row=0, column=1, sticky="ew", pady=4)
        self.browse_btn = ttk.Button(input_frame, text="选择 .eprj3...", command=self._choose_project_file)
        self.browse_btn.grid(row=0, column=2, sticky="e", padx=(8, 0), pady=4)

        ttk.Label(input_frame, text="改版要求：", style="FieldLabel.TLabel").grid(row=1, column=0, sticky="nw", padx=(0, 8), pady=4)
        self.task_text = tk.Text(
            input_frame,
            width=56,
            height=3,
            wrap=tk.WORD,
            font=("Microsoft YaHei UI", 10),
            relief=tk.SOLID,
            borderwidth=1,
            padx=6,
            pady=4,
        )
        self.task_text.grid(row=1, column=1, sticky="ew", pady=4)
        if initial_task:
            self.task_text.insert("1.0", initial_task)

        self.generate_btn = ttk.Button(
            input_frame,
            text="生成计划",
            style="Primary.TButton",
            command=self.start_planning,
        )
        self.generate_btn.grid(row=1, column=2, sticky="ns", padx=(8, 0), pady=4)

        # 3. 当前进度区域
        progress_frame = ttk.LabelFrame(outer, text="3. 当前进度", style="Card.TLabelframe")
        progress_frame.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        progress_frame.columnconfigure(1, weight=1)

        self.stage_badge = tk.Label(
            progress_frame,
            textvariable=self.stage_badge_var,
            font=("Microsoft YaHei UI", 10, "bold"),
            fg="#FFFFFF",
            bg="#4B5563",
            padx=10,
            pady=3,
        )
        self.stage_badge.grid(row=0, column=0, sticky="w", padx=(0, 10), pady=2)

        self.progress_label = ttk.Label(
            progress_frame,
            textvariable=self.progress_detail_var,
            style="ValueText.TLabel",
            wraplength=700,
        )
        self.progress_label.grid(row=0, column=1, sticky="w", pady=2)

        self.progress_bar = ttk.Progressbar(progress_frame, mode="indeterminate")
        self.progress_bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))

        # 4. 修改计划区域
        plan_frame = ttk.LabelFrame(outer, text="4. 修改计划", style="Card.TLabelframe")
        plan_frame.grid(row=4, column=0, sticky="nsew")
        plan_frame.columnconfigure(1, weight=1)
        plan_frame.rowconfigure(2, weight=1)
        plan_frame.rowconfigure(3, weight=1)
        plan_frame.rowconfigure(4, weight=1)

        summary_row = ttk.Frame(plan_frame, style="CardInner.TFrame")
        summary_row.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        ttk.Label(summary_row, text="状态：", style="FieldLabel.TLabel").pack(side=tk.LEFT)
        self.plan_status_badge = tk.Label(
            summary_row,
            textvariable=self.plan_status_var,
            font=("Microsoft YaHei UI", 10, "bold"),
            fg="#374151",
            bg="#E5E7EB",
            padx=8,
            pady=2,
        )
        self.plan_status_badge.pack(side=tk.LEFT, padx=(4, 16))
        ttk.Label(summary_row, text="位号：", style="FieldLabel.TLabel").pack(side=tk.LEFT)
        ttk.Label(summary_row, textvariable=self.plan_ref_var, style="ValueText.TLabel").pack(side=tk.LEFT, padx=(2, 16))
        ttk.Label(summary_row, text="字段：", style="FieldLabel.TLabel").pack(side=tk.LEFT)
        ttk.Label(summary_row, textvariable=self.plan_field_var, style="ValueText.TLabel").pack(side=tk.LEFT, padx=(2, 16))

        ttk.Label(plan_frame, text="对象标识：", style="FieldLabel.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=2)
        ttk.Label(plan_frame, textvariable=self.plan_meta_var, style="Hint.TLabel").grid(row=1, column=1, sticky="w", pady=2)

        ttk.Label(plan_frame, text="旧值：", style="FieldLabel.TLabel").grid(row=2, column=0, sticky="nw", padx=(0, 8), pady=4)
        self.old_value_text = self._make_readonly_text(plan_frame, height=3)
        self.old_value_text.grid(row=2, column=1, sticky="nsew", pady=4)

        ttk.Label(plan_frame, text="拟改值：", style="FieldLabel.TLabel").grid(row=3, column=0, sticky="nw", padx=(0, 8), pady=4)
        self.new_value_text = self._make_readonly_text(plan_frame, height=3)
        self.new_value_text.grid(row=3, column=1, sticky="nsew", pady=4)

        ttk.Label(plan_frame, text="允许范围：", style="FieldLabel.TLabel").grid(row=4, column=0, sticky="nw", padx=(0, 8), pady=4)
        self.scope_text = self._make_readonly_text(plan_frame, height=3)
        self.scope_text.grid(row=4, column=1, sticky="nsew", pady=4)

        ev_row = ttk.Frame(plan_frame, style="CardInner.TFrame")
        ev_row.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        ev_row.columnconfigure(1, weight=1)
        ttk.Label(ev_row, text="证据目录：", style="FieldLabel.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.evidence_entry = ttk.Entry(ev_row, textvariable=self.evidence_dir_var, state="readonly")
        self.evidence_entry.grid(row=0, column=1, sticky="ew")
        self.open_dir_btn = ttk.Button(ev_row, text="打开目录", command=self._open_evidence_dir, state=tk.DISABLED)
        self.open_dir_btn.grid(row=0, column=2, sticky="e", padx=(8, 0))

    def _make_readonly_text(self, parent, height):
        widget = tk.Text(
            parent,
            width=56,
            height=height,
            wrap=tk.WORD,
            font=("Microsoft YaHei UI", 10),
            bg="#F9FAFB",
            fg="#111827",
            relief=tk.SOLID,
            borderwidth=1,
            padx=6,
            pady=4,
            state=tk.DISABLED,
        )
        return widget

    @staticmethod
    def _set_text(widget, text):
        widget.configure(state=tk.NORMAL)
        widget.delete("1.0", tk.END)
        widget.insert("1.0", text)
        widget.configure(state=tk.DISABLED)

    def _choose_project_file(self):
        selected = filedialog.askopenfilename(
            parent=self.root,
            title="选择嘉立创EDA 工程索引文件（.eprj3）",
            filetypes=[("嘉立创EDA 工程索引 (*.eprj3)", "*.eprj3"), ("所有文件", "*.*")],
        )
        if selected:
            self.project_var.set(selected)

    def _open_evidence_dir(self):
        if self._current_task_dir and Path(self._current_task_dir).is_dir() and hasattr(os, "startfile"):
            os.startfile(self._current_task_dir)

    def _set_stage(self, stage_key, detail_text):
        label, color = STAGE_LABELS.get(stage_key, ("处理中", "#1D4ED8"))
        self.stage_badge_var.set(label)
        self.stage_badge.configure(bg=color)
        self.progress_detail_var.set(detail_text)

    def _clear_plan_view(self, status_text="尚未生成计划"):
        self._current_task_dir = ""
        self.plan_status_var.set(status_text)
        self.plan_status_badge.configure(fg="#374151", bg="#E5E7EB")
        self.plan_ref_var.set("-")
        self.plan_field_var.set("-")
        self.plan_meta_var.set("-")
        self.evidence_dir_var.set("-")
        self._set_text(self.old_value_text, "")
        self._set_text(self.new_value_text, "")
        self._set_text(self.scope_text, "")
        self.open_dir_btn.configure(state=tk.DISABLED)

    def _set_controls_busy(self, busy):
        self._running = busy
        state = tk.DISABLED if busy else tk.NORMAL
        self.generate_btn.configure(state=state)
        self.browse_btn.configure(state=state)
        self.project_entry.configure(state=state)
        self.api_key_entry.configure(state=state)
        self.task_text.configure(state=state)
        if busy:
            self.progress_bar.start(12)
        else:
            self.progress_bar.stop()

    def start_planning(self):
        """启动后台规划任务；同一时间只允许运行一个任务，开始时清空旧计划。"""
        if self._running:
            return False

        project_input = self.project_var.get().strip()
        user_task = self.task_text.get("1.0", tk.END).strip()
        ui_api_key = self.api_key_var.get()

        # 新任务开始时立刻清空上一份计划，避免把旧结果误当成当前结果。
        self._clear_plan_view(status_text="正在生成...")

        if not project_input:
            self._set_stage("failed", "错误 [PROJECT_NOT_SELECTED]：请先选择一个本地 .eprj3 工程文件。")
            self._clear_plan_view(status_text="未生成计划")
            return False
        if not user_task:
            self._set_stage("failed", "错误 [INVALID_USER_TASK]：请输入中文改版要求。")
            self._clear_plan_view(status_text="未生成计划")
            return False

        self._set_controls_busy(True)
        self._set_stage("initializing", "正在初始化任务并核对工程...")

        worker = threading.Thread(
            target=self._run_worker,
            args=(project_input, user_task, ui_api_key),
            daemon=True,
        )
        worker.start()
        return True

    def _run_worker(self, project_input, user_task, ui_api_key):
        def _on_progress(stage, text):
            self._events.put(("progress", stage, text))

        try:
            summary = self.planner_fn(
                project_input=project_input,
                user_task=user_task,
                api_key=ui_api_key,
                env=self.env,
                cli=self.cli,
                on_progress=_on_progress,
            )
            self._events.put(("done", summary))
        except BoardGuardError as exc:
            self._events.put(("error", exc.code, exc.message, exc.details.get("task_dir", "")))
        except Exception as exc:
            self._events.put(("error", "UNEXPECTED_ERROR", f"发生未预期错误：{exc}", ""))

    def _poll_events(self):
        try:
            while True:
                event = self._events.get_nowait()
                self._handle_event(event)
        except queue.Empty:
            pass
        if self.root.winfo_exists():
            self.root.after(80, self._poll_events)

    def _handle_event(self, event):
        kind = event[0]
        if kind == "progress":
            _, stage, text = event
            self._set_stage(stage, text)
            return

        self._set_controls_busy(False)
        if kind == "done":
            summary = event[1]
            self._render_summary(summary)
            return

        if kind == "error":
            _, code, message, task_dir = event
            self._set_stage("failed", f"错误 [{code}]：{message}")
            self._clear_plan_view(status_text="未生成计划（任务失败）")
            if task_dir:
                self._current_task_dir = task_dir
                self.evidence_dir_var.set(task_dir)
                if Path(task_dir).is_dir():
                    self.open_dir_btn.configure(state=tk.NORMAL)

    def _render_summary(self, summary):
        status = summary.get("status")
        task_dir = summary.get("task_dir", "")
        self._current_task_dir = task_dir

        if status == "AWAITING_CONFIRMATION" and summary.get("plan"):
            plan = summary["plan"]
            target = plan["target"]
            scope = plan["allowed_scope"]
            response_models = ", ".join(summary.get("response_models") or [summary.get("request_model", DEEPSEEK_MODEL)])

            self._set_stage(
                "awaiting_confirmation",
                f"计划已生成，等待用户确认（模型：{response_models}，原件校验一致：{'是' if summary.get('original_preserved') else '否'}）。本轮流程至此结束，尚未写入工程。",
            )
            self.plan_status_var.set("等待确认")
            self.plan_status_badge.configure(fg="#FFFFFF", bg="#047857")
            self.plan_ref_var.set(target["designator"])
            self.plan_field_var.set(target["field"])
            self.plan_meta_var.set(
                f"器件 ID：{target['component_id']}   |   属性 ID：{target['attribute_id']}   |   计划指纹：{plan['plan_sha256'][:16]}..."
            )
            self._set_text(self.old_value_text, target["current_value"])
            self._set_text(self.new_value_text, target["new_value"])
            scope_lines = [
                f"允许修改：{scope['allowed_change']}",
                f"允许变更文件：{', '.join(scope['allowed_files'])}",
                f"受保护范围：{scope['protected_scope']}",
            ]
            self._set_text(self.scope_text, "\n".join(scope_lines))
            self.evidence_dir_var.set(task_dir)
            if task_dir and Path(task_dir).is_dir():
                self.open_dir_btn.configure(state=tk.NORMAL)
            return

        if status == "NEEDS_CLARIFICATION":
            clarification = summary.get("clarification") or "模型需要进一步澄清改版目标。"
            self._set_stage("needs_clarification", f"需要澄清：{clarification}")
            self._clear_plan_view(status_text="需要澄清（未生成计划）")
            if task_dir:
                self._current_task_dir = task_dir
                self.evidence_dir_var.set(task_dir)
                if Path(task_dir).is_dir():
                    self.open_dir_btn.configure(state=tk.NORMAL)
            return

        err = summary.get("error") or {}
        self._set_stage("failed", f"错误 [{err.get('error_code', 'FAILED')}]：{err.get('error', '规划未完成')}")
        self._clear_plan_view(status_text="未生成计划")
        if task_dir:
            self._current_task_dir = task_dir
            self.evidence_dir_var.set(task_dir)
            if Path(task_dir).is_dir():
                self.open_dir_btn.configure(state=tk.NORMAL)


def main(argv=None):
    parser = argparse.ArgumentParser(description="启动 BoardGuard B 阶段桌面规划窗口")
    parser.add_argument("--project", default="", help="可选：预填本地 .eprj3 工程路径")
    parser.add_argument("--task", default="", help="可选：预填中文改版需求")
    parser.add_argument("--cli", default=None, help="可选：嘉立创专业版 CLI 路径，默认从 PATH 查找")
    options = parser.parse_args(argv)

    _enable_windows_dpi_awareness()
    root = tk.Tk()
    BoardGuardDesktopApp(
        root,
        initial_project=options.project,
        initial_task=options.task,
        cli=options.cli,
    )
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
