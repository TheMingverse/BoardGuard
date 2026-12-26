"""单板、单原理图页的只读关系查询，只处理普通 Python 字典和列表。

EngineeringGraph(snapshot).query({"op": "part", "ref": ref}, current_scope=active)
current_scope 由宿主独立提供，不能从模型请求中提取。宿主在关闭或切页时应
调用 invalidate()。核心仅检查声明间的一致性，不读取文件、核实来源或感知编辑器。

输入约定（所有标识与脚号使用非空精确字符串）：
* snapshot = {scope, valid: True, evidence, schematic: [...], pcb: [...], retired?: [...]}
* scope = {project, board, schematic, page, pcb, snapshot}，最后一项是快照标识。
* 每条对象记录均含 scope、id 和 evidence。evidence 是非空来源位置字符串列表。
* 两侧器件另含 uid、ref、device、footprint、part、expected 及 pins 或 pads。
  expected 是采集端提供的完整端点 ID 列表。无编号对象可用 null 表示读数未知。
  uid 为空串或 null 表示未绑定。part 未知时两侧均可填 null。details 可附
  deviceName、footprintName、symbol、supplier、manufacturer、manufacturerPart、
  partName、value。两侧均提供的值须相同。
* 引脚和实体焊盘另含 parent、number、net，可分别附 name 和 localId。
  parent 是本侧器件 ID。net 仅显式空字符串表示无网名。失效记录另含 side。
* 查询参数 part/connections/neighbors 用 ref，pin 用 ref 和 number，net 用 name，
  reverse 用 PCB 器件或焊盘的完整 pcbId，unbound/stats 无参数。所有请求含 op。
* 返回 status、reason、data、scope、evidence、basis、coverage 和 write。
  只有具备完整匹配依据的对象才进入网络和相邻器件统计。
"""

from collections import defaultdict
from copy import deepcopy

from ._index import (
    CONFLICT, GAP, INVALID, Problem, build_index, check_scope, fields, scope_of, sources, text,
)

__all__ = ["EngineeringGraph"]

_ARGS = {
    "part": {"ref"}, "connections": {"ref"}, "neighbors": {"ref"},
    "pin": {"ref", "number"}, "net": {"name"}, "reverse": {"pcbId"},
    "unbound": set(), "stats": set(),
}
_MISS = "NOT_FOUND"


def _neighbors(index, part):
    ref = part["ref"]
    shared = defaultdict(set)
    routes = {}
    for pin in part["connections"]:
        net = pin["net"]
        if not net or net in routes:
            continue
        own, others = [], []
        for end in index.nets[net]:
            if end["ref"] == ref:
                own.append(end)
            else:
                others.append(end)
                shared[end["ref"]].add(net)
        routes[net] = dict(source=own, others=others)
    peers = [dict(ref=key, sharedNets=sorted(names)) for key, names in sorted(shared.items())]
    return dict(ref=ref, peers=peers, via=routes, evidence=part["evidence"],
                omittedUnnamedPins=[p for p in part["connections"] if not p["net"]])


def _lookup(index, request):
    op = request["op"]
    if op == "stats":
        return "OK", "LINKED_COUNTS", index.counts
    if op == "unbound":
        return "OK", "UNBOUND_OBJECTS", index.unbound
    if op == "net":
        name = request["name"]
        ends = index.nets.get(name)
        if not ends:
            return _MISS, "NO_SUCH_LINKED_NET", None
        return "OK", "NAMED_ENDPOINTS", dict(
            name=name, pinCount=len(ends), padCount=sum(len(e["pads"]) for e in ends), endpoints=ends,
        )
    if op == "reverse":
        oid = request["pcbId"]
        if oid in index.retired:
            raise Problem(GAP, "RETIRED_OBJECT", *index.retired[oid])
        if oid in index.reverse:
            ref, number, pad = index.reverse[oid]
            part = index.parts[ref]
            if pad is None:
                return "OK", "PCB_COMPONENT", part
            return "OK", "PCB_PAD", dict(
                matchedPad=pad, endpoint=index.pins[ref, number],
                component={k: v for k, v in part.items() if k != "connections"},
            )
        for item in index.unbound:
            row = item["object"]
            if item["side"] == "pcb" and (
                row["id"] == oid or any(p["id"] == oid for p in row["pads"] or [])
            ):
                return GAP, item["reason"], item
        return _MISS, "NO_SUCH_PCB_OBJECT", None

    ref = request["ref"]
    part = index.parts.get(ref)
    if part is None:
        for item in index.unbound:
            if item["object"]["ref"] == ref:
                return GAP, item["reason"], item
        return _MISS, "NO_SUCH_COMPONENT", None
    if op == "part":
        return "OK", "LINKED_COMPONENT", part
    if op == "connections":
        return "OK", "PIN_PAD_RELATIONS", part["connections"]
    if op == "neighbors":
        return "OK", "SHARED_NAMED_NETS", _neighbors(index, part)
    end = index.pins.get((ref, request["number"]))
    if end is None:
        return _MISS, "NO_SUCH_PIN", None
    return "OK", "PIN_PADS" if end["net"] else "NET_NAME_EMPTY", end


class EngineeringGraph:
    """从声明的快照构建索引。无效快照保留错误，所有查询均拒绝读取部分索引。"""

    def __init__(self, snapshot):
        self._scope = None
        self._evidence = []
        self._failure = None
        self._invalidated = False
        try:
            fields(snapshot, {"scope", "valid", "evidence", "schematic", "pcb"}, "snapshot", {"retired"})
            self._scope = scope_of(snapshot["scope"], "snapshot")
            self._evidence = sources(snapshot, "snapshot")
            if snapshot["valid"] is not True:
                raise Problem(GAP, "STALE_SNAPSHOT", "snapshot")
            self._index = build_index(snapshot, self._scope)
        except Problem as error:
            self._failure = (error.status, error.reason, error.locations)

    def invalidate(self):
        """宿主发现工程变化后使旧图永久失效，不修改任何工程数据。"""
        self._invalidated = True

    def _reply(self, status, reason, data=None, locations=()):
        return deepcopy(dict(
            status=status, reason=reason, data=data, scope=self._scope, write=False,
            evidence=self._evidence, locations=list(locations),
            basis="CALLER_DECLARED_SNAPSHOT", coverage="LINKED_NAMED_NETS_ONLY",
        ))

    def query(self, request, *, current_scope=None):
        """请求与宿主范围分开校验。仅返回副本，不暴露内部索引。"""
        if type(request) is not dict or not all(type(k) is str for k in request):
            return self._reply(INVALID, "EXPECTED_REQUEST")
        op = request.get("op")
        if not text(op) or op not in _ARGS or request.keys() != _ARGS[op] | {"op"}:
            return self._reply(INVALID, "OP_OR_FIELDS")
        if not all(text(value) for value in request.values()):
            return self._reply(INVALID, "EXPECTED_STRING")
        if self._failure:
            status, reason, locations = self._failure
            return self._reply(status, reason, locations=locations)
        if self._invalidated:
            return self._reply(GAP, "STALE_SNAPSHOT")
        if current_scope is None:
            return self._reply(GAP, "CURRENT_SCOPE_REQUIRED")
        try:
            check_scope(scope_of(current_scope, "current_scope"), self._scope, "current_scope")
            return self._reply(*_lookup(self._index, request))
        except Problem as error:
            return self._reply(error.status, error.reason, locations=error.locations)
