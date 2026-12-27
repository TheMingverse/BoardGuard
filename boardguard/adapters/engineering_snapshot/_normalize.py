"""以磁盘定义作独立清单，逐条核对原生读数。跨图配对及查询交给 EngineeringGraph。"""
from . import _embedded
from ._checks import canonical, decode, digest, indexed, require, text


_DETAILS = {"Manufacturer": "manufacturer", "Manufacturer Part": "manufacturerPart",
            "Supplier": "supplier", "LCSC Part Name": "partName", "Value": "value", "Symbol": "symbol"}


def _netlists(raw):
    first, second = raw["schematic"]["netlist"], raw["schematic"]["repeat"]
    require(text(raw["project"]) and text(raw["session"]) and type(first) is type(second) is str,
            "INCOMPLETE_CAPTURE")
    a, b = decode(first), decode(second)
    require(a["version"] == b["version"] == "2.0.0" and a["projectId"] == b["projectId"] == raw["project"],
            "NETLIST_CONTEXT")
    require(type(a["components"]) is dict and a["components"]
            and canonical(a) == canonical(b), "NETLIST_INCONSISTENT")
    return a["components"], b["components"]


def _library(api, meta, project, pcb):
    source = project if pcb else meta.body["source"].split("|")[-1]
    require(text(source) and api["libraryUuid"] == source, "LIBRARY_SOURCE", meta.location)


def _component(cat, row, pcb, project, wire, where, local):
    oid, ref, uid = row["id"], row["ref"], row["uid"]
    line, props = cat.components[oid], cat.props[oid]
    require(row["type"] == "Component" and ref == props.get("Designator")
            and uid == props.get("Unique ID"), "COMPONENT_IDENTITY", line.location)
    device = row["device"]["uuid"] if pcb else row["device"]
    dev = device["uuid"]
    empty = local and not pcb and uid is None and row["fp"] == {"uuid": ""}
    fp = row["fp"]["uuid"] if row["fp"] is not None and not empty else None
    require(text(dev) and text(device["name"]), "DEVICE_ID", where)
    if props.get("DeviceName") is not None:
        label = decode(props["DeviceName"])
        require(label["uuid"] == dev and label["name"] == device["name"], "DEVICE_LABEL", where)
    require(props["Device"] == dev or (not uid and props["Device"] == "" and props.get("DeviceName")),
            "DEVICE_CONFLICT", where)
    require(not line.body.get("pinSwap"), "UNSUPPORTED_PIN_SWAP", where)
    details = {} if local else dict(deviceName=device["name"])
    obj = dict(id=oid, ref=ref, uid=uid, device=dev, footprint=fp, part=None,
               details=details, evidence=[line.location, where])
    require(dev in cat.devices, "MISSING_DEVICE", where)
    meta = cat.devices[dev]
    if local and not pcb:
        require(row["device"]["libraryUuid"] == "", "LIBRARY_SOURCE", where)
    else:
        _library(row["device"], meta, project, pcb)
    require(meta.body["title"] == device["name"], "DEVICE_NAME", where)
    attrs = meta.body["attributes"]
    if pcb:
        require(device.get("source", "") == "", "PCB_LIBRARY", where)
    elif "Symbol" in props:
        require(props["Symbol"] == attrs["Symbol"], "SYMBOL_CONFLICT", where)
    obj["evidence"].append(meta.location)
    if fp is not None:
        require(fp in cat.footprints, "MISSING_FOOTPRINT", where)
        package, _ = cat.footprints[fp]
        _library(row["fp"], package, project, pcb)
        require(text(fp) and attrs["Footprint"] == fp and package.body["title"] == row["fp"]["name"]
                and (props["Footprint"] == fp or (not pcb and props["Footprint"] is None)),
                "FOOTPRINT", where)
        details["footprintName"] = package.body["title"]
        obj["evidence"].append(package.location)
    else:
        require(not uid and not props.get("Footprint") and not attrs.get("Footprint"),
                "MISSING_FOOTPRINT", where)
    if not uid:
        return obj
    require(text(uid) and text(ref) and text(attrs["Symbol"]), "INCOMPLETE_IDENTITY", where)
    if not pcb:
        require(row["convert"] is True, "NOT_ON_BOARD", where)
        netprops = wire["props"]
        require(netprops["Convert to PCB"] == "yes", "NETLIST_CONVERSION", where)
        for key, value in (("Unique ID", uid), ("Designator", ref), ("Device", dev),
                           ("Footprint", fp), ("Symbol", attrs["Symbol"])):
            require(netprops[key] == value, "NETLIST_IDENTITY", where)
        require(props["Symbol"] == attrs["Symbol"], "SYMBOL_CONFLICT", where)
    if local:
        return obj  # 两侧实例和两次网表的六处观测由关系核心统一判定。
    part = attrs.get("Supplier Part")
    require(part is None or text(part), "INVALID_PART", where)
    obj["part"] = part
    if not pcb:
        obj["evidence"].append("raw.json#schematic/netlist/components/" + _escape(uid))
        require(props["Convert to PCB"] == "yes", "NOT_ON_BOARD", where)
        require(props.get("Supplier Part") == netprops.get("Supplier Part") == part,
                "NETLIST_PART", where)
    for key in (*_DETAILS, "Supplier Part"):
        value = attrs.get(key)
        if key in props:
            require(props[key] == value, "ATTRIBUTE_CONFLICT", where)
        if not pcb and (key in netprops or key in props):
            require(key in netprops and netprops[key] == value, "NETLIST_ATTRIBUTE", where)
        if key in _DETAILS and value not in (None, ""):
            details[_DETAILS[key]] = value
    return obj


def _escape(value):
    return value.replace("~", "~0").replace("/", "~1")


def _pins(cat, obj, row, wire, where):
    if not obj["uid"]:
        require(row["pins"] is None, "UNEXPECTED_PINS", where)
        return None, None
    oid = obj["id"]
    symbol = cat.symbols[obj["details"]["symbol"]]
    expected = {oid + "-" + key: item for key, item in symbol.items()}
    pins = indexed(row["pins"])
    wires = wire["pinInfoMap"]
    require(pins.keys() == expected.keys() and type(wires) is dict
            and indexed(row["pins"], "number").keys() == wires.keys(), "PIN_INVENTORY", where)
    result = []
    for i, pin in enumerate(row["pins"]):
        number, name, source = expected[pin["id"]]
        require(pin["number"] == number and cat.components[oid].body["partId"] == source.body["partId"],
                "SYMBOL_PIN", source.location)
        info = wires[number]
        require(info["number"] == info["props"]["Pin Number"] == number
                and pin["name"] == info["name"] == name == info["props"].get("Pin Name", name),
                "PIN_IDENTITY", source.location)
        pointer = "/components/" + _escape(obj["uid"]) + "/pinInfoMap/" + _escape(number)
        evidence = [source.location, f"{where}/pins/{i}", "raw.json#schematic/netlist" + pointer,
                    "raw.json#schematic/repeat" + pointer]
        result.append(dict(parent=oid, id=pin["id"], number=number, name=name,
                           net=info["net"], evidence=evidence))
    return sorted(expected), result


def _pads(cat, obj, row, where):
    oid = obj["id"]
    layouts = cat.footprints[obj["footprint"]][1] if obj["footprint"] else {}
    nets = cat.nets.get(oid, {})
    if not obj["uid"] and row["pads"] is None and row["padState"] is None:
        require(not nets and not layouts, "MISSING_PADS", where)
        return None, None
    expected = {oid + local: local for local in layouts}
    states = indexed(row["padState"], "primitiveId")
    require(states.keys() == layouts.keys() == nets.keys()
            and indexed(row["pads"]).keys() == expected.keys(), "PAD_INVENTORY", where)
    result = []
    for i, pad in enumerate(row["pads"]):
        local = expected[pad["id"]]
        number, net, loc = nets[local]
        state, source = states[local], layouts[local]
        require(pad["parent"] == oid and pad["number"] == number == state["padNumber"] == source.body["num"]
                and pad["net"] == state["net"] == net, "PAD_CONFLICT", loc)
        result.append(dict(id=pad["id"], parent=oid, number=number, net=net, localId=local,
                           evidence=[f"{where}/pads/{i}", loc, source.location]))
    return sorted(expected), result


def _compare_libraries(disk, components):
    sch, pcb = disk["schematic"], disk["pcb"]
    for dev in {row["device"] for row in components if row["uid"]}:
        first, second = sch.devices[dev].body, pcb.devices[dev].body
        require(first["source"] == second["source"], "DEVICE_SOURCE", dev)
        for key in (*_DETAILS, "Supplier Part", "Footprint"):
            require(first["attributes"].get(key) == second["attributes"].get(key),
                    "DEVICE_ATTRIBUTES", dev)
        fp, sym = (first["attributes"][key] for key in ("Footprint", "Symbol"))
        a, b = sch.footprints[fp], pcb.footprints[fp]
        require(a[0].body["source"] == b[0].body["source"]
                and {k: r.body["num"] for k, r in a[1].items()}
                == {k: r.body["num"] for k, r in b[1].items()}, "FOOTPRINT_DEFINITION", fp)
        if sym in pcb.symbols:
            require({k: item[:2] for k, item in sch.symbols[sym].items()}
                    == {k: item[:2] for k, item in pcb.symbols[sym].items()}, "SYMBOL_DEFINITION", sym)


def normalize(meta, disk, raw, source):
    require(source["meta"] == meta and text(source["capture"])
            and raw.keys() == {"project", "session", "schematic", "pcb"}
            and raw["schematic"].keys() == {"netlist", "repeat", "rows"}, "CAPTURE_CONTEXT")
    wires, repeated = _netlists(raw)
    local = _embedded.local_profile(disk)
    scope = dict(project=raw["project"], **{key: meta[key] for key in ("page", "schematic", "pcb")},
                 board=meta["boardId"])
    scope["snapshot"] = digest([source, scope, raw])
    data = dict(scope=scope, valid=True, sourceMode="LOCAL_ONLY" if local else "STRICT",
                schematic=[], pcb=[], retired=[],
                evidence=["source.json", "calls.json", "raw.json"])
    for side in ("schematic", "pcb"):
        pcb = side == "pcb"
        rows = raw["pcb"] if pcb else raw["schematic"]["rows"]
        cat = disk[side]
        require(indexed(rows).keys() == cat.components.keys(), "COMPONENT_INVENTORY", side)
        uids = [r["uid"] for r in rows if r["uid"]]
        require(all(map(text, uids)) and len(set(uids)) == len(uids), "DUPLICATE_UID", side)
        require(set(uids) == wires.keys(), "NETLIST_INVENTORY", side)
        for key, loc in cat.retired.items():
            data["retired"].append(dict(id=key, scope=scope, side=side, evidence=[loc]))
        for i, row in enumerate(rows):
            where = f"raw.json#pcb/{i}" if pcb else f"raw.json#schematic/rows/{i}"
            wire = wires.get(row["uid"])
            obj = _component(cat, row, pcb, raw["project"], wire, where, local)
            if local:
                _embedded.bind(disk, row, pcb, obj, wire, repeated.get(row["uid"]), where)
            if pcb:
                expected, children = _pads(cat, obj, row, where)
            else:
                expected, children = _pins(cat, obj, row, wire, where)
            for child in children or []:
                child["scope"] = scope
            obj.update(scope=scope, expected=expected)
            obj["pads" if pcb else "pins"] = children
            data[side].append(obj)
    if local:
        names = {pad["net"] for obj in data["pcb"] for pad in obj["pads"] or [] if pad["net"]}
        require(names == disk["pcb"].net_names, "NET_INVENTORY")
    _compare_libraries(disk, data["schematic"])
    return data
