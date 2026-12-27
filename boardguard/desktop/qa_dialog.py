"""一次只读问答。预览不访问凭据库，工作线程不访问 Tk，只有原窗口能领取结果。"""

import json
from pathlib import Path
import re
import threading
from time import monotonic
import tkinter as tk
from tkinter import ttk
from urllib.parse import unquote

from boardguard.adapters.deepseek import (
    DEEPSEEK_API_URL, DEEPSEEK_MODEL, DeepSeekClient, resolve_deepseek_api_key,
)
from boardguard.adapters.openai_compatible import (
    MODEL_PROVIDER_CUSTOM, MODEL_PROVIDER_DEEPSEEK, OpenAICompatibleClient, resolve_custom_api_key,
)
from boardguard.core.errors import BoardGuardError
from boardguard.desktop.overview_dialog import (
    _ACCENT, _BG, _FONT, _INK, _MUTED, _WARN, _render, _text_box,
)
from boardguard.workflow.readonly_qa import Selection, run_readonly_qa
from boardguard.workflow.readonly_qa._protocol import Stop, check_question, private


# 相对的归档引用也不能经提问、工具参数或工程标注带出本机。
_LOCAL = re.compile(
    r"(?:raw|source|snapshot|calls|before|after)\.json|\.(?:esch2|epcb2|ecfg|epan2)"
    r"|eprj3-intro\.md|(?:project|sch|pcb)/(?:sch|pcb|panel)/|(?:^|/)(?:sch|pcb)/[^ ]+#L\d+"
    r"|[\"'](?:pinInfoMap|libraryUuid|primitiveId|parentProjectUuid|docType|ticket)[\"']\s*:"
    r"|[}]\s*\|\|\s*[{]|[\"']format[\"']\s*:\s*[\"']folder[\"']",
    re.I,
)
_HELP = {
    "INVALID_QUESTION": "请输入 1 至 1024 个可显示的字符。",
    "PRIVATE_INPUT": "可能含路径、内部标识或敏感信息，请删去后再问。",
    "READ_ONLY": "这里只能查询已保存的工程，不能修改、审批或执行。",
    "MISSING_API_KEY": "请在主窗口填写该服务的密钥。也可回到概览，免费使用本地查询。",
    "MODEL_TIMEOUT": "模型响应超时。本次没有答案，请稍后重新提问。",
    "TIMEOUT": "问答超时。本次没有答案，请缩小问题范围后重试。",
    "MODEL_ERROR": "模型服务未能完成问答。请检查主窗口中的模型设置。",
    "TOOL_NOT_ALLOWED": "已拦截未授权的操作。只允许查询工程，未执行修改。",
}
_TITLES = {
    "COMPLETED": "已查到工程记录",
    "PARTIAL": "结果有截断，不能当作完整清单",
    "INSUFFICIENT_EVIDENCE": "证据不足，无法确认所问内容",
    "STOPPED": "问答已停止",
}
_TOOLS = dict(stats="工程统计", part="器件", pin="引脚", net="网络", connections="引脚连接",
              neighbors="相邻器件", unbound="未关联对象", reverse="PCB 反查")


def _target(app):
    """只从主窗口读取公开设置。完整地址与正式客户端使用同一套规范化规则。"""
    provider = app.model_provider_var.get()
    if provider == MODEL_PROVIDER_DEEPSEEK:
        return provider, DEEPSEEK_API_URL, DEEPSEEK_MODEL
    endpoint = app._try_normalize_custom_endpoint()
    model = app.custom_model_var.get().strip()
    if (provider == MODEL_PROVIDER_CUSTOM and endpoint and model and model.isprintable()
            and endpoint.isprintable() and not private(model) and not private(endpoint.split("://", 1)[1])
            and not _LOCAL.search(unquote(model + " " + endpoint))):
        return provider, endpoint, model
    return None


def _contains(text, key):
    return bool(key and (key in text or key in unquote(text)))


class _CheckedClient:
    """每轮发出前再查一次，避免本地证据名或当前认证信息经工程标注混入对话。"""

    def __init__(self, job, client, key):
        self.job = job
        self.client = client
        self.key = key

    def chat_completions(self, *, messages, tools, timeout):
        for message in messages:
            text = message.get("content") or json.dumps(message, ensure_ascii=False)
            if _contains(text, self.key) or _LOCAL.search(unquote(text)):
                self.job.error = "已阻止发送疑似敏感内容。"
                raise ValueError
        if not self.job.current():
            raise ValueError
        self.job.dispatched = True
        return self.client.chat_completions(messages=messages, tools=tools, timeout=timeout)


class _QuestionJob:
    """关闭、改配置和重读都会永久撤销本次 Selection，切回旧值也不能复活。"""

    def __init__(self, selection, question, target, input_key, store, env, factory, timeout):
        self.selection = selection
        self.deadline = monotonic() + timeout
        self.cancelled = threading.Event()
        self.result = None
        self.error = None
        self.dispatched = False
        self.worker = threading.Thread(
            target=self._run, args=(question, target, input_key, store, env, factory),
            name="BoardGuard-readonly-qa", daemon=True,
        )

    def current(self):
        return None if self.cancelled.is_set() else self.selection

    def _run(self, question, target, input_key, store, env, factory):
        provider, endpoint, model = target
        custom = provider == MODEL_PROVIDER_CUSTOM
        try:
            # 与主窗口复用分地址存储和凭据优先级。只在明确发送后，后台读取该地址的凭据。
            saved = None
            if not input_key:
                try:
                    saved = store.load()
                except (OSError, ValueError):
                    pass
            if custom:
                key, source = resolve_custom_api_key(input_key, saved_key=saved)
            else:
                key, source = resolve_deepseek_api_key(input_key, env, saved_key=saved)
            if any(_contains(s, key) for s in (question, endpoint, model)):
                self.error = "已阻止发送疑似敏感内容。"
                return
            if not self.current():
                return
            if factory is None:
                factory = OpenAICompatibleClient if custom else DeepSeekClient
            remaining = self.deadline - monotonic()
            if remaining < 0.05:
                self.error = _HELP["TIMEOUT"]
                return
            client = factory(key, endpoint=endpoint, model=model, timeout=remaining, credential_source=source)
            self.result = run_readonly_qa(question, current=self.current, model_client=_CheckedClient(self, client, key),
                                          timeout=remaining)
        except BoardGuardError as exc:
            self.error = _HELP.get(exc.code, _HELP["MODEL_ERROR"])
        except Exception:
            # 不向界面、日志或其他线程传递外部异常正文和凭据。
            self.result = None


def _answer_rows(result):
    if not result.cards:
        hint = ("请核对位号、脚号或网络名称，再重新提问。" if result.status == "INSUFFICIENT_EVIDENCE"
                else "本次未修改工程。")
        return [("body", _HELP.get(result.reason, result.text)), ("hint", hint)]
    facts, _, origin = result.text.rpartition("\n")
    if not result.notice.endswith(origin):
        facts = result.text
    rows = [("head", "工程事实  ·  来自本地快照"), ("body", facts)]
    if result.points:
        rows.append(("head", "模型分析  ·  仅展示与引用相符的解释"))
        rows.extend(("body", f"[{p.id}] {p.explanation}") for p in result.points)
    else:
        rows.append(("hint", "模型引用未覆盖问题，不展示推断。"))
    rows.extend([("head", "来源与限制"), ("body", result.notice), ("head", "本地引用")])
    # 缺证时核心可能只返回事实句，不保留模型解释。只列正文中实际引用的卡。
    for card in result.cards:
        if not any(line.startswith(f"[{card.id}] ") for line in facts.splitlines()):
            continue
        trace = result.evidence[card.id]
        rows.append(("hint", f"[{card.id}] {_TOOLS[card.tool]}  ·  第 {trace.round} 轮查询"))
        rows.append(("hint", "  /  ".join(trace.sources)))
        for locations in trace.locations.values():
            rows.append(("hint", "  /  ".join(locations)))
    return rows


class QuestionDialog:
    def __init__(self, overview):
        self.overview = overview
        self.owner = overview.controller
        self.app = app = self.owner.app
        self.previewed = None
        self.window = win = tk.Toplevel(overview.window, bg=_BG, padx=18, pady=14)
        win.title("BoardGuard · AI 工程问答（只读）")
        win.minsize(620, 450)
        win.geometry(f"{min(900, win.winfo_screenwidth()-60)}x{min(710, win.winfo_screenheight()-100)}")
        win.columnconfigure(0, weight=1)
        win.rowconfigure(4, weight=1)

        view = overview.view
        self.local = view.limitations["mode"] == "LOCAL_ONLY"
        title = tk.Frame(win, bg=_BG)
        title.grid(row=0, column=0, sticky="ew")
        tk.Label(title, text="AI 工程问答", font=(_FONT, 15, "bold"), bg=_BG, fg=_INK).pack(side="left")
        tk.Label(title, text=f"{view.names['工程']}    /    {view.captured_at:%m-%d %H:%M:%S} 已保存快照",
                 font=(_FONT, 10), bg=_BG, fg=_ACCENT, anchor="w", width=1).pack(
                     side="left", fill="x", expand=True, padx=12)
        limit = "只读本地关系，外部器件库来源未知" if self.local else "只读工程记录，仅核对库来源声明"
        self.limit = tk.Label(win, text=limit + "。不能确认采购、导通或电气性能。",
                              font=(_FONT, 9), bg=_BG, fg=_WARN, anchor="w", justify="left")
        self.limit.grid(row=1, column=0, sticky="ew", pady=(4, 10))
        self.limit.bind("<Configure>", lambda event: self.limit.configure(wraplength=max(1, event.width - 8)))

        ask = tk.Frame(win, bg=_BG)
        ask.grid(row=2, column=0, sticky="ew")
        ask.columnconfigure(0, weight=1)
        self.question = tk.StringVar(win)
        self.entry = ttk.Entry(ask, textvariable=self.question, font=(_FONT, 11), width=1)
        self.entry.grid(row=0, column=0, sticky="ew", ipady=3)
        self.preview_btn = ttk.Button(ask, text="预览发送内容", command=self.preview)
        self.preview_btn.grid(row=0, column=1, padx=(10, 0))
        self.status = tk.Label(win, font=(_FONT, 10, "bold"), bg=_BG, anchor="w", width=1)
        self.status.grid(row=3, column=0, sticky="ew", pady=(12, 6))
        sheet = tk.Frame(win, bg="white")
        sheet.grid(row=4, column=0, sticky="nsew")
        self.output = _text_box(sheet)

        actions = tk.Frame(win, bg=_BG)
        actions.grid(row=5, column=0, sticky="ew", pady=(10, 0))
        self.send_btn = ttk.Button(actions, text="确认发送给模型", style="Primary.TButton", command=self.send)
        self.send_btn.pack(side="right")
        ttk.Button(actions, text="关闭", command=win.destroy).pack(side="right", padx=8)
        self.cost = tk.Label(actions, text="调用模型可能收费", bg=_BG, fg=_WARN, font=(_FONT, 9))
        self.cost.pack(side="left")
        self._traces = [(var, var.trace_add("write", self.owner.model_changed)) for var in (
            app.model_provider_var, app.custom_endpoint_var, app.custom_model_var, app.api_key_var)]
        self._traces.append((self.question, self.question.trace_add("write", lambda *_: self.reset())))
        win.bind("<Destroy>", self._destroy, add="+")
        self.reset()

    def _destroy(self, event):
        if event.widget is self.window:
            for var, token in self._traces:
                var.trace_remove("write", token)
            self.previewed = None
            self.overview.qa = None
            self._cancel()

    def _cancel(self):
        if self.owner.asking:
            self.owner.qa_job.cancelled.set()

    def timed_out(self):
        self.status.configure(text="问答超时，已丢弃本次回答", fg=_WARN)
        _render(self.output, [("body", _HELP["TIMEOUT"]), ("hint", "已发出的请求无法撤回。")])

    def reset(self, message="输入问题后先预览，确认前不会发送。"):
        self._cancel()
        self.previewed = None
        self.status.configure(text=message, fg=_MUTED)
        _render(self.output, [
            ("head", "可以问什么"),
            ("body", "可以查器件的标注值、某个引脚连到哪个网，或统计网络上的焊盘。请写清图上的位号或网名。"),
            ("head", "发送前请留意"),
            ("body", "使用主窗口选定的模型。请勿输入密钥、文件路径或不希望分享的信息。"),
            ("hint", "只查已保存的版本，不包含未保存的编辑。无需模型时，在概览里按位号或网名本地查询。"),
        ])
        self.sync_buttons()

    def sync_buttons(self):
        free = self.owner.qa_job is None and not self.app._eda_busy()
        self.preview_btn.configure(state="normal" if free and self.question.get().strip() else "disabled")
        self.send_btn.configure(state="normal" if free and self.previewed else "disabled")

    def _stop(self, message):
        self.previewed = None
        self.status.configure(text="未发送", fg=_WARN)
        _render(self.output, [("body", message)])
        self.sync_buttons()
        return False

    def preview(self):
        if self.overview.qa is not self or self.owner.qa_job or self.app._eda_busy() or not self.overview.view:
            return False
        question = self.question.get().strip()
        try:
            check_question(question)
        except Stop as exc:
            return self._stop(_HELP[exc.args[0]])
        if _LOCAL.search(unquote(question)):
            return self._stop(_HELP["PRIVATE_INPUT"])
        target = _target(self.app)
        if not target:
            return self._stop("请在主窗口检查服务地址和模型名称，勿在其中填写密钥。")
        # 只对照主窗口已有的值，不主动查询系统或环境变量。
        for key in (self.app.api_key_var.get().strip(), self.app._saved_api_key):
            if any(_contains(s, key) for s in (*target[1:], question)):
                return self._stop(_HELP["PRIVATE_INPUT"])
        self.previewed = question, target, self.owner.generation
        self.status.configure(text="发送预览  ·  尚未联系模型", fg=_ACCENT)
        detail = "本地关系模式下隐藏型号和料号。" if self.local else "也可能包含工程记录的型号和料号。"
        _render(self.output, [
            ("head", "接收服务  ·  " + target[2]), ("body", target[1]),
            ("head", "按需发送的查询摘要"),
            ("body", "模型可分轮查询统计、位号、标注、封装、引脚、焊盘、网络和未关联对象。"
                     "会发送相应结果、临时引用和来源限制。" + detail),
            ("hint", "不上传完整工程、原始证据或本机路径。密钥仅用于服务认证，不放进对话。"),
            ("head", "将发送的问题"), ("body", question),
        ])
        self.sync_buttons()
        return True

    def send(self):
        if not self.previewed or self.owner.qa_job or self.app._eda_busy() or not self.overview.view:
            return False
        question, target, generation = self.previewed
        if self.previewed != (self.question.get().strip(), _target(self.app), self.owner.generation):
            return self._stop("问题、工程或模型已变化，请重新预览。")
        provider, endpoint, _ = target
        input_key = self.app._resolve_bound_input_key(provider, endpoint)
        if not self.previewed:
            return self._stop("密钥与服务地址不符，请检查模型设置。")
        store = (self.app._get_custom_credential_store(endpoint) if provider == MODEL_PROVIDER_CUSTOM
                 else self.app._deepseek_credential_store)
        self.previewed = None
        selected = Selection(Path(self.overview.path.get().strip()), self.overview.view.snapshot, generation)
        job = _QuestionJob(selected, question, target, input_key, store, self.app.env, self.owner.qa_client_factory,
                           self.app._get_planning_timeout_seconds())
        try:
            job.worker.start()
        except RuntimeError:
            return self._stop("无法启动问答，请稍后重试。")
        self.owner.qa_job = job
        self.app._sync_action_buttons()
        self.status.configure(text="正在核对快照并查询模型…", fg=_ACCENT)
        _render(self.output, [("body", "可继续本地查询。改动问题、模型或工程，或关闭窗口，会丢弃本次回答。"),
                              ("hint", "已发出的请求无法撤回。")])
        return True

    def finish(self, job):
        selected = job.current()
        if (not selected or selected.generation != self.owner.generation
                or selected.snapshot is not self.overview.view.snapshot
                or selected.path != Path(self.overview.path.get().strip())):
            self.reset("工程已变化，已丢弃回答。")
            return
        result = job.result
        if job.error or result is None:
            self.status.configure(text="问答已停止" if job.dispatched else "未发送", fg=_WARN)
            _render(self.output, [("body", job.error or _HELP["MODEL_ERROR"])])
        elif result.status == "INVALIDATED":
            self.overview.failed(result.reason)
        else:
            ok = result.status == "COMPLETED"
            self.status.configure(text=_TITLES[result.status], fg=_ACCENT if ok else _WARN)
            _render(self.output, _answer_rows(result))
