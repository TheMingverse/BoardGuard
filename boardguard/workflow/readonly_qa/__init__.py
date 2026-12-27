"""单次静态工程问答。宿主注入已选上下文及兼容客户端，不负责采集、连接或写盘。

current() 每次从宿主取得同一时点的 Selection，切换、关闭、重读都须改变 generation。
run_readonly_qa(question, current=current, model_client=client) 返回 QAResult。
异步界面在消费结果时还需用当前代次核对结果，不能缓存成下一次问答的输入。
"""

from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
import time
from typing import Callable

from boardguard.adapters.engineering_snapshot import EngineeringSnapshot
from boardguard.core.errors import BoardGuardError

from ._answer import Answer, Point, answer
from ._source import check_objects, check_source, snapshot_limits, source_notice
from ._facts import Evidence, FactCard, make_card
from ._protocol import (MAX_CALLS, MAX_ROUNDS, NOTICE, PROMPT, Stop, check_label, check_question,
                        parse_response, require, tool_definitions)

__all__ = ["Selection", "QAResult", "FactCard", "Evidence", "Point", "run_readonly_qa", "tool_definitions"]


@dataclass(frozen=True)
class Selection:
    path: Path
    snapshot: EngineeringSnapshot
    generation: int


@dataclass(frozen=True)
class QAResult:
    """text 为本地事实。points 含模型引用及本地提示或已核实的旧格式说明。evidence 留在本机。"""

    status: str
    reason: str
    rounds: int
    calls: int
    text: str
    cards: tuple[FactCard, ...] = ()
    points: tuple[Point, ...] = ()
    evidence: dict[str, Evidence] = field(default_factory=dict, repr=False)
    notice: str = NOTICE
    live: bool = False
    write: bool = False
    limitations: dict | None = None


class _Context:
    def __init__(self, current):
        self.current = current
        try:
            selected = current()
            self.path, self.snapshot, self.generation = selected.path, selected.snapshot, selected.generation
            self.scope = self.snapshot.scope.copy()
            self.graph = self.snapshot.graph
            self.limits = None
            require(isinstance(self.path, Path) and self.path.is_absolute()
                    and type(self.generation) is int and self.generation >= 0
                    and self.scope.keys() == {"project", "board", "schematic", "page", "pcb", "snapshot"}
                    and all(type(v) is str and v.strip() for v in self.scope.values()), "NO_CONTEXT")
        except Exception:
            raise Stop("NO_CONTEXT") from None

    def _compare(self):
        now = self.current()
        require(now.snapshot is self.snapshot and now.path == self.path and self.snapshot.graph is self.graph
                and type(now.generation) is int and now.generation == self.generation
                and self.snapshot.scope == self.scope, "CONTEXT_CHANGED")

    def check(self):
        try:
            self._compare()
            require(self.snapshot.recheck(self.path) is True, "STALE_SNAPSHOT")
            self._compare()  # 磁盘复核期间也可能已切换
            limits = snapshot_limits(self.snapshot, self.scope)
            if self.limits is None:
                self.limits = limits
            else:
                require(limits == self.limits, "SOURCE_LIMITS")
            self._compare()
        except Stop:
            raise
        except Exception:
            raise Stop("CONTEXT_UNAVAILABLE") from None


class _Task:
    def __init__(self, question, current, client, max_rounds, timeout):
        self.question = question
        self.context = _Context(current)
        self.client = client
        self.limit = max_rounds
        self.deadline = time.monotonic() + timeout
        self.rounds = self.calls = self.size = 0
        self.ids, self.requests = set(), set()
        self.cards, self.evidence, self.handles = {}, {}, {}
        self.roles = {}
        self.messages = [dict(role="system", content=PROMPT), dict(role="user", content=question)]

    def _check(self):
        self.context.check()
        remaining = self.deadline - time.monotonic()
        require(remaining > 0, "TIMEOUT")
        return remaining

    def _ask(self):
        remaining = self._check()
        require(remaining >= 0.05, "TIMEOUT")
        if not self.rounds:
            self.messages[0]["content"] += "\n" + source_notice(self.context.limits)
        self.rounds += 1
        try:
            response = self.client.chat_completions(
                messages=deepcopy(self.messages), tools=tool_definitions(), timeout=remaining,
            )
        except TimeoutError:
            raise Stop("MODEL_TIMEOUT") from None
        except BoardGuardError as error:
            raise Stop("MODEL_TIMEOUT" if error.code == "MODEL_TIMEOUT" else "MODEL_ERROR") from None
        except Exception:
            raise Stop("MODEL_ERROR") from None
        finally:
            self._check()
        return parse_response(response)

    def _prepare(self, calls):
        """先校验整批，包括反查来源、跨轮重复和预算。只转换声明过的参数。"""
        require(self.calls + len(calls) <= MAX_CALLS, "CALL_LIMIT")
        batch = []
        for call in calls:
            require(call.call_id not in self.ids, "DUPLICATE_CALL_ID")
            self.ids.add(call.call_id)
            if call.tool == "reverse":
                handle = call.args["handle"]
                require(handle in self.handles, "UNKNOWN_HANDLE")
                request = dict(op="reverse", pcbId=self.handles[handle].pcb_id)
            else:
                request = dict(op=call.tool, **call.args)
            key = tuple(sorted(request.items()))
            require(key not in self.requests, "REPEATED_CALL")
            self.requests.add(key)
            batch.append((call, request))
        return batch

    def _query(self, call, request):
        self._check()
        self.calls += 1
        try:
            reply = self.context.snapshot.query(request.copy())
            card, trace = make_card(call, request, reply, self.context, self.handles, self.calls, self.rounds)
        except Stop:
            raise
        except Exception:
            raise Stop("TOOL_ERROR") from None
        finally:
            self._check()
        self.cards[card.id] = card
        self.evidence[card.id] = trace
        payload = card.payload()
        self.size += len(payload.encode("utf-8"))
        require(self.size <= 16 * 1024, "RESULT_LIMIT")
        return dict(role="tool", tool_call_id=call.call_id, content=payload)

    def _role_lookup(self, name):
        """限本轮的本地消歧。只返回名称角色，绝不用查询内容补足模型漏引的证据。"""
        try:
            check_label(name)
        except Stop:
            return "unknown"
        if name in self.roles:
            return self.roles[name]
        if len(self.roles) >= MAX_CALLS:
            return "unknown"

        def lookup(request, found, missing):
            self._check()
            try:
                reply = self.context.snapshot.query(request)
                limits = check_source(reply, self.context.scope, self.context.limits["mode"])
                check_objects(request["op"], reply, limits)
                require(reply.get("evidence"), "MISSING_EVIDENCE")
                state = reply["status"], reply["reason"]
                if state == ("NOT_FOUND", missing) and reply["data"] is None:
                    return False
                key = "ref" if request["op"] == "part" else "name"
                if state == ("OK", found) and reply["data"][key] == name:
                    return True
                return None  # 包括未绑定，不能把无法确认当作不存在
            except Stop:
                raise
            except Exception:
                raise Stop("TOOL_ERROR") from None
            finally:
                self._check()

        part = lookup(dict(op="part", ref=name), "LINKED_COMPONENT", "NO_SUCH_COMPONENT")
        net = lookup(dict(op="net", name=name), "NAMED_ENDPOINTS", "NO_SUCH_LINKED_NET")
        role = {(True, False): "part", (False, True): "net", (False, False): "missing"}.get(
            (part, net), "unknown")
        self.roles[name] = role
        return role

    def _publish(self, result: Answer):
        # 未命中时采用该次实际返回的 UNKNOWN，不用成功统计的身份替代。
        cited = {p.id for p in result.points}
        limits = next((c.limitations for c in self.cards.values()
                       if c.status != "OK" and (not cited or c.id in cited)), self.context.limits).copy()
        notice = source_notice(limits)
        output = QAResult(result.status, result.reason, self.rounds, self.calls, result.text + "\n" + notice,
                          tuple(self.cards.values()), result.points, self.evidence,
                          notice=NOTICE + notice, limitations=limits)
        self._check()
        return output

    def run(self):
        while self.rounds < self.limit:
            calls, content = self._ask()
            if not calls:
                self._check()
                result = answer(self.question, content, self.cards, self._role_lookup)
                return self._publish(result)
            batch = self._prepare(calls)
            require(self.rounds < self.limit, "ROUND_LIMIT")
            replies = [self._query(call, req) for call, req in batch]
            self.messages.append(dict(role="assistant", content=None, tool_calls=[c.message() for c in calls]))
            self.messages.extend(replies)
        raise Stop("ROUND_LIMIT")


def run_readonly_qa(question: str, *, current: Callable[[], Selection | None], model_client,
                    max_rounds: int = MAX_ROUNDS, timeout: float = 45.0) -> QAResult:
    """同步运行一次。timeout 为总秒数，客户端须支持 timeout 并负责中止阻塞请求。

    COMPLETED 仅表示所引查询完成，不表示工程或模型推断通过验收。
    PARTIAL 表示卡片被裁剪。证据不足或安全停止时不采信模型自由文本。
    """
    task = None
    try:
        require(type(max_rounds) is int and 1 <= max_rounds <= MAX_ROUNDS
                and type(timeout) in (int, float) and 0.05 <= timeout <= 300, "INVALID_LIMIT")
        check_question(question)
        task = _Task(question, current, model_client, max_rounds, timeout)
        return task.run()
    except Stop as exc:
        reason = exc.args[0]
        status, text = "STOPPED", "只读问答已停止，未发布查询结果。"
        if reason in ("NO_CONTEXT", "CONTEXT_CHANGED", "STALE_SNAPSHOT", "CONTEXT_UNAVAILABLE"):
            status, text = "INVALIDATED", "无法确认当前工程及快照，请重新选择并读取工程。"
        elif reason in ("UNVERIFIED_SNAPSHOT", "SOURCE_LIMITS"):
            status, text = "INVALIDATED", "无法核实正式采集来源或只读限制，请重新读取工程。"
        elif reason in ("NO_EVIDENCE", "MODEL_INSUFFICIENT", "INVALID_CITATION", "CONTRADICTION",
                        "INVALID_ANSWER", "UNSUPPORTED_EXPLANATION", "MISSING_EVIDENCE"):
            status, text = "INSUFFICIENT_EVIDENCE", "证据不足或回答与证据不一致，无法给出可靠结论。"
        elif reason == "READ_ONLY":
            text = "此入口只能查询已保存的工程，不能修改、审批或执行。"
        elif reason == "PRIVATE_INPUT":
            text = "问题可能包含路径或敏感信息，未发送给模型。"
        return QAResult(status, reason, task.rounds if task else 0, task.calls if task else 0, text)
