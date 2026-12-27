"""受限本地快照 V1。图核心只核声明间的一致性，不能从输入提升物料权限。"""
import re

from ._index import CONFLICT, GAP, INVALID, Problem, fields, text


ATTRIBUTES = ("Convert to PCB", "Value", "Supplier Part", "Manufacturer", "Manufacturer Part",
              "LCSC Part Name", "Supplier", "Description", "Add into BOM")
OPAQUE_SOURCE = re.compile(r"[0-9a-f]{16}")
MISSING = object()


def _check(ok, reason, at):
    if not ok:
        raise Problem(CONFLICT, reason, at)


def _observation(item, at):
    fields(item, {"at"}, at, {"raw"})
    if not text(item["at"]):
        raise Problem(GAP, "MISSING_EVIDENCE", at)
    raw = item.get("raw", MISSING)
    if raw is MISSING:
        return "MISSING"
    if raw is None:
        raise Problem(GAP, "UNSUPPORTED_NULL", at)
    if type(raw) is not str:
        raise Problem(INVALID, "INVALID_ATTRIBUTE", at)
    if raw == "":
        return "EMPTY"
    if not text(raw):
        raise Problem(GAP, "UNSUPPORTED_WHITESPACE" if not raw.strip() else "INVALID_TEXT", at)
    return "TEXT"


def _resolve(key, sch, pcb, uid):
    """重新从六处观测推导状态。拒绝调用方直接提供有效值或可信标志。"""
    at = f"{uid}/{key}"
    fields(sch, {"instance", "default", "netlist", "repeat"}, at)
    fields(pcb, {"pcb", "pcbDefault"}, at)
    observations = {**sch, **pcb}
    states = {k: _observation(v, at) for k, v in observations.items()}
    instance, board, default, other, net, repeat = (
        observations[k].get("raw", MISSING)
        for k in ("instance", "pcb", "default", "pcbDefault", "netlist", "repeat")
    )
    _check(default == other, "DEFAULT_CONFLICT", at)
    _check(net == repeat, "REPEAT_CONFLICT", at)
    if instance is MISSING:
        _check(net == default, "UNSUPPORTED_INHERITANCE", at)
        state = "ABSENT" if default is MISSING else "DEFAULT_MATCHES_NETLIST"
    else:
        _check(instance == net, "NETLIST_ATTRIBUTE_CONFLICT", at)
        if key == "Supplier Part" and instance == "":
            _check(board == "", "PCB_CONFIRMATION_REQUIRED", at)
            state = "EXPLICIT_EMPTY"
        elif instance == default:
            state = "EXPLICIT_EMPTY" if instance == "" else "EXPLICIT_MATCH"
        elif key == "Value" and instance:
            _check(board == instance, "PCB_CONFIRMATION_REQUIRED", at)
            state = "EXPLICIT_NO_DEFAULT" if default is MISSING else "OVERRIDE_CONFIRMED"
        else:
            raise Problem(CONFLICT, "UNSUPPORTED_OVERRIDE", at)
    _check(board is MISSING or board == net, "PCB_ATTRIBUTE_CONFLICT", at)
    if key == "Convert to PCB":
        _check(net == default == "yes", "NOT_ON_BOARD", at)
    if key == "Add into BOM":
        _check(net in ("yes", "no"), "BOM_EVIDENCE", at)

    # 原始物料、型号和说明仅存本机采集证据。所有查询共用此安全投影。
    result = dict(state=state, sources=states)
    if key == "Value":
        result["observations"] = {k: dict(v) for k, v in observations.items()}
        if net is not MISSING:
            result["effective"] = net
    return result


def _identity(bound):
    return dict(local="LINKED" if bound else "UNBOUND", externalSource="UNKNOWN",
                procurementIdentity="UNKNOWN")


def bind_local(snapshot, index):
    """全图配对成功后执行，任何一条不完整都拒绝整图，不对外暴露半成品。"""
    pairs = {}
    by_device, by_source = {}, {}
    for side in ("schematic", "pcb"):
        for row in snapshot[side]:
            uid, oid = row["uid"], row["id"]
            local = row["local"]
            fields(local, {"deviceSource", "libraryUuid", "observations"}, oid)
            source = local["deviceSource"]
            expected = "" if side == "schematic" else snapshot["scope"]["project"]
            _check(text(source) and OPAQUE_SOURCE.fullmatch(source) and source != row["device"]
                   and local["libraryUuid"] == expected, "LIBRARY_SOURCE", oid)
            _check(by_device.setdefault(row["device"], source) == source
                   and by_source.setdefault(source, row["device"]) == row["device"], "DEVICE_SOURCE", oid)
            details = row.get("details", {})
            _check(row["part"] is None and details.keys() <= {"symbol", "footprintName"}
                   and text(details.get("symbol")) and text(row["device"]), "LOCAL_MATERIAL_FIELD", oid)
            fields(local["observations"], set(ATTRIBUTES) if uid else set(), oid)
            if uid:
                _check(text(details.get("footprintName")), "MISSING_FOOTPRINT", oid)
                pairs.setdefault(uid, {})[side] = local["observations"]
            else:
                _check(row["expected"] is None and
                       ((side == "schematic" and row["ref"] is row["uid"] is row["footprint"] is None)
                        or (side == "pcb" and row["uid"] == "" and text(row["ref"]) and text(row["footprint"]))),
                       "UNBOUND_AMBIGUOUS", oid)
    for item in index.unbound:
        item["object"]["identity"] = _identity(False)
    for part in index.parts.values():
        uid = part["uid"]
        pair = pairs[uid]
        attributes = {k: _resolve(k, pair["schematic"][k], pair["pcb"][k], uid) for k in ATTRIBUTES}
        part["attributes"] = attributes
        part["identity"] = _identity(True)
        value = attributes["Value"].get("effective")
        if value:
            part["details"]["value"] = value
        for endpoint in part["connections"]:
            endpoint["identity"] = _identity(True)
