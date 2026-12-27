"""仅处理能由本地证据完整解释的单段器件来源。严格来源冲突不尝试降级。"""
import re

from boardguard.core.engineering_graph._local import ATTRIBUTES, OPAQUE_SOURCE

from ._checks import decode, require, text


_PAIRED = re.compile(r"[0-9a-f]{32}\|[0-9a-f]{32}")


def local_profile(disk):
    """来源形态只决定检查路径。不能用捕获中某个空库号放宽整板的检查。"""
    devices = [r.body["source"] for cat in disk.values() for r in cat.devices.values()]
    if not any(OPAQUE_SOURCE.fullmatch(s) for s in devices):
        return False
    require(all(OPAQUE_SOURCE.fullmatch(s) for s in devices), "MIXED_SOURCE_PROFILE")
    by_id, by_source, signatures, namespaces = {}, {}, {}, set()
    for cat in disk.values():
        for (kind, uid), (meta, signature, parts) in cat.definitions.items():
            src = meta.body["source"]
            require(text(meta.body["title"]) and by_id.setdefault(uid, kind) == kind,
                    "DEFINITION_IDENTITY", meta.location)
            require(by_source.setdefault((kind, src), uid) == uid, "DUPLICATE_SOURCE", meta.location)
            require(signatures.setdefault((kind, uid), signature) == signature,
                    kind + "_DEFINITION_CONFLICT", meta.location)
            if kind == "DEVICE":
                require(src != uid, "SELF_SOURCE", meta.location)
            else:
                require(_PAIRED.fullmatch(src), "SOURCE_SHAPE", meta.location)
                namespaces.add(src.split("|")[1])
            if kind == "SYMBOL":
                require(len(parts) == 1 and all(pin.body["partId"] in parts
                                               for _, _, pin in cat.symbols[uid].values()),
                        "SYMBOL_PARTS", meta.location)
    require(len(namespaces) == 1, "MIXED_SOURCE_PROFILE")
    return True


def _label(props, key, uid, title, where):
    if props.get(key) is not None:
        obj = decode(props[key])
        require(obj.keys() <= {"uuid", "name", "source"} and obj["uuid"] == uid
                and obj["name"] == title and obj.get("source", "") == "", "LABEL_CONFLICT", where)


def _read(props, key, where):
    # 无 raw 表示缺键。null、空串、空白和非空原文均原样进入属性核对。
    return dict(at=where, raw=props[key]) if key in props else dict(at=where)


def _observations(cat, obj, pcb, wire, repeat, where):
    oid = obj["id"]
    meta = cat.devices[obj["device"]]
    records = {}
    if not pcb:
        require(wire["altLibs"] == dict(devices=[], footprints=[]), "ALT_LIBS", where)
        require(not {"libraryUuid", "Library UUID", "source"}.intersection(wire["props"]),
                "EXTRA_SOURCE", where)
        require(wire["props"]["DeviceName"] == meta.body["title"]
                and wire["props"]["FootprintName"] == obj["details"]["footprintName"],
                "NETLIST_IDENTITY", where)
        pointer = obj["uid"].replace("~", "~0").replace("/", "~1")
        net_at = "raw.json#schematic/netlist/components/" + pointer
        repeat_at = "raw.json#schematic/repeat/components/" + pointer
        obj["evidence"].extend([net_at, repeat_at])
    for key in ATTRIBUTES:
        site = cat.attr_sites[oid].get(key, cat.components[oid].location)
        instance = _read(cat.props[oid], key, site)
        default = _read(meta.body["attributes"], key, meta.location)
        if pcb:
            records[key] = dict(pcb=instance, pcbDefault=default)
        else:
            records[key] = dict(instance=instance, default=default,
                                netlist=_read(wire["props"], key, net_at),
                                repeat=_read(repeat["props"], key, repeat_at))
    return records


def bind(disk, row, pcb, obj, wire, repeat, where):
    cat, other = (disk["pcb"], disk["schematic"]) if pcb else (disk["schematic"], disk["pcb"])
    oid, dev, fp = obj["id"], obj["device"], obj["footprint"]
    line, props, meta = cat.components[oid], cat.props[oid], cat.devices[dev]
    attrs = meta.body["attributes"]
    require(all(not {"libraryUuid", "Library UUID"}.intersection(r)
                for r in (props, line.body, meta.body, attrs))
            and all("source" not in r for r in (line.body, props, attrs)), "AMBIGUOUS_LIBRARY", where)
    require(all(k not in props or decode(props[k]) == [] for k in ("Devices", "Footprints", "Symbols")),
            "ALTERNATE_BINDING", where)
    require(props["Device"] == dev and line.body.get("pinSwap", False) is False, "DEVICE_BINDING", where)
    native = row["device"]
    require(not {"source", "libraryUuid", "Library UUID"}.intersection(row), "AMBIGUOUS_LIBRARY", where)
    if pcb:
        require(native.keys() == {"libraryUuid", "uuid"}
                and native["uuid"].keys() == {"uuid", "name", "source"}, "PCB_LIBRARY", where)
    else:
        require(native.keys() == {"uuid", "name", "libraryUuid"},
                "LIBRARY_SOURCE", where)
    _label(props, "DeviceName", dev, meta.body["title"], where)
    sym = attrs["Symbol"]
    require(("SYMBOL", sym) in cat.definitions, "MISSING_SYMBOL", where)
    symbol, _, parts = cat.definitions["SYMBOL", sym]
    require(props.get("Symbol", sym if pcb else None) == sym
            and (pcb or line.body["partId"] in parts), "SYMBOL_CONFLICT", where)
    _label(attrs, "SymbolName", sym, symbol.body["title"], where)
    if fp is not None:
        require(row["fp"].keys() == {"uuid", "libraryUuid", "name"}, "FOOTPRINT", where)
    for fields in (props, attrs):
        _label(fields, "FootprintName", fp or "", obj["details"].get("footprintName", ""), where)

    if obj["uid"]:
        for kind, uid in (("DEVICE", dev), ("SYMBOL", sym), ("FOOTPRINT", fp)):
            require((kind, uid) in other.definitions, "INCOMPLETE_" + kind, where)
        observations = _observations(cat, obj, pcb, wire, repeat, where)
    else:
        require(dev not in other.devices, "UNBOUND_AMBIGUOUS", where)
        if pcb:
            require(obj["uid"] == "" and text(obj["ref"]) and fp and not cat.footprints[fp][1]
                    and not cat.symbols[sym] and row["pads"] is row["padState"] is None,
                    "UNBOUND_PCB", where)
        else:
            require(obj["uid"] is obj["ref"] is None and type(row["convert"]) is bool
                    and row["pins"] is None and row["fp"] == {"uuid": ""} and attrs["Footprint"] == ""
                    and not {"Unique ID", "Designator", "Footprint", "Convert to PCB"}.intersection(props)
                    and "Convert to PCB" not in attrs, "UNBOUND_AMBIGUOUS", where)
        observations = {}
    obj["details"]["symbol"] = sym
    obj["evidence"].append(symbol.location)
    obj["local"] = dict(deviceSource=meta.body["source"], libraryUuid=native["libraryUuid"],
                        observations=observations)
