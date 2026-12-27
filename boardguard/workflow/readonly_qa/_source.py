"""锁定正式采集来源，只传递核心已给出的限制。未命中时不能提升对象身份。"""

from boardguard.adapters.engineering_snapshot import EngineeringSnapshot

from ._protocol import require


_DENIED = ("write", "replace", "purchase", "bom", "pcbSync", "electrical")
_FIELDS = {"mode", "localIdentity", "externalSource", "procurementIdentity", *_DENIED}


def check_source(reply, scope, mode=None):
    """首次用正式快照的统计结果定模式，后续逐次核对。返回独立副本。"""
    require(type(reply) is dict and reply.get("scope") == scope and reply.get("write") is False
            and reply.get("live") is False and reply.get("basis") == "STATIC_EPRJ3_SNAPSHOT"
            and reply.get("coverage") == "LINKED_NAMED_NETS_ONLY", "INVALID_RESULT")
    require(reply.get("status") in ("OK", "NOT_FOUND", "INSUFFICIENT_EVIDENCE"), "INVALID_RESULT")
    limits = reply.get("limitations")
    require(type(limits) is dict and limits.keys() == _FIELDS, "SOURCE_LIMITS")
    ok = reply["status"] == "OK"
    strict = limits["mode"] == "STRICT"
    require(limits["mode"] in ("STRICT", "LOCAL_ONLY") and (mode is None or limits["mode"] == mode)
            and limits["localIdentity"] == ("VERIFIED_LINKS" if ok else "UNKNOWN")
            and limits["externalSource"] == ("MATCHED_DECLARATION" if strict and ok else "UNKNOWN")
            and limits["procurementIdentity"] == "UNKNOWN"
            and all(limits[k] is False for k in _DENIED), "SOURCE_LIMITS")
    return limits.copy()


def snapshot_limits(snapshot, scope):
    # 即使在同一磁盘工程上重建同内容的 EngineeringSnapshot，也只接受正式入口的答复。
    require(type(snapshot) is EngineeringSnapshot, "UNVERIFIED_SNAPSHOT")
    captured = EngineeringSnapshot.query(snapshot, {"op": "stats"})
    require(captured.get("basis") == "STATIC_EPRJ3_SNAPSHOT", "UNVERIFIED_SNAPSHOT")
    stats = snapshot.query({"op": "stats"})
    require(stats.get("status") == "OK" and stats.get("reason") == "LINKED_COUNTS"
            and stats.get("evidence"), "INVALID_RESULT")
    limits = check_source(stats, scope)
    # 对照正式类的公开接口和宿主实例调用，不能用包装后的返回值提高来源等级。
    require(captured["status"] == "OK" and check_source(captured, scope) == limits, "SOURCE_LIMITS")
    return limits


def check_objects(op, reply, limits):
    """逐项核实本地身份，包含后续被裁剪的行和反查返回的关联对象。"""
    local = limits["mode"] == "LOCAL_ONLY"

    def identity(row, bound=True):
        if local:
            require(row.get("identity") == dict(local="LINKED" if bound else "UNBOUND",
                                                externalSource="UNKNOWN", procurementIdentity="UNKNOWN"),
                    "SOURCE_LIMITS")
        else:
            require("identity" not in row, "SOURCE_LIMITS")

    def part(row):
        identity(row)
        if local:
            require(row["part"] is None and row["details"].keys() <= {"value", "footprintName", "symbol"},
                    "SOURCE_LIMITS")
            value = row["attributes"]["Value"]
            require(row["details"].get("value") == (value.get("effective") or None), "SOURCE_LIMITS")

    data = reply["data"]
    if reply["status"] == "NOT_FOUND" or op == "stats":
        return
    if reply["status"] == "INSUFFICIENT_EVIDENCE" and reply["reason"] == "NO_UID":
        identity(data["object"], False)
    elif reply["status"] != "OK":
        return  # 非 NO_UID 的缺证或冲突仍由事实卡的状态白名单拒绝。
    elif op == "unbound":
        for item in data:
            identity(item["object"], False)
    elif op == "neighbors":
        identity(data)
        for peer in data["peers"]:
            identity(peer)
        for route in data["via"].values():
            for key in ("source", "others"):
                for end in route[key]:
                    identity(end)
        for end in data["omittedUnnamedPins"]:
            identity(end)
    elif op == "part" or reply["reason"] == "PCB_COMPONENT":
        part(data)
        for end in data["connections"]:
            identity(end)
    elif op == "reverse":
        part(data["component"])
        identity(data["endpoint"])
    elif op == "pin":
        identity(data)
    elif op in ("net", "connections"):
        for end in data["endpoints"] if op == "net" else data:
            identity(end)


def source_notice(limits):
    if limits["mode"] == "LOCAL_ONLY":
        origin = "仅限本地工程关系，外部器件库来源未知，已隐藏型号和料号。"
    elif limits["externalSource"] == "UNKNOWN":
        origin = "当前对象的外部来源未知。"
    else:
        origin = "严格模式仅核对库来源声明，型号和料号仅为工程记录。"
    return (origin + "未核实实际采购物料、库存、替代兼容性或电气性能。"
            "不能据此批准采购、物料清单（BOM）、换料、PCB 同步或工程写入。")
