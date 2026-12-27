"""BoardGuard B 阶段 Windows 桌面单窗口（Tkinter/ttk）。

支持通过 DeepSeek 两步只读查询生成待确认计划，用户点击「确认执行」后在后台调用
A 阶段共用确认冻结、嘉立创EDA白名单副本写入与独立重开验收，并在核验候选指纹后交付打开。
"""

import argparse
import copy
import ctypes
import inspect
import json
import math
import os
from pathlib import Path
import queue
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from boardguard.adapters.deepseek import (
    API_KEY_ENV_NAME,
    DEEPSEEK_API_URL,
    DEEPSEEK_MODEL,
    DeepSeekClient,
    resolve_deepseek_api_key,
)
from boardguard.adapters.easyeda import open_project_in_gui
from boardguard.adapters.model_settings import (
    DEEPSEEK_CREDENTIAL_TARGET,
    InMemoryCredentialStore,
    InMemoryModelSettingsStore,
    ModelSettingsStore,
    custom_endpoint_credential_target,
    default_model_settings,
)
from boardguard.adapters.openai_compatible import (
    DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS,
    DEFAULT_PLANNING_TIMEOUT_SECONDS,
    MAX_TIMEOUT_SECONDS,
    MIN_TIMEOUT_SECONDS,
    MODEL_PROVIDER_CUSTOM,
    MODEL_PROVIDER_DEEPSEEK,
    MODEL_PROVIDER_LABELS,
    OpenAICompatibleClient,
    _format_timeout_seconds,
    list_openai_models,
    normalize_openai_endpoint,
    resolve_custom_api_key,
    validate_timeout_seconds,
)
from boardguard.adapters.windows_credentials import WindowsCredentialStore
from boardguard.core.contract import (
    EDIT_MODE_APPEND,
    EDIT_MODE_LABELS,
    EDIT_MODE_REPLACE,
    normalize_edit_mode,
)
from boardguard.core.errors import BoardGuardError
from boardguard.core.paths import (
    INTERNAL_VERIFY_FLAG,
    configure_utf8_stdio,
    ensure_runtime_import_paths,
)
from boardguard.core.project import compute_manifest
from boardguard.desktop.overview_dialog import OverviewController
from boardguard.desktop.review_dialog import StandaloneReviewDialog, show_json_report_window
from boardguard.workflow.desktop_actions import (
    format_verification_result_text,
    is_candidate_delivery_eligible,
    run_desktop_confirm_and_execute,
    verify_and_open_candidate,
)
from boardguard.workflow.planner import run_desktop_planning
from boardguard.workflow.review import run_standalone_review

STAGE_LABELS = {
    "idle": ("空闲", "#4B5563"),
    "initializing": ("准备中", "#1D4ED8"),
    "connecting_model": ("连接模型", "#1D4ED8"),
    "finding_component": ("查找器件", "#1D4ED8"),
    "reading_attribute": ("读取说明", "#1D4ED8"),
    "correcting_plan": ("规划提醒", "#1D4ED8"),
    "creating_plan": ("生成计划", "#1D4ED8"),
    "awaiting_confirmation": ("等待确认", "#047857"),
    "plan_stale": ("计划已失效", "#B45309"),
    "confirming": ("冻结契约", "#1D4ED8"),
    "executing": ("执行与验收", "#1D4ED8"),
    "verified_pass": ("验收通过", "#047857"),
    "verified_fail": ("验收拒绝", "#B91C1C"),
    "verified_unknown": ("证据不足", "#B45309"),
    "opening_candidate": ("打开候选", "#1D4ED8"),
    "delivery_blocked": ("已阻止打开", "#B91C1C"),
    "needs_clarification": ("需要澄清", "#B45309"),
    "readonly_query_completed": ("只读查询完成", "#0369A1"),
    "planning_paused": ("已暂停规划", "#4B5563"),
    "condition_not_met": ("条件未满足", "#B45309"),
    "plan_not_generated": ("未生成计划", "#B45309"),
    "out_of_scope": ("超出当前范围", "#B45309"),
    "failed": ("执行失败", "#B91C1C"),
}

FAILED_STAGE_LABELS = {
    "confirm_plan": "确认冻结阶段（confirm-plan）",
    "execute_and_verify": "执行与独立验收阶段（execute-and-verify）",
}


def _enable_windows_dpi_awareness():
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def _accepts_kwarg(fn, name):
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


class _DesktopReviewDialog(StandaloneReviewDialog):
    """在清除上次审查结果之前判断 EDA 占用。"""

    def __init__(self, app, **kwargs):
        self.app = app
        super().__init__(app.root, **kwargs)

    def start_review(self):
        if self.app._eda_busy():
            return False
        return super().start_review()

    def _sync_buttons(self):
        super()._sync_buttons()
        if self.app._eda_busy():
            self.start_btn.configure(state=tk.DISABLED)

    def _set_controls_busy(self, busy):
        super()._set_controls_busy(busy)
        self.app._sync_action_buttons()


class BoardGuardDesktopApp:
    """BoardGuard 单窗口桌面应用：模型配置、工程与需求、当前进度、修改计划与验收交付。"""

    def __init__(
        self,
        root,
        *,
        initial_project="",
        initial_task="",
        initial_edit_mode=EDIT_MODE_APPEND,
        cli=None,
        planner_fn=run_desktop_planning,
        confirm_execute_fn=run_desktop_confirm_and_execute,
        open_candidate_fn=open_project_in_gui,
        open_report_fn=None,
        review_fn=run_standalone_review,
        on_close_blocked=None,
        env=None,
        credential_store=None,
        credential_store_factory=None,
        settings_store=None,
        snapshot_reader=None,
        defer_model_credentials=None,
        qa_client_factory=None,
    ):
        self.root = root
        self.cli = cli
        self.planner_fn = planner_fn
        self.confirm_execute_fn = confirm_execute_fn
        self.open_candidate_fn = open_candidate_fn
        self.open_report_fn = open_report_fn
        self.review_fn = review_fn
        self.on_close_blocked = on_close_blocked
        self.env = os.environ if env is None else env

        # 离线测试传入隔离 env（无 APPDATA/USERPROFILE）或自定义凭据桩且未显式给 settings_store 时，
        # 使用内存设置存储，避免读写本机真实用户的模型配置与凭据。
        isolated_test_env = (
            env is not None
            and not str(env.get("APPDATA", "")).strip()
            and not str(env.get("USERPROFILE", "")).strip()
        )
        self._memory_credentials = {}
        if credential_store_factory is not None:
            self._credential_store_factory = credential_store_factory
        elif credential_store is not None or isolated_test_env:
            self._credential_store_factory = lambda target: InMemoryCredentialStore(target, self._memory_credentials)
        else:
            self._credential_store_factory = WindowsCredentialStore

        self._deepseek_credential_store = (
            credential_store
            if credential_store is not None
            else self._credential_store_factory(DEEPSEEK_CREDENTIAL_TARGET)
        )
        # 保留原属性名兼容现有测试引用。
        self._credential_store = self._deepseek_credential_store

        if settings_store is not None:
            self._settings_store = settings_store
        elif credential_store is not None or isolated_test_env:
            self._settings_store = InMemoryModelSettingsStore()
        else:
            self._settings_store = ModelSettingsStore(env=self.env)

        self._saved_api_key = None
        self._saved_custom_endpoint = None
        self._input_key_binding = None
        self._connection_testing = False
        self._fetching_models = False
        self._model_list_endpoint = None
        self._model_feedback = ""
        self._suppress_model_watch = False

        try:
            loaded_settings = self._settings_store.load()
        except (OSError, ValueError, json.JSONDecodeError):
            loaded_settings = default_model_settings()
            self._model_feedback = "本地模型设置无法读取，已恢复默认 DeepSeek。"
        if not isinstance(loaded_settings, dict):
            loaded_settings = default_model_settings()
        merged_settings = default_model_settings()
        merged_settings.update(loaded_settings)
        self._persisted_settings = dict(merged_settings)
        loaded_settings = self._persisted_settings

        displayed_custom_endpoint = loaded_settings["custom_endpoint"]
        if displayed_custom_endpoint:
            try:
                normalize_openai_endpoint(displayed_custom_endpoint)
            except BoardGuardError:
                # 旧设置含无效地址时：清空显示地址、保留当前服务类型、不自动覆盖磁盘文件，等用户主动保存有效地址后覆盖。
                displayed_custom_endpoint = ""
                self._model_feedback = "旧设置中的服务地址无效，已清空显示，请重新填写有效地址并保存。"

        self._events = queue.Queue()
        self._running = False
        self._poll_job = None
        self._plan_request_seq = 0
        self._active_plan_seq = 0
        self._completed_plan_seqs = set()
        self._conn_test_seq = 0
        self._active_conn_test_seq = 0
        self._completed_conn_test_seqs = set()
        self._model_fetch_seq = 0
        self._active_model_fetch_seq = 0
        self._completed_model_fetch_seqs = set()
        self._ignored_stale_events = 0
        self._current_task_dir = ""
        self._pending_plan = None
        self._active_request_signature = None
        self._plan_input_signature = None
        self._last_audit_summary = None
        self._current_report_path = ""
        self._delivery_blocked = False
        self._report_window = None
        self._review_dialog = None
        self._suppress_input_watch = False

        self.root.title("BoardGuard · 嘉立创EDA 工程 AI 受控改版与验收")
        self.root.configure(bg="#F5F7FA")
        self.root.protocol("WM_DELETE_WINDOW", self._on_close_request)

        self._setup_styles()

        self.model_provider_var = tk.StringVar(value=loaded_settings["provider"])
        self.custom_endpoint_var = tk.StringVar(value=displayed_custom_endpoint)
        self.custom_model_var = tk.StringVar(value=loaded_settings["custom_model"])
        self.api_key_var = tk.StringVar(value="")
        self.model_status_var = tk.StringVar(value="")
        self.project_var = tk.StringVar(value=initial_project)
        self.edit_mode_var = tk.StringVar(value=normalize_edit_mode(initial_edit_mode))
        self.stage_badge_var = tk.StringVar(value="空闲")
        self.progress_detail_var = tk.StringVar(value="请选择 .eprj3 工程并输入改版要求，点击「生成计划」。")

        self.plan_status_var = tk.StringVar(value="尚未生成计划")
        self.plan_ref_var = tk.StringVar(value="-")
        self.plan_field_var = tk.StringVar(value="-")
        self.plan_mode_var = tk.StringVar(value="-")
        self.plan_meta_var = tk.StringVar(value="-")
        self.evidence_dir_var = tk.StringVar(value="-")

        self.overview = OverviewController(self, snapshot_reader, qa_client_factory)
        self._build_layout(initial_task=initial_task)
        # 默认按需加载。由外部宿主提供分地址凭据工厂时，保留其原有的启动恢复约定。
        if defer_model_credentials is None:
            defer_model_credentials = credential_store_factory is None
        self._credentials_deferred = defer_model_credentials
        if not self._credentials_deferred:
            self._refresh_active_saved_key(report_error=True)
        self.api_key_entry.bind("<Button-1>", self._on_key_click, add="+")
        self.model_provider_var.trace_add("write", self._on_model_provider_changed)
        self.custom_endpoint_var.trace_add("write", self._on_custom_endpoint_changed)
        self.custom_model_var.trace_add("write", self._on_custom_model_changed)
        self.api_key_var.trace_add("write", self._on_api_key_changed)
        self.project_var.trace_add("write", self._on_input_modified)
        self.edit_mode_var.trace_add("write", self._on_input_modified)
        self._clear_plan_view()
        self._sync_model_controls()
        self._fit_window_geometry()
        self.root.bind("<Destroy>", self._on_root_destroy, add="+")
        self._poll_job = self.root.after(80, self._poll_events)

    def _fit_window_geometry(self):
        self.root.update_idletasks()
        body_req_h = self.plan_body_frame.winfo_reqheight()
        base_req_w = self.root.winfo_reqwidth()
        base_req_h = self.root.winfo_reqheight()
        screen_w = max(800, self.root.winfo_screenwidth())
        screen_h = max(600, self.root.winfo_screenheight())
        # Canvas 自身请求高度保持极小（height=1），默认窗口高度按正文完整展示所需高度计算；
        # 当用户把窗口拉矮（例如 920x668）时，外层滚动区域会平滑收缩并保持顶/底部操作栏可见。
        width = min(max(960, base_req_w + 24), screen_w - 80)
        height = min(max(780, base_req_h + body_req_h + 24), screen_h - 100)
        self.root.geometry(f"{width}x{height}")
        self.root.minsize(min(760, width), min(560, height))
        self._sync_plan_scrollregion()

    def _setup_styles(self):
        style = ttk.Style(self.root)
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        base_font = ("Microsoft YaHei UI", 10)
        bold_font = ("Microsoft YaHei UI", 10, "bold")
        style.configure(".", font=base_font)
        style.configure("App.TFrame", background="#F5F7FA")
        style.configure("Card.TLabelframe", background="#FFFFFF", padding=(10, 6))
        style.configure("Card.TLabelframe.Label", font=bold_font, background="#F5F7FA", foreground="#1F2937")
        style.configure("CardInner.TFrame", background="#FFFFFF")
        style.configure("FieldLabel.TLabel", font=bold_font, background="#FFFFFF", foreground="#374151")
        style.configure("ValueText.TLabel", font=base_font, background="#FFFFFF", foreground="#111827")
        style.configure("Hint.TLabel", font=("Microsoft YaHei UI", 9), background="#FFFFFF", foreground="#6B7280")
        style.configure("Card.TRadiobutton", font=base_font, background="#FFFFFF", foreground="#111827")
        style.configure("Primary.TButton", font=bold_font, padding=(12, 4))

    def _build_layout(self, *, initial_task):
        outer = ttk.Frame(self.root, style="App.TFrame", padding=(12, 6))
        outer.pack(fill=tk.BOTH, expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(4, weight=1)

        # 顶部快捷入口栏：提供独立「审查已有改版」入口（无需 DeepSeek 密钥），不改变下方 AI 改版操作流程。
        top_bar = ttk.Frame(outer, style="App.TFrame")
        top_bar.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        ttk.Label(
            top_bar,
            text="AI 受控改版工作台",
            font=("Microsoft YaHei UI", 10, "bold"),
            background="#F5F7FA",
            foreground="#1F2937",
        ).pack(side=tk.LEFT)
        self.open_review_btn = ttk.Button(
            top_bar,
            text="审查已有改版",
            command=self.open_review_dialog,
        )
        self.open_review_btn.pack(side=tk.RIGHT)
        self.open_overview_btn = ttk.Button(
            top_bar, text="工程概览（无需密钥）", command=self.open_overview_dialog,
        )
        self.open_overview_btn.pack(side=tk.RIGHT, padx=(0, 8))
        self.overview_notice = ttk.Label(top_bar, foreground="#994507", background="#F5F7FA")
        self.overview_notice.pack(side=tk.RIGHT)

        # 1. 模型区域（默认 DeepSeek 与自定义 OpenAI 兼容共用同一套测试、保存与移除操作）
        model_frame = ttk.LabelFrame(outer, text="1. 模型", style="Card.TLabelframe")
        model_frame.grid(row=1, column=0, sticky="ew", pady=(0, 4))
        model_frame.columnconfigure(1, weight=1)

        ttk.Label(model_frame, text="配置：", style="FieldLabel.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 6), pady=2)
        provider_row = ttk.Frame(model_frame, style="CardInner.TFrame")
        provider_row.grid(row=0, column=1, columnspan=2, sticky="w", pady=2)
        self.deepseek_provider_radio = ttk.Radiobutton(
            provider_row,
            text=f"{MODEL_PROVIDER_LABELS[MODEL_PROVIDER_DEEPSEEK]}（{DEEPSEEK_MODEL}）",
            value=MODEL_PROVIDER_DEEPSEEK,
            variable=self.model_provider_var,
            style="Card.TRadiobutton",
        )
        self.deepseek_provider_radio.pack(side=tk.LEFT, padx=(0, 16))
        self.custom_provider_radio = ttk.Radiobutton(
            provider_row,
            text=MODEL_PROVIDER_LABELS[MODEL_PROVIDER_CUSTOM],
            value=MODEL_PROVIDER_CUSTOM,
            variable=self.model_provider_var,
            style="Card.TRadiobutton",
        )
        self.custom_provider_radio.pack(side=tk.LEFT)

        # 自定义 OpenAI 兼容专用行：仅在选择自定义时显示。
        self.custom_endpoint_label = ttk.Label(model_frame, text="服务地址：", style="FieldLabel.TLabel")
        self.custom_endpoint_label.grid(row=1, column=0, sticky="w", padx=(0, 6), pady=2)
        self.custom_fields_row = ttk.Frame(model_frame, style="CardInner.TFrame")
        self.custom_fields_row.grid(row=1, column=1, columnspan=2, sticky="ew", pady=2)
        self.custom_fields_row.columnconfigure(0, weight=3)
        self.custom_fields_row.columnconfigure(2, weight=1)
        self.custom_endpoint_entry = ttk.Entry(self.custom_fields_row, textvariable=self.custom_endpoint_var)
        self.custom_endpoint_entry.grid(row=0, column=0, sticky="ew")
        ttk.Label(self.custom_fields_row, text="模型名称：", style="FieldLabel.TLabel").grid(
            row=0, column=1, sticky="w", padx=(10, 4)
        )
        self.custom_model_entry = ttk.Combobox(self.custom_fields_row, textvariable=self.custom_model_var, width=22)
        self.custom_model_entry.grid(row=0, column=2, sticky="ew")
        self.fetch_models_btn = ttk.Button(self.custom_fields_row, text="获取模型", command=self.start_model_discovery)
        self.fetch_models_btn.grid(row=0, column=3, padx=(6, 0))

        ttk.Label(model_frame, text="API 密钥：", style="FieldLabel.TLabel").grid(row=2, column=0, sticky="w", padx=(0, 6), pady=2)
        self.api_key_entry = ttk.Entry(model_frame, textvariable=self.api_key_var, show="*")
        self.api_key_entry.grid(row=2, column=1, sticky="ew", pady=2)
        self.test_connection_btn = ttk.Button(model_frame, text="测试连接", command=self.start_connection_test)
        self.test_connection_btn.grid(row=2, column=2, sticky="e", padx=(8, 0), pady=2)

        self.model_status_label = ttk.Label(model_frame, textvariable=self.model_status_var, style="Hint.TLabel", wraplength=620)
        self.model_status_label.grid(row=3, column=0, columnspan=2, sticky="w", pady=(1, 0))
        credential_actions = ttk.Frame(model_frame, style="CardInner.TFrame")
        credential_actions.grid(row=3, column=2, sticky="e", padx=(8, 0), pady=(1, 0))
        self.save_model_settings_btn = ttk.Button(credential_actions, text="保存设置", command=self.save_model_settings)
        self.save_model_settings_btn.pack(side=tk.LEFT)
        self.clear_saved_key_btn = ttk.Button(credential_actions, text="移除已存密钥", command=self.clear_saved_model_key)
        self.clear_saved_key_btn.pack(side=tk.LEFT, padx=(4, 0))
        model_frame.bind(
            "<Configure>",
            lambda event: self.model_status_label.configure(
                wraplength=max(240, event.width - credential_actions.winfo_reqwidth() - 34)
            ),
        )

        # 2. 工程与需求区域
        input_frame = ttk.LabelFrame(outer, text="2. 工程与需求", style="Card.TLabelframe")
        input_frame.grid(row=2, column=0, sticky="ew", pady=(0, 4))
        input_frame.columnconfigure(1, weight=1)

        ttk.Label(input_frame, text="工程文件：", style="FieldLabel.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=2)
        self.project_entry = ttk.Entry(input_frame, textvariable=self.project_var)
        self.project_entry.grid(row=0, column=1, sticky="ew", pady=2)
        self.browse_btn = ttk.Button(input_frame, text="选择 .eprj3...", command=self._choose_project_file)
        self.browse_btn.grid(row=0, column=2, sticky="e", padx=(8, 0), pady=2)

        ttk.Label(input_frame, text="改版要求：", style="FieldLabel.TLabel").grid(row=1, column=0, sticky="nw", padx=(0, 8), pady=2)
        self.task_text = tk.Text(
            input_frame,
            width=54,
            height=2,
            wrap=tk.WORD,
            font=("Microsoft YaHei UI", 10),
            relief=tk.SOLID,
            borderwidth=1,
            padx=6,
            pady=3,
        )
        self.task_text.grid(row=1, column=1, sticky="ew", pady=2)
        self._suppress_input_watch = True
        if initial_task:
            self.task_text.insert("1.0", initial_task)
        self.task_text.edit_modified(False)
        self._suppress_input_watch = False
        self.task_text.bind("<<Modified>>", self._on_task_text_modified)
        self.task_text.bind("<KeyRelease>", self._on_input_modified)

        self.generate_btn = ttk.Button(
            input_frame,
            text="生成计划",
            style="Primary.TButton",
            command=self.start_planning,
        )
        self.generate_btn.grid(row=1, column=2, rowspan=2, sticky="ns", padx=(8, 0), pady=2)

        ttk.Label(input_frame, text="修改方式：", style="FieldLabel.TLabel").grid(row=2, column=0, sticky="w", padx=(0, 8), pady=(2, 0))
        mode_row = ttk.Frame(input_frame, style="CardInner.TFrame")
        mode_row.grid(row=2, column=1, sticky="w", pady=(2, 0))
        self.append_mode_radio = ttk.Radiobutton(
            mode_row,
            text=EDIT_MODE_LABELS[EDIT_MODE_APPEND],
            value=EDIT_MODE_APPEND,
            variable=self.edit_mode_var,
            style="Card.TRadiobutton",
        )
        self.append_mode_radio.pack(side=tk.LEFT, padx=(0, 16))
        self.replace_mode_radio = ttk.Radiobutton(
            mode_row,
            text=EDIT_MODE_LABELS[EDIT_MODE_REPLACE],
            value=EDIT_MODE_REPLACE,
            variable=self.edit_mode_var,
            style="Card.TRadiobutton",
        )
        self.replace_mode_radio.pack(side=tk.LEFT)

        # 3. 当前进度区域
        progress_frame = ttk.LabelFrame(outer, text="3. 当前进度", style="Card.TLabelframe")
        progress_frame.grid(row=3, column=0, sticky="ew", pady=(0, 4))
        progress_frame.columnconfigure(1, weight=1)

        self.stage_badge = tk.Label(
            progress_frame,
            textvariable=self.stage_badge_var,
            font=("Microsoft YaHei UI", 10, "bold"),
            fg="#FFFFFF",
            bg="#4B5563",
            padx=10,
            pady=2,
        )
        self.stage_badge.grid(row=0, column=0, sticky="w", padx=(0, 10), pady=1)

        self.progress_label = ttk.Label(
            progress_frame,
            textvariable=self.progress_detail_var,
            style="ValueText.TLabel",
            wraplength=700,
        )
        self.progress_label.grid(row=0, column=1, sticky="w", pady=1)
        progress_frame.bind(
            "<Configure>",
            lambda event: self.progress_label.configure(wraplength=max(260, event.width - 140)),
        )

        self.progress_bar = ttk.Progressbar(progress_frame, mode="indeterminate")
        self.progress_bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 0))

        # 4. 修改计划与验收结果区域：顶部状态/确认栏与底部证据交付栏固定，中间正文可垂直滚动。
        plan_frame = ttk.LabelFrame(outer, text="4. 修改计划与验收结果", style="Card.TLabelframe")
        plan_frame.grid(row=4, column=0, sticky="nsew")
        plan_frame.columnconfigure(0, weight=1)
        plan_frame.rowconfigure(1, weight=1)

        summary_row = ttk.Frame(plan_frame, style="CardInner.TFrame")
        summary_row.grid(row=0, column=0, sticky="ew", pady=(0, 4))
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
        ttk.Label(summary_row, textvariable=self.plan_ref_var, style="ValueText.TLabel").pack(side=tk.LEFT, padx=(2, 14))
        ttk.Label(summary_row, text="字段：", style="FieldLabel.TLabel").pack(side=tk.LEFT)
        ttk.Label(summary_row, textvariable=self.plan_field_var, style="ValueText.TLabel").pack(side=tk.LEFT, padx=(2, 14))
        ttk.Label(summary_row, text="方式：", style="FieldLabel.TLabel").pack(side=tk.LEFT)
        ttk.Label(summary_row, textvariable=self.plan_mode_var, style="ValueText.TLabel").pack(side=tk.LEFT, padx=(2, 14))

        self.confirm_btn = ttk.Button(
            summary_row,
            text="确认执行",
            style="Primary.TButton",
            command=self.confirm_and_execute,
            state=tk.DISABLED,
        )
        self.confirm_btn.pack(side=tk.RIGHT)

        scroll_container = ttk.Frame(plan_frame, style="CardInner.TFrame")
        scroll_container.grid(row=1, column=0, sticky="nsew")
        scroll_container.columnconfigure(0, weight=1)
        scroll_container.rowconfigure(0, weight=1)

        self.plan_body_canvas = tk.Canvas(
            scroll_container,
            bg="#FFFFFF",
            height=1,
            highlightthickness=0,
            borderwidth=0,
        )
        self.plan_body_scrollbar = ttk.Scrollbar(
            scroll_container,
            orient=tk.VERTICAL,
            command=self.plan_body_canvas.yview,
        )
        self.plan_body_canvas.configure(yscrollcommand=self.plan_body_scrollbar.set)
        self.plan_body_canvas.grid(row=0, column=0, sticky="nsew")
        self.plan_body_scrollbar.grid(row=0, column=1, sticky="ns")

        self.plan_body_frame = ttk.Frame(self.plan_body_canvas, style="CardInner.TFrame", padding=(0, 2, 6, 4))
        self.plan_body_frame.columnconfigure(1, weight=1)
        self._plan_body_window = self.plan_body_canvas.create_window(
            (0, 0),
            window=self.plan_body_frame,
            anchor="nw",
        )
        self.plan_body_frame.bind("<Configure>", self._sync_plan_scrollregion)
        self.plan_body_canvas.bind("<Configure>", self._on_plan_canvas_configure)

        meta_label = ttk.Label(self.plan_body_frame, text="对象标识：", style="FieldLabel.TLabel")
        meta_label.grid(row=0, column=0, sticky="w", padx=(0, 8), pady=2)
        self.plan_meta_label = ttk.Label(self.plan_body_frame, textvariable=self.plan_meta_var, style="Hint.TLabel", wraplength=640)
        self.plan_meta_label.grid(row=0, column=1, sticky="w", pady=2)

        old_label = ttk.Label(self.plan_body_frame, text="旧值：", style="FieldLabel.TLabel")
        old_label.grid(row=1, column=0, sticky="nw", padx=(0, 8), pady=3)
        old_box, self.old_value_text = self._make_readonly_text(self.plan_body_frame, height=3)
        old_box.grid(row=1, column=1, sticky="ew", pady=3)

        new_label_col = ttk.Frame(self.plan_body_frame, style="CardInner.TFrame")
        new_label_col.grid(row=2, column=0, sticky="nw", padx=(0, 8), pady=3)
        new_label = ttk.Label(new_label_col, text="拟改值：", style="FieldLabel.TLabel")
        new_label.pack(anchor="w")
        self.append_legend_label = tk.Label(
            new_label_col,
            text="新增高亮",
            font=("Microsoft YaHei UI", 8, "bold"),
            fg="#065F46",
            bg="#BBF7D0",
            padx=5,
            pady=1,
        )
        new_box, self.new_value_text = self._make_readonly_text(self.plan_body_frame, height=3)
        self.new_value_text.tag_configure(
            "appended_highlight",
            background="#BBF7D0",
            foreground="#065F46",
            font=("Microsoft YaHei UI", 10, "bold"),
        )
        new_box.grid(row=2, column=1, sticky="ew", pady=3)

        scope_label = ttk.Label(self.plan_body_frame, text="允许范围：", style="FieldLabel.TLabel")
        scope_label.grid(row=3, column=0, sticky="nw", padx=(0, 8), pady=3)
        scope_box, self.scope_text = self._make_readonly_text(self.plan_body_frame, height=3)
        scope_box.grid(row=3, column=1, sticky="ew", pady=3)

        result_label = ttk.Label(self.plan_body_frame, text="验收结果：", style="FieldLabel.TLabel")
        result_label.grid(row=4, column=0, sticky="nw", padx=(0, 8), pady=3)
        result_box, self.result_text = self._make_readonly_text(self.plan_body_frame, height=4)
        result_box.grid(row=4, column=1, sticky="ew", pady=3)

        for widget in (
            self.plan_body_canvas,
            self.plan_body_frame,
            meta_label,
            self.plan_meta_label,
            old_label,
            new_label_col,
            new_label,
            self.append_legend_label,
            scope_label,
            result_label,
        ):
            widget.bind("<MouseWheel>", self._on_plan_canvas_mousewheel)

        # 底部固定交付与证据操作栏
        ev_row = ttk.Frame(plan_frame, style="CardInner.TFrame")
        ev_row.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        ev_row.columnconfigure(1, weight=1)
        ttk.Label(ev_row, text="证据目录：", style="FieldLabel.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.evidence_entry = ttk.Entry(ev_row, textvariable=self.evidence_dir_var, state="readonly")
        self.evidence_entry.grid(row=0, column=1, sticky="ew")

        self.open_candidate_btn = ttk.Button(
            ev_row,
            text="打开候选工程",
            command=self.open_candidate_project,
            state=tk.DISABLED,
        )
        self.open_candidate_btn.grid(row=0, column=2, sticky="e", padx=(8, 0))

        self.view_report_btn = ttk.Button(
            ev_row,
            text="查看验收报告",
            command=self.open_verification_report,
            state=tk.DISABLED,
        )
        self.view_report_btn.grid(row=0, column=3, sticky="e", padx=(6, 0))

        self.open_dir_btn = ttk.Button(
            ev_row,
            text="打开证据目录",
            command=self._open_evidence_dir,
            state=tk.DISABLED,
        )
        self.open_dir_btn.grid(row=0, column=4, sticky="e", padx=(6, 0))

    def _sync_plan_scrollregion(self, _event=None):
        bbox = self.plan_body_canvas.bbox("all")
        if bbox is not None:
            self.plan_body_canvas.configure(scrollregion=bbox)

    def _on_plan_canvas_configure(self, event):
        self.plan_body_canvas.itemconfigure(self._plan_body_window, width=event.width)
        self.plan_meta_label.configure(wraplength=max(260, event.width - 110))
        self._sync_plan_scrollregion()

    def _on_plan_canvas_mousewheel(self, event):
        if event.delta == 0:
            return
        step = -1 if event.delta > 0 else 1
        self.plan_body_canvas.yview_scroll(step, "units")
        return "break"

    def _on_readonly_text_mousewheel(self, widget, event):
        if event.delta == 0:
            return
        first, last = widget.yview()
        scrolling_up = event.delta > 0
        # 文本框内部还有可滚动内容时由文本框自身滚动，否则交由外层计划正文滚动。
        if (scrolling_up and first > 0.0) or (not scrolling_up and last < 1.0):
            widget.yview_scroll(-1 if scrolling_up else 1, "units")
            return "break"
        return self._on_plan_canvas_mousewheel(event)

    def scroll_plan_to_top(self):
        """将计划正文与各只读文字框滚回顶部。"""
        self._sync_plan_scrollregion()
        self.plan_body_canvas.yview_moveto(0.0)
        for widget in (self.old_value_text, self.new_value_text, self.scope_text, self.result_text):
            widget.yview_moveto(0.0)

    def scroll_to_verification_result(self):
        """在小窗口内容超出可视区时滚向验收结果区，方便直接阅读验收结论。"""
        self.root.update_idletasks()
        self._sync_plan_scrollregion()
        first, last = self.plan_body_canvas.yview()
        if last < 1.0 or first > 0.0:
            self.plan_body_canvas.yview_moveto(1.0)
        self.result_text.yview_moveto(0.0)

    def _make_readonly_text(self, parent, height):
        container = ttk.Frame(parent, style="CardInner.TFrame")
        container.columnconfigure(0, weight=1)
        container.rowconfigure(0, weight=1)
        widget = tk.Text(
            container,
            width=54,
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
        scrollbar = ttk.Scrollbar(container, orient=tk.VERTICAL, command=widget.yview)
        widget.configure(yscrollcommand=scrollbar.set)
        widget.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        widget.bind("<MouseWheel>", lambda event, w=widget: self._on_readonly_text_mousewheel(w, event))
        return container, widget

    @staticmethod
    def _set_text(widget, text):
        widget.configure(state=tk.NORMAL)
        widget.delete("1.0", tk.END)
        widget.insert("1.0", text)
        widget.configure(state=tk.DISABLED)

    def _set_new_value_text(self, text, *, append_prefix_len=None):
        widget = self.new_value_text
        widget.configure(state=tk.NORMAL)
        widget.delete("1.0", tk.END)
        widget.tag_remove("appended_highlight", "1.0", tk.END)
        if append_prefix_len is not None and 0 <= append_prefix_len < len(text):
            prefix = text[:append_prefix_len]
            suffix = text[append_prefix_len:]
            widget.insert("1.0", prefix)
            start_idx = widget.index("end-1c")
            widget.insert(start_idx, suffix, ("appended_highlight",))
            self.append_legend_label.pack(anchor="w", pady=(3, 0))
        else:
            widget.insert("1.0", text)
            self.append_legend_label.pack_forget()
        widget.configure(state=tk.DISABLED)

    def _current_input_signature(self):
        return (
            self.project_var.get().strip(),
            self.task_text.get("1.0", tk.END).strip(),
            self.edit_mode_var.get().strip(),
        )

    def _on_task_text_modified(self, _event=None):
        try:
            self.task_text.edit_modified(False)
        except tk.TclError:
            return
        self._on_input_modified()

    def _on_input_modified(self, *_args):
        if self._suppress_input_watch or self._running or self._pending_plan is None:
            return
        if self._plan_input_signature is not None and self._current_input_signature() != self._plan_input_signature:
            self._invalidate_pending_plan()

    def _invalidate_pending_plan(self):
        self._pending_plan = None
        self._plan_input_signature = None
        self.plan_status_var.set("计划已失效")
        self.plan_status_badge.configure(fg="#FFFFFF", bg="#B45309")
        self._set_stage("plan_stale", "工程、改版要求或修改方式已变化，旧计划已停止可执行，请重新点击「生成计划」。")
        self._set_text(
            self.result_text,
            "工程路径、改版要求或修改方式已变化，当前屏幕计划已失效；请重新点击「生成计划」。",
        )
        self._sync_action_buttons()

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

    def open_verification_report(self):
        """查看当前任务的独立验收报告（支持注入自定义查看回调）。"""
        if not self._current_report_path or not Path(self._current_report_path).is_file():
            return False
        if self.open_report_fn is not None:
            self.open_report_fn(self._current_report_path)
            return True
        self._show_report_dialog(Path(self._current_report_path))
        return True

    def open_overview_dialog(self):
        return self.overview.open()

    def open_review_dialog(self, *, initial_baseline="", initial_candidate="", initial_rule=""):
        """打开或置顶「审查已有改版」独立审查小窗口。"""
        if self._review_dialog is not None:
            try:
                if self._review_dialog.window.winfo_exists():
                    self._review_dialog.window.deiconify()
                    self._review_dialog.window.lift()
                    self._review_dialog.window.focus_force()
                    return self._review_dialog
            except tk.TclError:
                self._review_dialog = None
        self._review_dialog = _DesktopReviewDialog(
            self,
            cli=self.cli,
            review_fn=self.review_fn,
            open_report_fn=self.open_report_fn,
            on_close_blocked=self.on_close_blocked,
            initial_baseline=initial_baseline,
            initial_candidate=initial_candidate,
            initial_rule=initial_rule,
        )
        return self._review_dialog

    def _show_report_dialog(self, report_path):
        self._report_window = show_json_report_window(self.root, report_path, self._report_window)

    def _is_review_running(self):
        if self._review_dialog is None:
            return False
        try:
            return bool(self._review_dialog.window.winfo_exists() and self._review_dialog._running)
        except tk.TclError:
            return False

    def _on_close_request(self):
        """后台改版任务或独立审查执行期间阻止关闭主窗口，避免中断改图或验收证据写入。"""
        if self._running or self.overview.capturing:
            message = ("工程概览正在读取，请等待采集结束后再关闭窗口。" if self.overview.capturing
                       else "当前任务正在执行中，请等待本轮结束后再关闭窗口。")
            if self.on_close_blocked is not None:
                self.on_close_blocked(message)
            else:
                messagebox.showwarning("任务执行中", message, parent=self.root)
            return False
        if self._is_review_running():
            message = "独立审查正在进行，请等待结束后再关闭。"
            if self.on_close_blocked is not None:
                self.on_close_blocked(message)
            else:
                messagebox.showwarning("独立审查进行中", message, parent=self.root)
            return False
        self.root.destroy()
        return True

    def _set_stage(self, stage_key, detail_text):
        label, color = STAGE_LABELS.get(stage_key, ("处理中", "#1D4ED8"))
        self.stage_badge_var.set(label)
        self.stage_badge.configure(bg=color)
        self.progress_detail_var.set(detail_text)

    def _eda_busy(self, *, include_qa=True):
        return (self._running or self.overview.capturing or self.overview.session_warning
                or self._is_review_running() or (include_qa and self.overview.asking))

    def _sync_action_buttons(self):
        """根据当前是否忙碌、是否待确认与是否通过独立验收，精确同步各操作按钮状态。"""
        busy = self._eda_busy()
        model_busy = self._connection_testing or self._fetching_models
        self.generate_btn.configure(state=tk.DISABLED if busy or model_busy else tk.NORMAL)
        if self._review_dialog and self._review_dialog.window.winfo_exists():
            self._review_dialog.start_btn.configure(state=tk.DISABLED if busy else tk.NORMAL)
        notice = ""
        if self.overview.session_warning:
            notice = "请在概览查看会话提示"
        elif self.overview.capturing:
            notice = "正在读取工程"
        elif self.overview.asking:
            notice = "只读问答中"
        self.overview_notice.configure(text=notice)
        self.overview.sync_buttons()
        if self._running:
            self.confirm_btn.configure(state=tk.DISABLED)
            self.open_candidate_btn.configure(state=tk.DISABLED)
            self.view_report_btn.configure(state=tk.DISABLED)
            return

        can_confirm = not busy and self._pending_plan is not None
        can_open_candidate = (
            not busy and not self._delivery_blocked and is_candidate_delivery_eligible(self._last_audit_summary)
        )
        can_view_report = bool(self._current_report_path and Path(self._current_report_path).is_file())
        can_open_dir = bool(self._current_task_dir and Path(self._current_task_dir).is_dir())

        self.confirm_btn.configure(state=tk.NORMAL if can_confirm else tk.DISABLED)
        self.open_candidate_btn.configure(state=tk.NORMAL if can_open_candidate else tk.DISABLED)
        self.view_report_btn.configure(state=tk.NORMAL if can_view_report else tk.DISABLED)
        self.open_dir_btn.configure(state=tk.NORMAL if can_open_dir else tk.DISABLED)

    def _clear_plan_view(self, status_text="尚未生成计划"):
        self._current_task_dir = ""
        self._pending_plan = None
        self._plan_input_signature = None
        self._last_audit_summary = None
        self._current_report_path = ""
        self._delivery_blocked = False
        self.plan_status_var.set(status_text)
        self.plan_status_badge.configure(fg="#374151", bg="#E5E7EB")
        self.plan_ref_var.set("-")
        self.plan_field_var.set("-")
        self.plan_mode_var.set("-")
        self.plan_meta_var.set("-")
        self.evidence_dir_var.set("-")
        self._set_text(self.old_value_text, "")
        self._set_new_value_text("")
        self._set_text(self.scope_text, "")
        self._set_text(self.result_text, "")
        self._sync_action_buttons()
        self.scroll_plan_to_top()

    def _get_custom_credential_store(self, normalized_endpoint):
        target = custom_endpoint_credential_target(normalized_endpoint)
        return self._credential_store_factory(target)

    def _try_normalize_custom_endpoint(self):
        raw = self.custom_endpoint_var.get().strip()
        if not raw:
            return None
        try:
            return normalize_openai_endpoint(raw)
        except BoardGuardError:
            return None

    def _custom_endpoint_validation_hint(self):
        raw = self.custom_endpoint_var.get().strip()
        if not raw:
            return "请输入自定义服务地址"
        try:
            normalize_openai_endpoint(raw)
        except BoardGuardError as exc:
            return exc.message
        return None

    def _active_key_binding_scope(self):
        provider = self.model_provider_var.get().strip() or MODEL_PROVIDER_DEEPSEEK
        if provider == MODEL_PROVIDER_DEEPSEEK:
            return (MODEL_PROVIDER_DEEPSEEK, DEEPSEEK_API_URL)
        normalized = self._try_normalize_custom_endpoint()
        if not normalized:
            return None
        return (MODEL_PROVIDER_CUSTOM, normalized)

    def _clear_input_key(self):
        self._input_key_binding = None
        if self.api_key_var.get():
            self._suppress_model_watch = True
            try:
                self.api_key_var.set("")
            finally:
                self._suppress_model_watch = False

    def _resolve_bound_input_key(self, provider, normalized_endpoint):
        raw_key = self.api_key_var.get().strip()
        if not raw_key:
            return ""
        expected_scope = (
            (MODEL_PROVIDER_DEEPSEEK, DEEPSEEK_API_URL)
            if provider == MODEL_PROVIDER_DEEPSEEK
            else (MODEL_PROVIDER_CUSTOM, normalized_endpoint)
        )
        if self._input_key_binding != expected_scope:
            self._clear_input_key()
            return ""
        return raw_key

    def _resolve_model_profile_for_action(self, *, require_key, require_model=True):
        """「测试连接」「生成计划」「保存设置」共用的地址校验与分地址凭据解析规则。"""
        provider = self.model_provider_var.get().strip() or MODEL_PROVIDER_DEEPSEEK
        if self._credentials_deferred and provider == MODEL_PROVIDER_DEEPSEEK:
            self._refresh_active_saved_key(report_error=True)
        if provider == MODEL_PROVIDER_CUSTOM:
            raw_endpoint = self.custom_endpoint_var.get().strip()
            normalized_endpoint = normalize_openai_endpoint(raw_endpoint)
            model_name = self.custom_model_var.get().strip()
            if require_model and not model_name:
                raise BoardGuardError("INVALID_MODEL_NAME", "请输入模型名称", exit_code=2)
            input_key = self._resolve_bound_input_key(MODEL_PROVIDER_CUSTOM, normalized_endpoint)
            try:
                saved_key = self._load_saved_key_for_custom_endpoint(normalized_endpoint)
            except (OSError, ValueError):
                saved_key = None
            self._saved_api_key = saved_key
            self._saved_custom_endpoint = normalized_endpoint
            self._credentials_deferred = False
            resolved_key = ""
            cred_source = ""
            if require_key:
                resolved_key, cred_source = resolve_custom_api_key(input_key, saved_key=saved_key)
            return {
                "provider": MODEL_PROVIDER_CUSTOM,
                "raw_endpoint": raw_endpoint,
                "normalized_endpoint": normalized_endpoint,
                "model_name": model_name,
                "input_key": input_key,
                "saved_key": saved_key,
                "resolved_key": resolved_key,
                "cred_source": cred_source,
            }

        input_key = self._resolve_bound_input_key(MODEL_PROVIDER_DEEPSEEK, DEEPSEEK_API_URL)
        saved_key = self._saved_api_key
        resolved_key = ""
        cred_source = ""
        if require_key:
            resolved_key, cred_source = resolve_deepseek_api_key(input_key, self.env, saved_key=saved_key)
        return {
            "provider": MODEL_PROVIDER_DEEPSEEK,
            "raw_endpoint": DEEPSEEK_API_URL,
            "normalized_endpoint": DEEPSEEK_API_URL,
            "model_name": DEEPSEEK_MODEL,
            "input_key": input_key,
            "saved_key": saved_key,
            "resolved_key": resolved_key,
            "cred_source": cred_source,
        }

    def _load_saved_key_for_custom_endpoint(self, normalized_endpoint):
        if not normalized_endpoint:
            return None
        return self._get_custom_credential_store(normalized_endpoint).load()

    def _on_key_click(self, _event):
        if self._credentials_deferred:
            self._refresh_active_saved_key(report_error=True)
            self._sync_model_controls()

    def _refresh_active_saved_key(self, *, report_error=False):
        self._credentials_deferred = False
        provider = self.model_provider_var.get()
        self._saved_api_key = None
        self._saved_custom_endpoint = None
        if provider == MODEL_PROVIDER_CUSTOM:
            normalized = self._try_normalize_custom_endpoint()
            if not normalized:
                return
            try:
                self._saved_api_key = self._load_saved_key_for_custom_endpoint(normalized)
                self._saved_custom_endpoint = normalized
            except (OSError, ValueError):
                if report_error:
                    self._model_feedback = "无法读取当前服务地址已保存的密钥，请重新输入。"
            return

        try:
            self._saved_api_key = self._deepseek_credential_store.load()
        except (OSError, ValueError):
            if report_error:
                self._model_feedback = "无法读取已保存的密钥，请重新输入。"

    def _get_planning_timeout_seconds(self):
        raw = self._persisted_settings.get("planning_timeout_seconds", DEFAULT_PLANNING_TIMEOUT_SECONDS)
        try:
            return validate_timeout_seconds(
                raw,
                min_seconds=MIN_TIMEOUT_SECONDS,
                max_seconds=MAX_TIMEOUT_SECONDS,
                field_label="模型规划请求超时",
            )
        except BoardGuardError:
            return DEFAULT_PLANNING_TIMEOUT_SECONDS

    def _get_connection_test_timeout_seconds(self):
        raw = self._persisted_settings.get("connection_test_timeout_seconds", DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS)
        try:
            return validate_timeout_seconds(
                raw,
                min_seconds=MIN_TIMEOUT_SECONDS,
                max_seconds=MAX_TIMEOUT_SECONDS,
                field_label="模型连接测试超时",
            )
        except BoardGuardError:
            return DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS

    def _current_model_settings_snapshot(self):
        return {
            "settings_version": 1,
            "provider": self.model_provider_var.get().strip() or MODEL_PROVIDER_DEEPSEEK,
            "custom_endpoint": self.custom_endpoint_var.get().strip(),
            "custom_model": self.custom_model_var.get().strip(),
            "planning_timeout_seconds": self._get_planning_timeout_seconds(),
            "connection_test_timeout_seconds": self._get_connection_test_timeout_seconds(),
        }

    def _sync_model_controls(self):
        busy = self._running or self._connection_testing or self._fetching_models
        state = tk.DISABLED if busy else tk.NORMAL
        is_custom = self.model_provider_var.get() == MODEL_PROVIDER_CUSTOM

        if is_custom:
            self.custom_endpoint_label.grid()
            self.custom_fields_row.grid()
        else:
            self.custom_endpoint_label.grid_remove()
            self.custom_fields_row.grid_remove()

        self.deepseek_provider_radio.configure(state=state)
        self.custom_provider_radio.configure(state=state)
        self.custom_endpoint_entry.configure(state=state)
        self.custom_model_entry.configure(state=state)
        self.generate_btn.configure(state=tk.DISABLED if self._eda_busy() else state)
        self.api_key_entry.configure(state=state)
        self.test_connection_btn.configure(state=state)
        self.fetch_models_btn.configure(state=state)

        active_scope = self._active_key_binding_scope()
        has_bound_input = bool(self.api_key_var.get().strip()) and (self._input_key_binding == active_scope)
        settings_dirty = self._current_model_settings_snapshot() != self._persisted_settings
        can_save = (has_bound_input or settings_dirty) and not busy
        self.save_model_settings_btn.configure(state=tk.NORMAL if can_save else tk.DISABLED)
        self.clear_saved_key_btn.configure(state=tk.NORMAL if self._saved_api_key and not busy else tk.DISABLED)

        if self._credentials_deferred:
            hint = "点击密钥框可检查已存密钥。查看工程可直接点击上方「工程概览」。"
        elif is_custom:
            endpoint_error_hint = self._custom_endpoint_validation_hint()
            model_name = self.custom_model_var.get().strip()
            if endpoint_error_hint is not None:
                hint = endpoint_error_hint
            elif not (has_bound_input or self._saved_api_key):
                hint = "请输入当前服务地址的 API 密钥"
            elif not model_name:
                hint = "" if self._model_feedback else "点击「获取模型」，或手动输入模型名称"
            elif self._saved_api_key:
                hint = "当前地址已保存密钥" if not has_bound_input else "优先使用输入的密钥"
            elif has_bound_input:
                hint = "可保存设置与当前地址密钥"
            else:
                hint = "请输入当前服务地址的 API 密钥"
        else:
            if self._saved_api_key:
                hint = "已保存密钥" if not has_bound_input else "优先使用输入的密钥"
            elif has_bound_input:
                hint = "可将密钥保存到本机"
            elif str(self.env.get(API_KEY_ENV_NAME, "")).strip():
                hint = "使用环境变量中的密钥"
            else:
                hint = "请输入 DeepSeek API 密钥"

        parts = [hint]
        if self._model_feedback and self._model_feedback != hint:
            parts.append(self._model_feedback)
        self.model_status_var.set(" · ".join(filter(None, parts)))

    def _clear_model_choices(self, *, clear_selection=False):
        was_discovered = self.custom_model_var.get() in self.custom_model_entry["values"]
        self.custom_model_entry.configure(values=())
        self._model_list_endpoint = None
        if clear_selection and was_discovered:
            self.custom_model_var.set("")

    def _on_model_provider_changed(self, *_args):
        if self._suppress_model_watch:
            return
        # 切换模型配置时清空并解绑输入框中的密钥，防止跨配置误发。
        self._clear_input_key()
        self._clear_model_choices()
        self._model_feedback = ""
        self._refresh_active_saved_key(report_error=True)
        self._sync_model_controls()

    def _on_custom_endpoint_changed(self, *_args):
        if self._suppress_model_watch:
            return
        self._model_feedback = ""
        if self.model_provider_var.get() == MODEL_PROVIDER_CUSTOM:
            new_scope = self._active_key_binding_scope()
            if self._model_list_endpoint and (new_scope is None or new_scope[1] != self._model_list_endpoint):
                self._clear_model_choices(clear_selection=True)
            # 仅当修改前后规范化地址等价时保留原输入密钥；切到其他服务或无效地址时立刻清空并解绑。
            if self.api_key_var.get() and (new_scope is None or self._input_key_binding != new_scope):
                self._clear_input_key()
            elif new_scope is None:
                self._input_key_binding = None
            self._refresh_active_saved_key(report_error=True)
        self._sync_model_controls()

    def _on_custom_model_changed(self, *_args):
        if self._suppress_model_watch:
            return
        self._model_feedback = ""
        self._sync_model_controls()

    def _on_api_key_changed(self, *_args):
        if self._suppress_model_watch:
            return
        if self.api_key_var.get().strip():
            # 只有在有效地址下输入的密钥才与当前地址绑定；地址无效时绑定为空，绝不被复用。
            self._input_key_binding = self._active_key_binding_scope()
        else:
            self._input_key_binding = None
        if self.model_provider_var.get() == MODEL_PROVIDER_CUSTOM:
            self._clear_model_choices()
        self._model_feedback = ""
        self._sync_model_controls()

    def save_model_settings(self):
        if self._running or self._connection_testing or self._fetching_models:
            return False

        provider = self.model_provider_var.get().strip() or MODEL_PROVIDER_DEEPSEEK

        if provider == MODEL_PROVIDER_CUSTOM:
            try:
                profile = self._resolve_model_profile_for_action(require_key=False, require_model=True)
            except BoardGuardError as exc:
                self._model_feedback = "请输入模型名称后再保存。" if exc.code == "INVALID_MODEL_NAME" else exc.message
                self._sync_model_controls()
                return False

            key = profile["input_key"]
            normalized_endpoint = profile["normalized_endpoint"]
            if key:
                try:
                    self._get_custom_credential_store(normalized_endpoint).save(key)
                except (OSError, ValueError):
                    self._model_feedback = "保存密钥失败，请检查 Windows 凭据管理器。"
                    self._sync_model_controls()
                    return False

            new_settings = {
                "settings_version": 1,
                "provider": MODEL_PROVIDER_CUSTOM,
                "custom_endpoint": profile["raw_endpoint"],
                "custom_model": profile["model_name"],
                "planning_timeout_seconds": self._get_planning_timeout_seconds(),
                "connection_test_timeout_seconds": self._get_connection_test_timeout_seconds(),
            }
            try:
                self._persisted_settings = self._settings_store.save(new_settings)
            except (OSError, BoardGuardError):
                self._model_feedback = "保存本地模型设置失败，请检查服务地址或用户目录写入权限。"
                self._sync_model_controls()
                return False

            if key:
                self._saved_api_key = key
                self._saved_custom_endpoint = normalized_endpoint
                self._clear_input_key()
                self._model_feedback = "已保存自定义设置与密钥，下次打开自动使用。"
            else:
                self._refresh_active_saved_key()
                self._model_feedback = "已保存自定义设置，下次打开自动使用。"
            self._sync_model_controls()
            return True

        # 默认 DeepSeek 配置：只写入已校验的自定义地址（无效旧地址不写回磁盘）。
        profile = self._resolve_model_profile_for_action(require_key=False, require_model=False)
        key = profile["input_key"]
        settings_dirty = self._current_model_settings_snapshot() != self._persisted_settings
        if not key and not settings_dirty:
            return False

        if key:
            try:
                self._deepseek_credential_store.save(key)
            except (OSError, ValueError):
                self._model_feedback = "保存失败，请检查 Windows 凭据管理器。"
                self._sync_model_controls()
                return False

        preserved_custom_endpoint = self._persisted_settings.get("custom_endpoint", "")
        if preserved_custom_endpoint:
            try:
                normalize_openai_endpoint(preserved_custom_endpoint)
            except BoardGuardError:
                preserved_custom_endpoint = ""

        new_settings = {
            "settings_version": 1,
            "provider": MODEL_PROVIDER_DEEPSEEK,
            "custom_endpoint": preserved_custom_endpoint,
            "custom_model": self._persisted_settings.get("custom_model", ""),
            "planning_timeout_seconds": self._get_planning_timeout_seconds(),
            "connection_test_timeout_seconds": self._get_connection_test_timeout_seconds(),
        }
        try:
            self._persisted_settings = self._settings_store.save(new_settings)
        except (OSError, BoardGuardError):
            self._model_feedback = "保存本地模型设置失败，请检查用户目录写入权限。"
            self._sync_model_controls()
            return False

        if key:
            self._saved_api_key = key
            self._clear_input_key()
            self._model_feedback = "下次打开自动使用。"
        else:
            self._refresh_active_saved_key()
            self._model_feedback = "已切换并保存默认 DeepSeek 配置。"
        self._sync_model_controls()
        return True

    def clear_saved_model_key(self):
        if not self._saved_api_key or self._running or self._connection_testing or self._fetching_models:
            return False
        provider = self.model_provider_var.get().strip() or MODEL_PROVIDER_DEEPSEEK
        try:
            if provider == MODEL_PROVIDER_CUSTOM:
                normalized = self._try_normalize_custom_endpoint()
                if not normalized:
                    return False
                self._get_custom_credential_store(normalized).clear()
                self._clear_model_choices()
            else:
                self._deepseek_credential_store.clear()
        except OSError:
            self._model_feedback = "移除失败，请检查 Windows 凭据管理器。"
            self._sync_model_controls()
            return False
        self._saved_api_key = None
        self._saved_custom_endpoint = None
        self._model_feedback = "已移除当前配置在本机保存的密钥。"
        self.overview.model_changed()
        self._sync_model_controls()
        return True

    def start_model_discovery(self):
        if self._running or self._connection_testing or self._fetching_models:
            return False
        if self.model_provider_var.get() != MODEL_PROVIDER_CUSTOM:
            return False
        try:
            profile = self._resolve_model_profile_for_action(require_key=True, require_model=False)
        except BoardGuardError as exc:
            self._model_feedback = exc.message
            self._sync_model_controls()
            return False

        self._model_fetch_seq += 1
        fetch_seq = self._model_fetch_seq
        self._active_model_fetch_seq = fetch_seq
        connection_timeout = self._get_connection_test_timeout_seconds()
        self._fetching_models = True
        self._model_feedback = "正在获取模型…"
        self._sync_model_controls()
        threading.Thread(
            target=self._run_model_discovery,
            args=(profile["normalized_endpoint"], profile["resolved_key"], fetch_seq, connection_timeout),
            daemon=True,
        ).start()
        return True

    def _run_model_discovery(
        self,
        endpoint,
        key,
        request_seq=None,
        connection_timeout=DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS,
    ):
        models = []
        try:
            if connection_timeout != DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS:
                models = list_openai_models(endpoint, key, timeout=connection_timeout)
            else:
                models = list_openai_models(endpoint, key)
        except BoardGuardError as exc:
            if exc.details.get("http_status") in (404, 405, 501):
                message = "当前服务未提供模型列表，请手动输入模型名称。"
            elif exc.code == "MODEL_AUTH_FAILED":
                message = "无法获取模型列表，请检查密钥和列表接口权限，也可以手动输入模型名称。"
            else:
                message = f"{exc.message}。可手动输入模型名称。"
        except Exception:
            message = "获取模型未完成，请重试或手动输入模型名称。"
        else:
            message = f"已获取 {len(models)} 个模型，请从下拉列表选择。" if models else "服务返回空模型列表，可手动输入。"
        if request_seq is None:
            self._events.put(("model_discovery_done", endpoint, models, message))
        else:
            self._events.put(("model_discovery_done", endpoint, models, message, request_seq))

    def start_connection_test(self):
        if self._running or self._connection_testing or self._fetching_models:
            return False

        try:
            profile = self._resolve_model_profile_for_action(require_key=True, require_model=True)
        except BoardGuardError as exc:
            if exc.code == "MISSING_API_KEY":
                self._model_feedback = "填入密钥后即可测试。"
            elif exc.code == "INVALID_MODEL_NAME":
                self._model_feedback = "填入模型名称后即可测试。"
            else:
                self._model_feedback = exc.message
            self._sync_model_controls()
            return False

        self._conn_test_seq += 1
        conn_seq = self._conn_test_seq
        self._active_conn_test_seq = conn_seq
        connection_timeout = self._get_connection_test_timeout_seconds()
        self._connection_testing = True
        self._model_feedback = "正在测试连接…"
        self._sync_model_controls()
        threading.Thread(
            target=self._run_connection_test,
            args=(
                profile["provider"],
                profile["resolved_key"],
                profile["normalized_endpoint"] if profile["provider"] == MODEL_PROVIDER_CUSTOM else None,
                profile["model_name"],
                conn_seq,
                connection_timeout,
            ),
            daemon=True,
        ).start()
        return True

    def _run_connection_test(
        self,
        provider,
        key,
        endpoint,
        model_name,
        request_seq=None,
        connection_timeout=DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS,
    ):
        try:
            if provider == MODEL_PROVIDER_CUSTOM:
                if connection_timeout != DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS:
                    OpenAICompatibleClient(
                        key,
                        model=model_name,
                        endpoint=endpoint,
                        connection_timeout=connection_timeout,
                    ).test_connection()
                else:
                    OpenAICompatibleClient(key, model=model_name, endpoint=endpoint).test_connection()
            else:
                if connection_timeout != DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS:
                    DeepSeekClient(key, connection_timeout=connection_timeout).test_connection()
                else:
                    DeepSeekClient(key).test_connection()
        except BoardGuardError as exc:
            if exc.code == "MODEL_TIMEOUT":
                raw_timeout = exc.details.get("timeout_seconds", connection_timeout)
                timeout_val = connection_timeout
                if isinstance(raw_timeout, (int, float)) and not isinstance(raw_timeout, bool):
                    try:
                        parsed_timeout = float(raw_timeout)
                    except OverflowError:
                        parsed_timeout = None
                    if parsed_timeout is not None and math.isfinite(parsed_timeout) and parsed_timeout > 0:
                        timeout_val = parsed_timeout
                message = f"连接超时（超过 {_format_timeout_seconds(timeout_val)} 秒），请检查网络或服务地址后重试。"
            else:
                message = {
                    "MODEL_AUTH_FAILED": "密钥验证失败，请重新输入或更换密钥。",
                    "MODEL_REDIRECT_BLOCKED": "服务返回了重定向，已停止请求，请核对服务地址是否正确。",
                    "MODEL_RESPONSE_CONTAINS_CREDENTIAL": "检测到服务响应回显了当前密钥，出于安全保护已拦截，请核对服务地址与服务行为。",
                    "MODEL_RATE_LIMITED": "请求太频繁，请稍后重试。",
                    "MODEL_PROBE_TRUNCATED": exc.message,
                    "MODEL_NETWORK_ERROR": "无法连接，请检查网络或服务地址后重试。",
                    "MODEL_SERVICE_ERROR": "模型服务暂不可用，请稍后重试。",
                    "MODEL_RESPONSE_INVALID": "模型返回格式异常，请核对接口是否兼容 OpenAI Chat Completions。",
                    "MODEL_HTTP_ERROR": "接口返回错误，请核对服务地址、模型名称或服务状态。",
                }.get(exc.code, "测试未通过，请检查模型服务配置或稍后重试。")
        except Exception:
            message = "测试未完成，请重试。"
        else:
            if provider == MODEL_PROVIDER_CUSTOM:
                message = f"连接成功，{model_name} 已返回测试消息。"
            else:
                message = "连接成功，DeepSeek 已返回测试消息。"
        if request_seq is None:
            self._events.put(("connection_test_done", message))
        else:
            self._events.put(("connection_test_done", message, request_seq))

    def _set_controls_busy(self, busy):
        self._running = busy
        state = tk.DISABLED if busy else tk.NORMAL
        self.browse_btn.configure(state=state)
        self.project_entry.configure(state=state)
        self.task_text.configure(state=state)
        self.append_mode_radio.configure(state=state)
        self.replace_mode_radio.configure(state=state)
        if busy:
            self.progress_bar.start(12)
        else:
            self.progress_bar.stop()
            try:
                self.task_text.edit_modified(False)
            except tk.TclError:
                pass
        self._sync_action_buttons()
        self._sync_model_controls()

    def start_planning(self):
        """启动后台规划任务；同一时间只允许运行一个任务，开始时清空旧计划。"""
        if self._eda_busy() or self._connection_testing or self._fetching_models:
            return False

        project_input = self.project_var.get().strip()
        user_task = self.task_text.get("1.0", tk.END).strip()
        edit_mode = normalize_edit_mode(self.edit_mode_var.get().strip() or EDIT_MODE_APPEND)
        provider = self.model_provider_var.get().strip() or MODEL_PROVIDER_DEEPSEEK
        ui_api_key = self.api_key_var.get()

        # 新任务开始时立刻清空上一份计划与交付状态，避免误操作旧结果。
        self._clear_plan_view(status_text="正在生成...")

        if not project_input:
            self._set_stage("failed", "错误 [PROJECT_NOT_SELECTED]：请先选择一个本地 .eprj3 工程文件。")
            self._clear_plan_view(status_text="未生成计划")
            return False
        if not user_task:
            self._set_stage("failed", "错误 [INVALID_USER_TASK]：请输入中文改版要求。")
            self._clear_plan_view(status_text="未生成计划")
            return False

        planning_timeout = self._get_planning_timeout_seconds()
        if provider == MODEL_PROVIDER_CUSTOM:
            try:
                profile = self._resolve_model_profile_for_action(require_key=True, require_model=True)
            except BoardGuardError as exc:
                self._model_feedback = exc.message
                self._set_stage("failed", f"错误 [{exc.code}]：{exc.message}")
                self._clear_plan_view(status_text="未生成计划")
                self._sync_model_controls()
                return False
            ui_api_key = profile["input_key"]
            saved_key_for_run = profile["saved_key"]
            model_config = {
                "provider": MODEL_PROVIDER_CUSTOM,
                "endpoint": profile["normalized_endpoint"],
                "model": profile["model_name"],
                "planning_timeout_seconds": planning_timeout,
            }
        else:
            profile = self._resolve_model_profile_for_action(require_key=False, require_model=False)
            ui_api_key = profile["input_key"]
            saved_key_for_run = profile["saved_key"]
            model_config = {
                "provider": MODEL_PROVIDER_DEEPSEEK,
                "planning_timeout_seconds": planning_timeout,
            }

        self._plan_request_seq += 1
        plan_seq = self._plan_request_seq
        self._active_plan_seq = plan_seq
        self._active_request_signature = (project_input, user_task, edit_mode)
        self._set_controls_busy(True)
        self._set_stage("initializing", "正在初始化任务并核对工程...")

        worker = threading.Thread(
            target=self._run_planning_worker,
            args=(project_input, user_task, edit_mode, model_config, ui_api_key, saved_key_for_run, plan_seq),
            daemon=True,
        )
        worker.start()
        return True

    def _run_planning_worker(
        self,
        project_input,
        user_task,
        edit_mode,
        model_config,
        ui_api_key,
        saved_api_key,
        request_seq=None,
    ):
        def _on_progress(stage, text):
            if request_seq is None:
                self._events.put(("progress", stage, text))
            else:
                self._events.put(("progress", stage, text, request_seq))

        try:
            planner_kwargs = {
                "project_input": project_input,
                "user_task": user_task,
                "api_key": ui_api_key,
                "env": self.env,
                "cli": self.cli,
                "on_progress": _on_progress,
            }
            if _accepts_kwarg(self.planner_fn, "edit_mode"):
                planner_kwargs["edit_mode"] = edit_mode
            if _accepts_kwarg(self.planner_fn, "model_config"):
                planner_kwargs["model_config"] = model_config
            if saved_api_key and _accepts_kwarg(self.planner_fn, "saved_api_key"):
                planner_kwargs["saved_api_key"] = saved_api_key
            summary = self.planner_fn(**planner_kwargs)
            if request_seq is None:
                self._events.put(("plan_done", summary))
            else:
                self._events.put(("plan_done", summary, request_seq))
        except BoardGuardError as exc:
            task_dir = exc.details.get("task_dir", "")
            if request_seq is None:
                self._events.put(("plan_error", exc.code, exc.message, task_dir))
            else:
                self._events.put(("plan_error", exc.code, exc.message, task_dir, request_seq))
        except Exception as exc:
            if request_seq is None:
                self._events.put(("plan_error", "UNEXPECTED_ERROR", f"发生未预期错误：{exc}", ""))
            else:
                self._events.put(("plan_error", "UNEXPECTED_ERROR", f"发生未预期错误：{exc}", "", request_seq))

    def confirm_and_execute(self):
        """批准当前屏幕上待确认的计划，并在后台执行冻结、副本修改与独立重开验收（不再调用模型）。"""
        if self._eda_busy() or self._pending_plan is None:
            return False

        if self._plan_input_signature is not None and self._current_input_signature() != self._plan_input_signature:
            self._invalidate_pending_plan()
            return False

        # 原子锁定并消费当前待确认计划，确保连点只触发一次确认与一次写入。
        locked = self._pending_plan
        self._pending_plan = None
        self._plan_input_signature = None
        self._last_audit_summary = None
        self._current_report_path = ""
        self._delivery_blocked = False

        self.plan_status_var.set("执行中")
        self.plan_status_badge.configure(fg="#FFFFFF", bg="#1D4ED8")
        self._set_text(
            self.result_text,
            "已锁定当前计划指纹，正在后台核对原件与契约、调用嘉立创EDA修改独立副本并重开验收...",
        )
        self._set_controls_busy(True)
        self._set_stage("confirming", "正在冻结用户确认并准备执行...")

        worker = threading.Thread(
            target=self._run_confirm_execute_worker,
            args=(locked["task_dir"], locked["plan_sha256"]),
            daemon=True,
        )
        worker.start()
        return True

    def _run_confirm_execute_worker(self, task_dir, plan_sha256):
        def _on_progress(stage, text):
            self._events.put(("progress", stage, text))

        try:
            result = self.confirm_execute_fn(
                task_dir=task_dir,
                expected_plan_sha256=plan_sha256,
                cli=self.cli,
                confirmed_by="desktop_user",
                note="通过 BoardGuard 桌面窗口点击「确认执行」按钮批准当前计划",
                on_progress=_on_progress,
            )
            self._events.put(("exec_done", result))
        except BoardGuardError as exc:
            self._events.put(("exec_error", exc.code, exc.message, exc.details))
        except Exception as exc:
            self._events.put(
                (
                    "exec_error",
                    "UNEXPECTED_ERROR",
                    f"执行阶段发生未预期错误：{exc}",
                    {"task_dir": task_dir, "failed_stage": "execute_and_verify"},
                )
            )

    def open_candidate_project(self):
        """交付前再次核对候选目录全部文件指纹，与独立验收报告一致后调用嘉立创打开。"""
        if self._eda_busy() or self._delivery_blocked or not is_candidate_delivery_eligible(self._last_audit_summary):
            self._sync_action_buttons()
            return False

        audit_snapshot = self._last_audit_summary
        self._set_controls_busy(True)
        self._set_stage("opening_candidate", "正在交付前复核候选目录全部文件指纹并调用嘉立创EDA打开...")

        worker = threading.Thread(
            target=self._run_open_candidate_worker,
            args=(audit_snapshot,),
            daemon=True,
        )
        worker.start()
        return True

    def _run_open_candidate_worker(self, audit_snapshot):
        try:
            result = verify_and_open_candidate(
                audit_snapshot,
                cli=self.cli,
                open_fn=self.open_candidate_fn,
            )
            self._events.put(("open_done", result))
        except BoardGuardError as exc:
            self._events.put(("open_error", exc.code, exc.message, exc.details))
        except Exception as exc:
            self._events.put(("open_error", "EDA_OPEN_FAILED", f"打开候选工程失败：{exc}", {}))

    def _on_root_destroy(self, event):
        if event.widget is self.root and self._poll_job is not None:
            try:
                self.root.after_cancel(self._poll_job)
            except tk.TclError:
                pass
            self._poll_job = None

    def _poll_events(self):
        self._poll_job = None
        self.overview.poll()
        try:
            while True:
                event = self._events.get_nowait()
                self._handle_event(event)
        except queue.Empty:
            pass
        try:
            if self.root.winfo_exists():
                self._poll_job = self.root.after(80, self._poll_events)
        except tk.TclError:
            pass

    def _handle_event(self, event):
        kind = event[0]
        if kind == "connection_test_done":
            message = event[1]
            seq = event[2] if len(event) >= 3 else None
            if seq is not None and (seq != self._active_conn_test_seq or seq in self._completed_conn_test_seqs):
                self._ignored_stale_events += 1
                return
            if seq is not None:
                self._completed_conn_test_seqs.add(seq)
            self._connection_testing = False
            self._model_feedback = message
            self._sync_model_controls()
            return
        if kind == "model_discovery_done":
            endpoint = event[1]
            models = event[2]
            message = event[3]
            seq = event[4] if len(event) >= 5 else None
            if seq is not None and (seq != self._active_model_fetch_seq or seq in self._completed_model_fetch_seqs):
                self._ignored_stale_events += 1
                return
            if seq is not None:
                self._completed_model_fetch_seqs.add(seq)
            self._fetching_models = False
            if self._active_key_binding_scope() == (MODEL_PROVIDER_CUSTOM, endpoint):
                self.custom_model_entry.configure(values=models)
                self._model_list_endpoint = endpoint if models else None
                self._model_feedback = message
            self._sync_model_controls()
            return

        if kind == "progress":
            stage = event[1]
            text = event[2]
            seq = event[3] if len(event) >= 4 else None
            if seq is not None and (seq != self._active_plan_seq or seq in self._completed_plan_seqs):
                self._ignored_stale_events += 1
                return
            self._set_stage(stage, text)
            return

        if kind == "plan_done":
            summary = event[1]
            seq = event[2] if len(event) >= 3 else None
            if seq is not None and (seq != self._active_plan_seq or seq in self._completed_plan_seqs):
                self._ignored_stale_events += 1
                return
            if seq is not None:
                self._completed_plan_seqs.add(seq)
            self._render_plan_summary(summary)
            self._active_request_signature = None
            self._set_controls_busy(False)
            return

        if kind == "plan_error":
            code = event[1]
            message = event[2]
            task_dir = event[3]
            seq = event[4] if len(event) >= 5 else None
            if seq is not None and (seq != self._active_plan_seq or seq in self._completed_plan_seqs):
                self._ignored_stale_events += 1
                return
            if seq is not None:
                self._completed_plan_seqs.add(seq)
            self._active_request_signature = None
            self._set_stage("failed", f"错误 [{code}]：{message}")
            self._clear_plan_view(status_text="未生成计划（任务失败）")
            if task_dir:
                self._current_task_dir = task_dir
                self.evidence_dir_var.set(task_dir)
            self._set_controls_busy(False)
            return

        if kind == "exec_done":
            result = event[1]
            self._render_execution_result(result)
            self._set_controls_busy(False)
            return

        if kind == "exec_error":
            _, code, message, details = event
            self._render_execution_error(code, message, details or {})
            self._set_controls_busy(False)
            return

        if kind == "open_done":
            result = event[1]
            open_res = result.get("open_result") or {}
            eprj = open_res.get("opened_path") or open_res.get("eprj_path") or result.get("candidate_path", "")
            session_id = open_res.get("session_id") or ""
            session_suffix = f"（会话：{session_id}）" if session_id else ""
            self._set_stage(
                "verified_pass",
                f"三方指纹核验一致，已在嘉立创EDA可视窗口打开候选工程：{Path(eprj).name}{session_suffix}",
            )
            self._set_controls_busy(False)
            return

        if kind == "open_error":
            _, code, message, details = event
            self._render_open_error(code, message, details or {})
            self._set_controls_busy(False)

    def _render_plan_summary(self, summary):
        status = summary.get("status")
        task_dir = summary.get("task_dir", "")
        self._current_task_dir = task_dir
        self._pending_plan = None
        self._plan_input_signature = None
        self._last_audit_summary = None
        self._current_report_path = ""
        self._delivery_blocked = False

        if status == "AWAITING_CONFIRMATION" and summary.get("plan"):
            plan = summary["plan"]
            target = plan["target"]
            scope = plan["allowed_scope"]
            response_models = ", ".join(summary.get("response_models") or [summary.get("request_model", DEEPSEEK_MODEL)])

            baseline_live_ok = False
            try:
                project_path = plan.get("project_path")
                baseline_live_ok = bool(
                    summary.get("original_preserved") is True
                    and project_path
                    and Path(project_path).is_dir()
                    and compute_manifest(project_path) == plan.get("baseline_files")
                )
            except Exception:
                baseline_live_ok = False

            edit_mode = target.get("edit_mode") or summary.get("edit_mode") or EDIT_MODE_REPLACE
            mode_label = EDIT_MODE_LABELS.get(edit_mode, str(edit_mode))
            is_initial_fill = target["current_value"] == ""
            append_text = target.get("append_text")
            highlight_prefix_len = None
            if (
                edit_mode == EDIT_MODE_APPEND
                and isinstance(append_text, str)
                and append_text
                and target["new_value"] == target["current_value"] + append_text
            ):
                highlight_prefix_len = len(target["current_value"])

            self.plan_ref_var.set(target["designator"])
            self.plan_field_var.set(target["field"])
            self.plan_mode_var.set(f"{mode_label}（首次填写）" if is_initial_fill else mode_label)
            self.plan_meta_var.set(
                f"器件 ID：{target['component_id']} | 属性 ID：{target['attribute_id']} | 计划指纹：{plan['plan_sha256'][:16]}..."
            )
            # 仅用于界面提示，真实计划与契约中的 current_value 始终严格保存为 ""。
            old_display = "原说明为空（已有空白 Description 字段，本次将首次填写）" if is_initial_fill else target["current_value"]
            self._set_text(self.old_value_text, old_display)
            self._set_new_value_text(target["new_value"], append_prefix_len=highlight_prefix_len)
            scope_lines = [
                f"允许修改：{scope['allowed_change']}",
                f"允许变更文件：{', '.join(scope['allowed_files'])}",
                f"受保护范围：{scope['protected_scope']}",
            ]
            self._set_text(self.scope_text, "\n".join(scope_lines))
            self.evidence_dir_var.set(task_dir)

            if baseline_live_ok and plan.get("status") == "PENDING_CONFIRMATION":
                self._pending_plan = {
                    "task_dir": task_dir,
                    "plan_sha256": plan["plan_sha256"],
                    "project_path": plan["project_path"],
                }
                self._plan_input_signature = self._active_request_signature or self._current_input_signature()
                stage_mode_desc = f"首次填写已有说明 · {mode_label}" if is_initial_fill else mode_label
                correction_info = summary.get("planning_correction") or {}
                correction_note = "，经 1 次只读规划提醒后生成" if correction_info.get("triggered") else ""
                self._set_stage(
                    "awaiting_confirmation",
                    f"计划已生成，等待确认（{stage_mode_desc}，模型：{response_models}{correction_note}，原件校验一致）。核对无误后请点击「确认执行」。",
                )
                self.plan_status_var.set("等待确认")
                self.plan_status_badge.configure(fg="#FFFFFF", bg="#047857")
                if is_initial_fill and highlight_prefix_len is not None:
                    awaiting_msg = (
                        "尚未执行写入；当前器件已有空白说明字段，本次将首次填写，拟改值中绿色高亮为本次全部新增内容。"
                        "点击「确认执行」后将冻结契约，由嘉立创EDA修改独立副本并重开验收。"
                    )
                elif is_initial_fill:
                    awaiting_msg = (
                        "尚未执行写入；当前器件已有空白说明字段，本次将首次填写已有说明。"
                        "点击「确认执行」后将冻结契约，由嘉立创EDA修改独立副本并重开验收。"
                    )
                elif highlight_prefix_len is not None:
                    awaiting_msg = (
                        "尚未执行写入；追加模式已由本地保留原文，拟改值中绿色高亮为本次新增内容。"
                        "点击「确认执行」后将冻结契约，由嘉立创EDA修改独立副本并重开验收。"
                    )
                else:
                    awaiting_msg = (
                        "尚未执行写入；当前为替换整条说明模式。"
                        "点击「确认执行」后将冻结契约，由嘉立创EDA修改独立副本并重开验收。"
                    )
                self._set_text(self.result_text, awaiting_msg)
            else:
                self._set_stage(
                    "failed",
                    "原件文件指纹在计划生成后已变化，无法确认执行；请检查原工程后重新生成计划。",
                )
                self.plan_status_var.set("原件已变化")
                self.plan_status_badge.configure(fg="#FFFFFF", bg="#B91C1C")
                self._set_text(
                    self.result_text,
                    "原件文件指纹与基线不一致，已禁用「确认执行」；请确认工程状态后重新点击「生成计划」。",
                )

            self.root.update_idletasks()
            self.scroll_plan_to_top()
            return

        stop_reason = summary.get("stop_reason") or ""
        stop_summary = summary.get("stop_summary") or ""
        clarification = summary.get("clarification") or stop_summary or "模型需要进一步澄清改版目标。"

        if status == "READONLY_QUERY_COMPLETED":
            detail = stop_summary or "本次任务为只读信息查询，未生成修改计划，也未修改工程。"
            self._set_stage("readonly_query_completed", f"只读查询完成：{detail}")
            self._clear_plan_view(status_text="只读查询完成（未生成计划）")
            self._set_text(
                self.result_text,
                f"{detail}\n"
                "说明：未修改工程，也未进入待确认改版流程。\n"
                f"模型回复：{clarification}",
            )
            if task_dir:
                self._current_task_dir = task_dir
                self.evidence_dir_var.set(task_dir)
            return

        if status == "PLANNING_PAUSED":
            detail = stop_summary or "已按你的要求暂停或取消规划，未生成修改计划，也未修改工程。"
            self._set_stage("planning_paused", f"已暂停规划：{detail}")
            self._clear_plan_view(status_text="已暂停规划（未生成计划）")
            self._set_text(
                self.result_text,
                f"{detail}\n"
                "说明：未修改工程，确认执行保持禁用；补充完整要求后可重新发起规划。\n"
                f"模型回复：{clarification}",
            )
            if task_dir:
                self._current_task_dir = task_dir
                self.evidence_dir_var.set(task_dir)
            return

        if status == "CONDITION_NOT_MET":
            detail = stop_summary or "工程当前实际状态不满足前提条件，已安全停止，未生成修改计划，也未修改工程。"
            self._set_stage("condition_not_met", f"条件未满足：{detail}")
            self._clear_plan_view(status_text="条件未满足（未生成计划）")
            cond_lines = [detail]
            cond_check = summary.get("condition_check")
            if isinstance(cond_check, dict):
                exp_val = cond_check.get("expected_value")
                act_val = cond_check.get("actual_value")
                exp_disp = '""（空字符串）' if exp_val == "" else str(exp_val)
                act_disp = '""（空字符串）' if act_val == "" else str(act_val)
                cond_lines.append(f"停止原因：{stop_reason or 'USER_CONDITION_NOT_MET'}")
                if exp_val is not None:
                    cond_lines.append(f"期望现有说明：{exp_disp}")
                if act_val is not None:
                    cond_lines.append(f"实际读回说明：{act_disp}")
            cond_lines.append("说明：原工程内容保持不变，确认执行保持禁用。")
            if clarification and clarification != detail:
                cond_lines.append(f"模型回复：{clarification}")
            self._set_text(self.result_text, "\n".join(cond_lines))
            if task_dir:
                self._current_task_dir = task_dir
                self.evidence_dir_var.set(task_dir)
            return

        if status == "PLAN_NOT_GENERATED":
            if stop_reason == "TARGET_TEXT_MISMATCH":
                detail = (
                    stop_summary
                    or "模型提交的文字与用户明确指定的目标内容不一致，已拒绝该提议；本次尚未修改工程。"
                )
                self._set_stage("plan_not_generated", f"提议文字不一致：{detail}")
                self._clear_plan_view(status_text="文字不一致（未生成计划）")
                self._set_text(
                    self.result_text,
                    f"{detail}\n"
                    "处理说明：未生成可确认计划，未修改工程，也未悄悄改写模型结果；请重新点击「生成计划」重试。",
                )
            elif stop_reason == "TARGET_DESIGNATOR_MISMATCH":
                detail = (
                    stop_summary
                    or "模型选择的器件与用户指定的修改目标不一致或命中受保护器件，已拒绝该提议；本次尚未修改工程。"
                )
                self._set_stage("plan_not_generated", f"目标器件不符或受保护：{detail}")
                self._clear_plan_view(status_text="目标器件拦截（未生成计划）")
                self._set_text(
                    self.result_text,
                    f"{detail}\n"
                    "处理说明：未生成可确认计划，未修改工程，确认执行保持禁用；请重新点击「生成计划」重试。",
                )
            else:
                detail = (
                    stop_summary
                    or "模型已完成工程查询，但经 1 次只读规划提醒后仍未提交正式计划工具，尚未生成可执行修改计划；当前未修改工程。"
                )
                self._set_stage("plan_not_generated", f"未生成可执行计划：{detail}")
                self._clear_plan_view(status_text="未生成可执行计划")
                self._set_text(
                    self.result_text,
                    f"{detail}\n"
                    "处理说明：当前未修改工程，未创建可交付候选；可重新点击「生成计划」重试或更换支持工具调用的模型。\n"
                    f"模型回复：{clarification}",
                )
            if task_dir:
                self._current_task_dir = task_dir
                self.evidence_dir_var.set(task_dir)
            return

        if status == "OUT_OF_SCOPE":
            detail = (
                stop_summary
                or "当前任务超出 BoardGuard 现阶段支持范围（目前仅支持单板单页原理图单个器件的 Description 说明字段），未降级为仅改说明，也未修改工程。"
            )
            self._set_stage("out_of_scope", f"超出当前支持范围：{detail}")
            self._clear_plan_view(status_text="超出支持范围（未生成计划）")
            self._set_text(
                self.result_text,
                f"{detail}\n"
                "说明：未修改工程，确认执行保持禁用。\n"
                f"模型回复：{clarification}",
            )
            if task_dir:
                self._current_task_dir = task_dir
                self.evidence_dir_var.set(task_dir)
            return

        if status == "NEEDS_CLARIFICATION":
            self._set_stage("needs_clarification", f"需要澄清：{clarification}")
            self._clear_plan_view(status_text="需要澄清（未生成计划）")
            if stop_reason == "CHAT_APPROVAL_NOT_EXECUTABLE":
                lead_lines = [
                    stop_summary
                    or "普通文本中的确认/批准不构成工程写入授权；请在生成正式计划后通过桌面「确认执行」按钮审批。",
                    "当前未修改工程，也未执行写入。",
                ]
            elif stop_reason == "CONTRADICTORY_CONSTRAINTS":
                lead_lines = [
                    stop_summary or "任务要求中存在互相矛盾的约束，已安全停止，未生成可确认计划，也未修改工程。",
                ]
            elif stop_reason == "MODE_CONFLICT":
                lead_lines = [
                    stop_summary or "当前编辑模式与任务要求存在冲突，未生成可确认计划，也未修改工程。",
                ]
            elif stop_reason in ("MISSING_TARGET_TEXT", "AMBIGUOUS_USER_CHOICE", "AMBIGUOUS_TARGET_TEXT", "UNVERIFIABLE_CONDITION"):
                lead_lines = [
                    stop_summary or "当前缺少唯一、明确可核验的目标说明文字或前提条件，未生成可确认计划，也未修改工程。",
                ]
            elif int(summary.get("round_count") or 0) <= 1 and stop_reason in ("", "MODEL_NO_TOOL_CALL", "CLARIFICATION_REQUIRED"):
                lead_lines = [
                    "模型仅返回文字回复，未发起器件查询工具调用，未生成可确认计划（当前未修改工程）。",
                    "若改版要求已明确，请核对当前模型或服务是否支持 OpenAI 工具调用协议。",
                ]
            else:
                lead_lines = [
                    stop_summary or "当前缺少明确可核验的信息或需要进一步澄清，未生成可确认计划，也未修改工程。",
                ]
            if clarification and clarification != stop_summary:
                lead_lines.append(f"模型回复：{clarification}")
            self._set_text(self.result_text, "\n".join(lead_lines))
            if task_dir:
                self._current_task_dir = task_dir
                self.evidence_dir_var.set(task_dir)
            return

        err = summary.get("error") or {}
        self._set_stage("failed", f"错误 [{err.get('error_code', 'FAILED')}]：{err.get('error', '规划未完成')}")
        self._clear_plan_view(status_text="未生成计划")
        if task_dir:
            self._current_task_dir = task_dir
            self.evidence_dir_var.set(task_dir)

    def _render_execution_result(self, result):
        audit_summary = result.get("audit_summary") or {}
        task_dir = result.get("task_dir") or audit_summary.get("task_dir") or self._current_task_dir
        report_path = result.get("verification_report") or (audit_summary.get("verification") or {}).get("report_path", "")
        delivery_eligible = is_candidate_delivery_eligible(audit_summary)
        overall = audit_summary.get("overall_status", result.get("overall_status", "UNKNOWN"))

        self._current_task_dir = task_dir
        self._last_audit_summary = copy.deepcopy(audit_summary)
        self._current_report_path = report_path
        self._delivery_blocked = False
        if task_dir:
            self.evidence_dir_var.set(task_dir)

        self._set_text(self.result_text, format_verification_result_text(audit_summary))

        if delivery_eligible:
            self._set_stage("verified_pass", "独立验收通过，原件未受修改；可打开候选工程或查看验收报告。")
            self.plan_status_var.set("验收通过")
            self.plan_status_badge.configure(fg="#FFFFFF", bg="#047857")
        elif overall == "FAIL":
            self._set_stage("verified_fail", "独立验收拒绝，已禁止交付候选工程；请查看拒绝原因或验收报告。")
            self.plan_status_var.set("验收拒绝")
            self.plan_status_badge.configure(fg="#FFFFFF", bg="#B91C1C")
        else:
            self._set_stage("verified_unknown", "证据不足或验收未完成，已禁止交付候选工程；请查看报告或证据目录。")
            self.plan_status_var.set("证据不足")
            self.plan_status_badge.configure(fg="#FFFFFF", bg="#B45309")

        self.scroll_to_verification_result()

    def _render_execution_error(self, code, message, details):
        task_dir = details.get("task_dir") or self._current_task_dir
        failed_stage = details.get("failed_stage", "")
        stage_name = FAILED_STAGE_LABELS.get(failed_stage, "确认与执行阶段")

        self._pending_plan = None
        self._plan_input_signature = None
        self._last_audit_summary = None
        self._delivery_blocked = False
        self._current_report_path = ""
        if task_dir:
            self._current_task_dir = task_dir
            self.evidence_dir_var.set(task_dir)
            candidate_report = Path(task_dir) / "06_verification" / "验收报告.json"
            if candidate_report.is_file():
                self._current_report_path = str(candidate_report)

        self._set_stage("failed", f"{stage_name}失败 [{code}]：{message}")
        self.plan_status_var.set("执行失败")
        self.plan_status_badge.configure(fg="#FFFFFF", bg="#B91C1C")
        self._set_text(
            self.result_text,
            "\n".join(
                [
                    f"停止阶段：{stage_name}",
                    f"错误代码：{code}",
                    f"错误原因：{message}",
                    "处理说明：候选交付保持禁用，已有诊断记录已保留在证据目录；核对原工程后可重新点击「生成计划」。",
                ]
            ),
        )
        self.scroll_to_verification_result()

    def _render_open_error(self, code, message, details):
        if code == "CANDIDATE_TAMPERED":
            self._delivery_blocked = True
            changed = details.get("changed_files") or []
            interception = details.get("interception_record") or ""
            self._set_stage("delivery_blocked", f"候选已变化，需要重新验收（已阻止调用嘉立创打开）[{code}]")
            self.plan_status_var.set("候选已变化")
            self.plan_status_badge.configure(fg="#FFFFFF", bg="#B91C1C")
            lines = [
                "交付拦截：候选已变化，需要重新验收（已在调用嘉立创EDA打开前阻止）。",
                f"错误代码：{code}",
            ]
            if changed:
                lines.append(f"变化文件：{', '.join(changed)}")
            if interception:
                lines.append(f"拦截记录：{interception}")
            lines.append("原验收报告已保留，可继续点击「查看验收报告」或「打开证据目录」追溯。")
            self._set_text(self.result_text, "\n".join(lines))
        elif code == "DELIVERY_REPORT_MISMATCH":
            self._delivery_blocked = True
            changed = details.get("changed_files") or []
            live_diff = details.get("live_diff_files") or []
            interception = details.get("interception_record") or ""
            detail = details.get("detail") or message
            self._set_stage("delivery_blocked", f"验收报告与记录不符，需要重新验收（已阻止调用嘉立创打开）[{code}]")
            self.plan_status_var.set("报告不符")
            self.plan_status_badge.configure(fg="#FFFFFF", bg="#B91C1C")
            lines = [
                "交付拦截：验收报告无效或与本次验收记录不符，需要重新验收（已在调用嘉立创EDA打开前阻止）。",
                f"错误代码：{code}",
                f"核验说明：{detail}",
            ]
            if changed:
                lines.append(f"报告指纹差异文件：{', '.join(changed)}")
            if live_diff:
                lines.append(f"候选目录差异文件：{', '.join(live_diff)}")
            if interception:
                lines.append(f"拦截记录：{interception}")
            lines.append("磁盘报告保留原样，可继续点击「查看验收报告」或「打开证据目录」追溯。")
            self._set_text(self.result_text, "\n".join(lines))
        else:
            evidence_log = details.get("evidence_log") or ""
            self._set_stage("failed", f"打开候选工程失败 [{code}]：{message}")
            lines = [
                f"调用嘉立创EDA打开候选工程失败 [{code}]：{message}",
            ]
            if evidence_log:
                lines.append(f"原始输出日志：{evidence_log}")
            lines.append("可点击「打开证据目录」查看 open-candidate 日志。")
            self._set_text(self.result_text, "\n".join(lines))
        self.scroll_to_verification_result()


def _run_internal_verifier_cli(verifier_argv):
    """打包版 BoardGuard.exe 的内部验收分发入口：仅运行独立验收器并返回原退出码。"""
    configure_utf8_stdio()
    ensure_runtime_import_paths()
    from 独立验收 import main as verifier_main

    return verifier_main(verifier_argv)


def main(argv=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == INTERNAL_VERIFY_FLAG:
        return _run_internal_verifier_cli(raw_argv[1:])

    parser = argparse.ArgumentParser(description="启动 BoardGuard B 阶段桌面规划与验收窗口")
    parser.add_argument("--project", default="", help="可选：预填本地 .eprj3 工程路径")
    parser.add_argument("--task", default="", help="可选：预填中文改版需求")
    parser.add_argument("--cli", default=None, help="可选：嘉立创专业版 CLI 路径，默认从 PATH 查找")
    options = parser.parse_args(raw_argv)

    _enable_windows_dpi_awareness()
    root = tk.Tk()
    BoardGuardDesktopApp(
        root,
        initial_project=options.project,
        initial_task=options.task,
        cli=options.cli,
        defer_model_credentials=True,
    )
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
