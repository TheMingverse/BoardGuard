"""从源文档还原有效记录，独立取得器件、符号引脚、封装焊盘和落盘网络清单。"""
from collections import defaultdict
from dataclasses import dataclass

from ._checks import canonical, decode, digest, require, text


@dataclass(frozen=True)
class Record:
    ticket: int
    body: dict | None
    location: str


def documents(path, name):
    docs = {}
    current = None
    lines = path.read_text("utf-8-sig").split("\n")
    for number, line in enumerate(lines, 1):
        loc = f"project/{name}#L{number}"
        if number == len(lines) and not line:
            break
        require(line.endswith("|") or number == len(lines), "TRUNCATED_RECORD", loc)
        header, payload = line.removesuffix("|").split("||", 1)
        head = decode(header)
        kind = head["type"]
        body = decode(payload) if payload else None
        require(text(kind) and (not payload or type(body) is dict), "INVALID_RECORD", loc)
        if kind == "DOCHEAD":
            key = body["docType"], body["uuid"]
            require(all(map(text, key)) and key not in docs, "DOCUMENT_IDENTITY", loc)
            current = docs[key] = {}
            versions = {}
            continue
        key = kind, head["id"]
        ticket = head["ticket"]
        require(current is not None and text(key[1]) and type(ticket) is int and ticket >= 0,
                "INVALID_VERSION", loc)
        previous = versions.get((key, ticket))
        if previous is not None:
            require(canonical(previous.body) == canonical(body), "VERSION_CONFLICT", loc)
        require(previous is None, "DUPLICATE_RECORD", loc)
        row = versions[key, ticket] = Record(ticket, body, loc)
        if key not in current or current[key].ticket < ticket:
            current[key] = row
    return docs


def live(records, kind):
    return {oid: row for (t, oid), row in records.items() if t == kind and row.body is not None}


def metadata(records):
    require(live(records, "META").keys() == {"META"}, "DOCUMENT_META")
    return records["META", "META"]


def attributes(records, objects, identity_keys):
    values = defaultdict(dict)
    for row in live(records, "ATTR").values():
        owner, key = row.body["parentId"], row.body["key"]
        if owner not in objects:
            require(key not in identity_keys, "ORPHAN_ATTRIBUTE", row.location)
            continue
        require(text(key) and key not in values[owner], "DUPLICATE_ATTRIBUTE", row.location)
        values[owner][key] = row.body["value"]
    for oid, row in objects.items():
        for key, value in row.body.get("attrs", {}).items():
            require(text(key), "ATTRIBUTE_NAME", row.location)
            # PCB 可能同时在显示文字和内联 attrs 中保留相同的 Name。
            if key in values[oid]:
                require(key == "Name" and value == values[oid][key], "DUPLICATE_ATTRIBUTE", row.location)
            values[oid][key] = value
    return dict(values)


def _pin_definitions(records):
    pins = live(records, "PIN")
    props = attributes(records, pins, {"Pin Number", "Pin Name"})
    return {oid: (props[oid]["Pin Number"], props[oid].get("Pin Name"), row)
            for oid, row in pins.items()}


def _pad_nets(records, objects):
    nets = defaultdict(dict)
    for raw, row in live(records, "PAD_NET").items():
        key = decode(raw)
        require(type(key) is list and len(key) == 4 and all(map(text, key)), "PAD_KEY", row.location)
        tag, parent, number, local = key
        require(tag == "PAD_NET" and parent in objects and local not in nets[parent],
                "PAD_PARENT_OR_DUPLICATE", row.location)
        nets[parent][local] = (number, row.body["padNet"], row.location)
    return dict(nets)


@dataclass
class Catalog:
    components: dict
    props: dict
    retired: dict
    devices: dict
    symbols: dict
    footprints: dict
    nets: dict
    definitions: dict
    attr_sites: dict
    net_names: set


def _catalog(records, docs):
    objects = live(records, "COMPONENT")
    require(objects, "NO_COMPONENTS")
    props = attributes(records, objects, {
        "Unique ID", "Designator", "Device", "DeviceName", "Symbol", "Footprint", "FootprintName",
        "Supplier Part", "Value", "Manufacturer", "Manufacturer Part", "LCSC Part Name",
        "Supplier", "Description", "Add into BOM", "Convert to PCB",
    })
    sites = {oid: {} for oid in objects}
    for row in live(records, "ATTR").values():
        oid = row.body["parentId"]
        if oid in sites:
            sites[oid][row.body["key"]] = row.location
    net_names = set()
    for key, row in live(records, "NET").items():
        pair = decode(key)
        require(type(pair) is list and len(pair) == 2 and pair[0] == "NET"
                and (pair[1] == "" or text(pair[1])) and pair[1] not in net_names,
                "NET_RECORD", row.location)
        net_names.add(pair[1])
    retired = {oid: row.location for (kind, oid), row in records.items()
               if kind == "COMPONENT" and row.body is None}
    devices, symbols, footprints, definitions = {}, {}, {}, {}
    for (kind, uid), doc in docs.items():
        if kind not in ("DEVICE", "SYMBOL", "FOOTPRINT"):
            continue
        # 跨图比对全部生效记录。行号、记录顺序和历史票号不参与定义内容比较。
        signature = digest([(t, k, r.body) for (t, k), r in sorted(doc.items()) if r.body is not None])
        meta = metadata(doc)
        definitions[kind, uid] = (meta, signature, set(live(doc, "PART")))
        if kind == "DEVICE":
            devices[uid] = meta
        elif kind == "SYMBOL":
            symbols[uid] = _pin_definitions(doc)
        elif kind == "FOOTPRINT":
            footprints[uid] = meta, live(doc, "PAD")
    return Catalog(objects, props, retired, devices, symbols, footprints, _pad_nets(records, objects),
                   definitions, sites, net_names - {""})


def read_disk(folder, files):
    result = {}
    for name, (kind, entry) in files.items():
        if kind in ("INDEX", "INTRO"):
            continue
        docs = documents(folder / name, name)
        primary = kind, entry["uuid"]
        extra = {"SYMBOL", "DEVICE", "FOOTPRINT", "BLOB", "FONT"} if kind in ("PCB", "SCH_PAGE") else set()
        require(primary in docs and all(k == primary or k[0] in extra for k in docs),
                "DOCUMENT_SET", name)
        records = docs[primary]
        meta = metadata(records).body
        require(meta["title"] == (entry["name"] if kind == "SCH" else entry["title"])
                and meta.get("source", "") == "", "DOCUMENT_TITLE", name)
        if kind in ("PCB", "SCH"):
            require(meta["board"] == entry["board"], "DOCUMENT_BOARD", name)
        if kind == "SCH_PAGE":
            require(meta["schematic"] == entry["schematic_uuid"], "DOCUMENT_SCHEMATIC", name)
        if kind in ("PCB", "SCH_PAGE"):
            result["pcb" if kind == "PCB" else "schematic"] = _catalog(records, docs)
    return result
