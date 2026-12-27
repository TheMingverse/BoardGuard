"""校验单板快照，按文档内 ID、跨文档 UID 和脚号建立一次性索引。"""

from collections import defaultdict
from dataclasses import dataclass, field

GAP = "INSUFFICIENT_EVIDENCE"
CONFLICT = "CONFLICT"
INVALID = "INVALID_INPUT"

SCOPE = frozenset({"project", "board", "schematic", "page", "pcb", "snapshot"})
BASE = {"scope", "evidence", "id"}
COMPONENT = BASE | {"uid", "ref", "device", "footprint", "part", "expected"}
ENDPOINT = BASE | {"parent", "number", "net"}
DETAILS = {"deviceName", "footprintName", "symbol", "supplier", "manufacturer",
           "manufacturerPart", "partName", "value"}


class Problem(ValueError):
    def __init__(self, status, reason, *locations):
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.locations = list(locations)


def text(value):
    return type(value) is str and bool(value) and value.isprintable() and value.strip() == value


def fields(row, required, at, optional=()):
    if type(row) is not dict or not all(type(k) is str for k in row):
        raise Problem(INVALID, "EXPECTED_RECORD", at)
    missing = required - row.keys()
    if missing:
        raise Problem(GAP, "MISSING_FIELD", at, *sorted(missing))
    if row.keys() - required - set(optional):
        raise Problem(INVALID, "UNEXPECTED_FIELD", at)


def scope_of(value, at):
    fields(value, SCOPE, at)
    if not all(text(v) for v in value.values()):
        raise Problem(GAP, "INCOMPLETE_SCOPE", at)
    return {key: value[key] for key in sorted(SCOPE)}


def check_scope(actual, expected, at):
    for key in sorted(SCOPE - {"snapshot"}):
        if actual[key] != expected[key]:
            raise Problem(CONFLICT, "SCOPE_MISMATCH", at, key)
    if actual["snapshot"] != expected["snapshot"]:
        raise Problem(GAP, "STALE_SNAPSHOT", at)


def sources(row, at):
    refs = row["evidence"]
    if type(refs) is not list or not refs or not all(text(r) for r in refs):
        raise Problem(GAP, "MISSING_EVIDENCE", at)
    return sorted(set(refs))


def identify(row, scope, at, seen):
    check_scope(scope_of(row["scope"], at), scope, at)
    evidence = sources(row, at)
    key = row["id"]
    if not text(key):
        raise Problem(GAP, "MISSING_ID", at)
    # 同一文档内器件和端点共用反查空间。不同文档允许使用相同字符串。
    if key in seen:
        raise Problem(CONFLICT, "DUPLICATE_ID", *seen[key], *evidence)
    seen[key] = evidence
    return evidence


def array(value, at):
    if type(value) is not list:
        raise Problem(GAP if value is None else INVALID, "EXPECTED_LIST", at)
    return value


def endpoints(row, side, scope, seen, at):
    pins = side == "schematic"
    children = row["pins" if pins else "pads"]
    expected = row["expected"]
    if children is None and expected is None and not row["uid"]:
        return None  # 未绑定对象的未知读数，不能改写成空列表。
    expected = array(expected, at)
    if not all(text(key) for key in expected):
        raise Problem(INVALID, "INVALID_EXPECTED_ID", at)
    if len(set(expected)) != len(expected):
        raise Problem(CONFLICT, "DUPLICATE_EXPECTED_ID", at)
    result = []
    for i, child in enumerate(array(children, at)):
        path = f"{at}.endpoints[{i}]"
        fields(child, ENDPOINT, path, {"name"} if pins else {"localId"})
        evidence = identify(child, scope, path, seen)
        if not text(child["parent"]) or child["parent"] != row["id"]:
            raise Problem(CONFLICT, "WRONG_PARENT", *evidence)
        if not text(child["number"]):
            raise Problem(GAP, "MISSING_NUMBER", *evidence)
        net = child["net"]
        if type(net) is not str or (net and not text(net)):
            raise Problem(GAP, "INVALID_NET", *evidence)
        entry = dict(id=child["id"], number=child["number"], net=net, evidence=evidence)
        extra = "name" if pins else "localId"
        if extra in child:
            if not text(child[extra]):
                raise Problem(INVALID, "INVALID_LABEL", path)
            entry[extra] = child[extra]
        result.append(entry)
    actual = {e["id"] for e in result}
    if actual != set(expected):
        status = GAP if actual < set(expected) else CONFLICT
        raise Problem(status, "ENDPOINT_INVENTORY", at, *sorted(actual ^ set(expected)))
    if row["uid"] and not actual:
        raise Problem(GAP, "NO_ENDPOINTS", at)
    return sorted(result, key=lambda e: (e["number"], e["id"]))


def component(row, side, scope, seen, at, local):
    key = "pins" if side == "schematic" else "pads"
    fields(row, COMPONENT | {key} | ({"local"} if local else set()), at, {"details"})
    evidence = identify(row, scope, at, seen)
    result = {"id": row["id"], "evidence": evidence}
    for name in ("uid", "ref", "device", "footprint", "part"):
        value = row[name]
        if value is not None and not (type(value) is str and (value == "" or text(value))):
            raise Problem(INVALID, "INVALID_ATTRIBUTE", at, name)
        result[name] = value
    if row["uid"] and not all(row[k] for k in ("ref", "device", "footprint")):
        raise Problem(GAP, "INCOMPLETE_IDENTITY", *evidence)
    details = row.get("details", {})
    fields(details, set(), at, DETAILS)
    if not all(text(v) for v in details.values()):
        raise Problem(INVALID, "INVALID_DETAILS", at)
    result["details"] = dict(sorted(details.items()))
    result[key] = endpoints(row, side, scope, seen, at)
    return result


def unique(rows, key, reason):
    index = {}
    for row in rows:
        value = row.get(key)
        if not value:
            continue
        if value in index:
            raise Problem(CONFLICT, reason, *index[value]["evidence"], *row["evidence"])
        index[value] = row
    return index


@dataclass
class Index:
    parts: dict = field(default_factory=dict)
    pins: dict = field(default_factory=dict)
    reverse: dict = field(default_factory=dict)
    nets: dict = field(default_factory=lambda: defaultdict(list))
    unbound: list = field(default_factory=list)
    retired: dict = field(default_factory=dict)
    counts: dict = field(default_factory=dict)


def link(index, sch, pcb):
    for key in ("ref", "device", "footprint", "part"):
        if sch[key] != pcb[key]:
            raise Problem(CONFLICT, "IDENTITY_MISMATCH", key, *sch["evidence"], *pcb["evidence"])
    details = dict(sch["details"])
    for key, value in pcb["details"].items():
        if key in details and details[key] != value:
            raise Problem(CONFLICT, "ATTRIBUTE_MISMATCH", key, *sch["evidence"], *pcb["evidence"])
        details[key] = value

    pins = unique(sch["pins"], "number", "DUPLICATE_PIN_NUMBER")
    unique(pcb["pads"], "localId", "DUPLICATE_LOCAL_PAD")
    pads = defaultdict(list)
    for pad in pcb["pads"]:
        pads[pad["number"]].append(pad)
    if pins.keys() != pads.keys():
        raise Problem(GAP, "PIN_PAD_COVERAGE", *sch["evidence"], *pcb["evidence"],
                      *sorted(pins.keys() ^ pads.keys()))

    ref = sch["ref"]
    identity = dict(ref=ref, uid=sch["uid"], schId=sch["id"], pcbId=pcb["id"])
    evidence = dict(schematic=sch["evidence"], pcb=pcb["evidence"])
    connections = []
    for number, pin in pins.items():
        net = pin["net"]
        physical = []
        for pad in pads[number]:
            if pad["net"] != net:
                raise Problem(CONFLICT, "NET_MISMATCH", *pin["evidence"], *pad["evidence"])
            physical.append(dict(padId=pad["id"], localPad=pad.get("localId"), evidence=pad["evidence"]))
            index.reverse[pad["id"]] = (ref, number, physical[-1])
        end = dict(identity, number=number, pinId=pin["id"], pinName=pin.get("name"),
                   net=net, netState="NAMED" if net else "EMPTY_NAME", pads=physical,
                   evidence=dict(evidence, pin=pin["evidence"]))
        index.pins[ref, number] = end
        connections.append(end)
        if net:
            index.nets[net].append(end)
    index.reverse[pcb["id"]] = (ref, None, None)
    index.parts[ref] = dict(identity, device=sch["device"], footprint=sch["footprint"],
                            part=sch["part"], details=dict(sorted(details.items())),
                            evidence=evidence, connections=connections)


def build_index(snapshot, scope):
    index = Index()
    by_uid, by_ref, seen = {}, {}, {"schematic": {}, "pcb": {}}
    local = snapshot.get("sourceMode") == "LOCAL_ONLY"
    for side in seen:
        rows = [component(r, side, scope, seen[side], f"{side}[{i}]", local)
                for i, r in enumerate(array(snapshot[side], side))]
        by_uid[side] = unique(rows, "uid", "DUPLICATE_UID")
        by_ref[side] = unique(rows, "ref", "DUPLICATE_REF")
        for row in sorted(rows, key=lambda r: r["id"]):
            if not row["uid"]:
                index.unbound.append(dict(side=side, reason="NO_UID", status=GAP, object=row))
    for i, row in enumerate(array(snapshot.get("retired", []), "retired")):
        at = f"retired[{i}]"
        fields(row, BASE | {"side"}, at)
        side = row["side"]
        if not text(side) or side not in seen:
            raise Problem(INVALID, "INVALID_SIDE", at)
        evidence = identify(row, scope, at, seen[side])
        if side == "pcb":
            index.retired[row["id"]] = evidence

    # 位号只用于发现矛盾，不生成配对。
    for ref in sorted(by_ref["schematic"].keys() & by_ref["pcb"].keys()):
        a, b = by_ref["schematic"][ref], by_ref["pcb"][ref]
        if a["uid"] != b["uid"] or not a["uid"]:
            raise Problem(CONFLICT, "AMBIGUOUS_REF", *a["evidence"], *b["evidence"])
    sch, pcb = by_uid["schematic"], by_uid["pcb"]
    if sch.keys() != pcb.keys():
        raise Problem(GAP, "UNPAIRED_UID", *sorted(sch.keys() ^ pcb.keys()))
    for uid in sorted(sch, key=lambda k: sch[k]["ref"]):
        link(index, sch[uid], pcb[uid])
    index.counts = dict(
        linked=len(index.parts), pins=len(index.pins), namedNets=len(index.nets),
        pads=sum(len(end["pads"]) for end in index.pins.values()),
        emptyNetPads=sum(len(end["pads"]) for end in index.pins.values() if not end["net"]),
        unbound={side: sum(r["side"] == side for r in index.unbound) for side in seen},
        schRaw=len(snapshot["schematic"]), pcbCount=len(snapshot["pcb"]),
    )
    return index
