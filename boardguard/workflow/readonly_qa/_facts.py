"""从正式快照答复挑选可展示的字段。事实卡和本地追溯记录始终分开。"""

from dataclasses import asdict, dataclass, field
from secrets import token_hex

from ._protocol import MAX_TEXT, encode, private, require
from ._source import check_objects, check_source


MAX_ROWS = 10
MAX_BYTES = 4096
_MAX_PADS = 4
_MAX_NETS = 5


@dataclass(frozen=True)
class Evidence:
    """仅留宿主。可在相同快照上重放 request，核对原始两侧证据及每行来源。"""

    scope: dict
    generation: int
    round: int
    call_id: str
    request: dict
    sources: tuple[str, ...]
    derived_from: str | None  # 反查句柄的签发卡
    locations: dict[str, tuple[str, ...]]  # 展示行对应的源位置，未展开部分用 request 重查
    basis: str
    coverage: str
    limitations: dict


@dataclass(frozen=True)
class ObjectRef:
    pcb_id: str
    issuer: str
    ref: str
    number: str | None


@dataclass
class FactCard:
    id: str
    tool: str
    query: dict
    status: str
    reason: str
    limitations: dict
    facts: dict = field(default_factory=dict)
    rows: list = field(default_factory=list)
    total: int = 0
    shown: int = 0
    truncated: bool = False
    handles: list = field(default_factory=list)
    notes: tuple = ()

    def payload(self):
        return encode(asdict(self))

    def fits(self):
        return len(self.payload().encode("utf-8")) <= MAX_BYTES

    def label(self, value):
        if value is None:
            return None
        require(type(value) is str and value.isprintable(), "INVALID_RESULT")
        if len(value) > MAX_TEXT or private(value):
            self.truncated = True
            return None
        return value

    def take(self, rows, project):
        self.total = len(rows)
        for row in rows[:MAX_ROWS]:
            self.rows.append(project(row))
            self.shown += 1
            if not self.fits():
                self.rows.pop()
                self.shown -= 1
                break
        self.truncated |= self.shown != self.total

    def issue(self, handles, pcb_id):
        require(type(pcb_id) is str and pcb_id.strip(), "INVALID_RESULT")
        handle = "obj_" + token_hex(12)
        handles[handle] = ObjectRef(pcb_id, self.id, self.query["ref"], self.query.get("number"))
        self.handles.append(handle)


def _endpoint(card, end):
    require(end["netState"] == ("NAMED" if end["net"] else "EMPTY_NAME"), "INVALID_RESULT")
    return dict(number=card.label(end["number"]), net=card.label(end["net"]),
                netState=end["netState"], padCount=len(end["pads"]))


def _part(card, part):
    card.facts = dict(ref=card.label(part["ref"]), part=card.label(part["part"]),
                      pinCount=len(part["connections"]))
    local = card.limitations["mode"] == "LOCAL_ONLY"
    keys = ("footprintName", "value") if local else ("deviceName", "footprintName", "manufacturerPart", "value")
    for key in keys:
        if key in part["details"]:
            card.facts[key] = card.label(part["details"][key])
    card.notes = ("器件标注来自快照，不能据此确认实际装配情况。",)
    if local:
        card.notes += ("仅核实本地关系，外部库来源与采购身份未知。",)
    else:
        card.notes += ("工程记录的料号不代表有库存或可直接替换。",)


def _neighbors(card, data):
    def peer(row):
        names = row["sharedNets"]
        card.truncated |= len(names) > _MAX_NETS
        return dict(ref=card.label(row["ref"]), sharedNetCount=len(names),
                    sharedNets=[card.label(n) for n in names[:_MAX_NETS]])

    card.facts = dict(peerCount=len(data["peers"]), unnamedPins=len(data["omittedUnnamedPins"]))
    card.notes = ("这里只列直接共网的器件，不包含间接相连的器件。", "共用网络无法确定信号方向。")
    card.take(data["peers"], peer)


def _unbound(card, item):
    require(item["side"] in ("schematic", "pcb") and item["reason"] == "NO_UID", "INVALID_RESULT")
    return dict(side=item["side"], ref=card.label(item["object"]["ref"]))


_OK = {
    "stats": {"LINKED_COUNTS"}, "part": {"LINKED_COMPONENT"}, "connections": {"PIN_PAD_RELATIONS"},
    "pin": {"PIN_PADS", "NET_NAME_EMPTY"}, "net": {"NAMED_ENDPOINTS"},
    "neighbors": {"SHARED_NAMED_NETS"}, "unbound": {"UNBOUND_OBJECTS"},
    "reverse": {"PCB_PAD", "PCB_COMPONENT"},
}
_MISS = {"net": {"NO_SUCH_LINKED_NET"}, "pin": {"NO_SUCH_PIN", "NO_SUCH_COMPONENT"},
         "part": {"NO_SUCH_COMPONENT"}, "connections": {"NO_SUCH_COMPONENT"},
         "neighbors": {"NO_SUCH_COMPONENT"}}


def _project(card, data, handles):
    op = card.tool
    if card.status == "NOT_FOUND":
        require(data is None and card.reason in _MISS.get(op, ()), "INVALID_RESULT")
        card.facts = dict(found=False)
        card.notes = ("当前关联范围内未找到匹配项，请核对名称、位号或脚号。",)
        return
    if card.status == "INSUFFICIENT_EVIDENCE":
        require(op in ("part", "connections", "pin", "neighbors") and card.reason == "NO_UID",
                "INVALID_RESULT")
        require(data["object"]["ref"] == card.query["ref"], "INVALID_RESULT")
        card.facts = dict(bound=False, **_unbound(card, data))
        card.notes = ("对象缺少跨图绑定，不能确认对应关系。",)
        return

    require(card.status == "OK" and card.reason in _OK[op], "INVALID_RESULT")
    if op in ("part", "pin", "neighbors"):
        require(data["ref"] == card.query["ref"], "INVALID_RESULT")
    if op == "pin":
        require(data["number"] == card.query["number"]
                and (card.reason == "NET_NAME_EMPTY") == (data["net"] == ""), "INVALID_RESULT")
    if op == "reverse":
        target = handles[card.query["handle"]]
        if target.number is None:
            require(card.reason == "PCB_COMPONENT" and data["pcbId"] == target.pcb_id
                    and data["ref"] == target.ref, "INVALID_RESULT")
        else:
            require(card.reason == "PCB_PAD" and data["matchedPad"]["padId"] == target.pcb_id
                    and data["endpoint"]["ref"] == target.ref
                    and data["endpoint"]["number"] == target.number
                    and data["matchedPad"] in data["endpoint"]["pads"], "INVALID_RESULT")

    if op == "stats":
        card.facts = {k: data[k] for k in ("schRaw", "pcbCount", "linked", "pins", "pads",
                                           "namedNets", "emptyNetPads")}
        card.facts.update(schUnbound=data["unbound"]["schematic"], pcbUnbound=data["unbound"]["pcb"])
        require(all(type(n) is int and n >= 0 for n in card.facts.values()), "INVALID_RESULT")
        card.notes = ("原理图与 PCB 的对象总数分别统计，关联数只计能配对的器件。",
                      "同号的多个实体焊盘可能对应同一逻辑脚。")
    elif op == "part" or card.reason == "PCB_COMPONENT":
        _part(card, data)
        if op == "part":
            card.issue(handles, data["pcbId"])
    elif op == "pin" or card.reason == "PCB_PAD":
        end = data if op == "pin" else data["endpoint"]
        card.facts = dict(ref=card.label(end["ref"]), **_endpoint(card, end))
        card.notes = ("一个逻辑脚可以对应多个实体焊盘。", "网名只说明设计中的连接关系。")
        if not end["net"]:
            card.notes = ("该脚网名为空，无法据此判定悬空、断路或和其他空名脚相连。",)
        if op == "pin":
            for pad in end["pads"][:_MAX_PADS]:
                card.issue(handles, pad["padId"])
            card.truncated = card.truncated or len(end["pads"]) > _MAX_PADS
    elif op == "net":
        ends = data["endpoints"]
        require(data["name"] == card.query["name"] and type(data["pinCount"]) is int
                and data["pinCount"] == len(ends) > 0 and type(data["padCount"]) is int
                and len({(e["ref"], e["number"]) for e in ends}) == len(ends)
                and all(e["net"] == data["name"] for e in ends)
                and data["padCount"] == sum(len(e["pads"]) for e in ends), "INVALID_RESULT")
        # 一个器件可有多个同网逻辑脚。必须在裁剪前按位号去重，不能拿展示行数当器件总数。
        card.facts = dict(pinCount=len(ends), padCount=data["padCount"],
                          componentCount=len({e["ref"] for e in ends}))
        card.notes = ("逻辑脚数和实体焊盘数分别统计。", "同网不能证明实际走线已经导通。")
        card.take(ends, lambda e: dict(ref=card.label(e["ref"]), number=card.label(e["number"]),
                                      padCount=len(e["pads"])))
    elif op == "connections":
        require(all(e["ref"] == card.query["ref"] for e in data), "INVALID_RESULT")
        card.facts = dict(pinCount=len(data), unnamedPins=sum(not e["net"] for e in data))
        card.notes = ("每行对应一个逻辑脚，焊盘数另计。", "空网名不能作为共网依据。")
        card.take(data, lambda e: _endpoint(card, e))
    elif op == "neighbors":
        _neighbors(card, data)
    elif op == "unbound":
        card.facts = dict(unboundCount=len(data))
        card.notes = ("缺少绑定的两侧对象不能自动配对。",)
        card.take(data, lambda item: _unbound(card, item))


def _locations(card, data):
    """只存展示范围内的来源索引，完整清单和同网路径可按 request 复查。"""
    locations = {}

    def add(label, refs):
        require(type(refs) is list and refs and all(type(s) is str and s.strip() for s in refs),
                "MISSING_EVIDENCE")
        locations[label] = tuple(refs)

    def component(label, row):
        for side in ("schematic", "pcb"):
            add(f"{label}.{side}", row["evidence"][side])

    def endpoint(label, end):
        component(label, end)
        add(f"{label}.pin", end["evidence"]["pin"])
        for i, pad in enumerate(end["pads"][:_MAX_PADS]):
            add(f"{label}.pads.{i}", pad["evidence"])

    if card.status == "NOT_FOUND" or card.tool == "stats":
        return locations
    if card.status != "OK":
        add("facts", data["object"]["evidence"])
    elif card.tool == "pin":
        endpoint("facts", data)
    elif card.reason == "PCB_PAD":
        endpoint("facts", data["endpoint"])
        add("matchedPad", data["matchedPad"]["evidence"])
    elif card.tool == "neighbors":
        component("facts", data)
        for i, peer in enumerate(data["peers"][:card.shown]):
            for j, name in enumerate(peer["sharedNets"][:_MAX_NETS]):
                via = data["via"][name]
                other = next(e for e in via["others"] if e["ref"] == peer["ref"])
                # 每条共网关系保留双方至少一个逻辑脚的出处。
                add(f"rows.{i}.sharedNets.{j}.source", via["source"][0]["evidence"]["pin"])
                add(f"rows.{i}.sharedNets.{j}.peer", other["evidence"]["pin"])
    elif card.tool == "unbound":
        for i, row in enumerate(data[:card.shown]):
            add(f"rows.{i}", row["object"]["evidence"])
    elif card.tool in ("net", "connections"):
        rows = data["endpoints"] if card.tool == "net" else data
        for i, row in enumerate(rows[:card.shown]):
            endpoint(f"rows.{i}", row)
    else:
        component("facts", data)
    return locations


def make_card(call, request, reply, context, handles, index, round_number):
    limits = check_source(reply, context.scope, context.limits["mode"])
    check_objects(call.tool, reply, limits)
    sources = reply["evidence"]
    require(type(sources) is list and sources and all(type(s) is str and s.strip() for s in sources),
            "MISSING_EVIDENCE")
    card = FactCard(f"E{index}-{token_hex(6)}", call.tool, call.args.copy(), reply["status"], reply["reason"],
                    limits)
    _project(card, reply["data"], handles)
    require(card.fits(), "RESULT_LIMIT")
    parent = handles[call.args["handle"]].issuer if call.tool == "reverse" else None
    trace = Evidence(context.scope.copy(), context.generation, round_number, call.call_id,
                     request.copy(), tuple(sources), parent, _locations(card, reply["data"]),
                     reply["basis"], reply["coverage"], limits.copy())
    return card, trace
