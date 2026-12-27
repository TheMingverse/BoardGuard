"""把正式查询结果组织为可滚动、可复制的中文段落。每段由样式名和文字组成。"""

import re

SIDES = {"schematic": "原理图", "pcb": "PCB"}
METRICS = (
    ("pcbCount", "PCB 对象"), ("linked", "已关联器件"), ("pins", "原理图引脚"),
    ("pads", "实体焊盘"), ("namedNets", "有名称网络"),
)
INTRO = [
    ("title", "查看本地已保存的工程"),
    ("body", "选择本地文件夹工程中的 .eprj3 索引，再点击「读取工程」。也可以直接使用主窗口已选的工程。"),
    ("head", "读取前"),
    ("body", "请先保存。支持单板、单页、单 PCB。读取时会用本机嘉立创专业版打开隔离副本。"),
    ("head", "读取后"),
    ("body", "输入器件位号查型号、引脚、焊盘和相邻器件，或按网络全名查连接端点。查询只使用本地快照。"),
    ("hint", "也可以打开「AI 工程问答」。仅在确认发送后才调用模型，可能产生费用。"),
]


def _notice(view):
    limits = view.limitations
    if limits["mode"] == "LOCAL_ONLY":
        basis = ("已核实本地工程中配对器件的连接关系。" if limits["localIdentity"] == "VERIFIED_LINKS"
                 else "仅按所给快照核对本地关系。")
        return (basis + "外部器件库来源未知，采购身份未核实，已隐藏料号和型号。"
                "仅可查本地器件、标称值、引脚、焊盘及网络关系，不能用于采购、批准物料清单、换料或同步 PCB。")
    return "只读查询。型号和料号仅为工程记录，未核实实际采购物料，不能据此批准采购或改版。"


def summary(view):
    c = view.counts
    u = c["unbound"]
    return [
        ("title", view.names["工程"]),
        ("body", "     ·     ".join(f"{k}  {v}" for k, v in view.names.items() if k != "工程")),
        ("hint", _notice(view)),
        ("head", "需要留意"),
        ("body", f"未关联对象    原理图 {u['schematic']} 个，PCB {u['pcb']} 个。可在「未关联对象」查看原因。\n"
                 f"空网名    已关联器件中有 {c['emptyNetPads']} 个焊盘没有网络名。空名不会合并为同一网络。"),
        ("hint", "未关联或空网名不一定是故障。这里只核对工程关系，不能据此判断电路功能或电气性能。"),
        ("head", "这些数量怎么算"),
        ("body", f"PCB 对象只计器件类对象，含未关联项。原理图有 {c['schRaw']} 个器件类图元，两者都不能当采购数量。\n"
                 "已关联器件指两张图中身份一致的器件。引脚、焊盘、网络只统计这些器件。"
                 "一个引脚可对应多个焊盘，同名网络只计一次。"),
    ]


def _known(value):
    if value is None:
        return "未知"
    return value or "空值"


def _object_line(item):
    obj = item["object"]
    side = item["side"]
    label, children = ("引脚", obj["pins"]) if side == "schematic" else ("焊盘", obj["pads"])
    count = "未知" if children is None else str(len(children))
    reason = "缺少唯一标识（UID）" if item["reason"] == "NO_UID" else f"无法核实身份（{item['reason']}）"
    return (f"{SIDES[side]}    位号 {_known(obj['ref'])}    对象 {obj['id']}    "
            f"{label} {count}    ·    {reason}")


def unbound(view):
    return [
        ("title", f"未关联对象  ·  {len(view.unbound)} 个"),
        ("hint", _notice(view)),
        ("hint", "缺少跨图唯一标识时，无法确认哪两个对象属于同一器件。未知表示没有读数，不能按零计算。"),
        ("body", "\n".join(map(_object_line, view.unbound)) or "这份快照没有未关联对象。"),
    ]


def _refs(values):
    return "  /  ".join(values)


def sources(view):
    scope = view.snapshot.scope
    lines = [
        ("title", "本地已保存版本  ·  静态快照"),
        ("hint", _notice(view)),
        ("body", f"工程索引    {view.snapshot.index}\n采集完成    {view.captured_at.isoformat(timespec='seconds')}\n"
                 f"快照标识    {scope['snapshot']}\n本地归档    {view.snapshot.archive}"),
        ("hint", "依据工程文件、嘉立创原生网表和 PCB 焊盘记录。仅含本次采集时已保存的内容。"
                 "查询前会复核磁盘文件，未保存的编辑无法检测。副本和证据可能含完整设计，请妥善保管。"),
        ("head", "来源文件与对象位置"),
        ("body", _refs(view.evidence)),
    ]
    if view.unbound:
        lines.append(("hint", "\n".join(
            f"{SIDES[i['side']]}  {i['object']['id']}    {_refs(i['object']['evidence'])}" for i in view.unbound
        )))
    return lines


def _natural(value):
    # 数字段先比较有效位数，再按字典序，保留原脚号（包括前导零）。
    return [(len(s.lstrip("0")), s.lstrip("0")) if s.isdecimal() else (-1, s)
            for s in re.split(r"([0-9]+)", value)]


def _endpoint(e):
    pads = "、".join(p["padId"] for p in e["pads"])
    net = e["net"] or "（空网名）"
    return f"{e['ref']}  ·  {e['number']} 脚  {_known(e['pinName'])}     →     {net}      |      焊盘  {pads}"


def _evidence(ends):
    lines = []
    seen = set()
    for e in ends:
        if e["ref"] not in seen:
            seen.add(e["ref"])
            lines.append(f"{e['ref']}    原理图  {_refs(e['evidence']['schematic'])}\n"
                         f"{e['ref']}    PCB  {_refs(e['evidence']['pcb'])}")
        lines.append(f"{e['ref']}  ·  {e['number']} 脚    {_refs(e['evidence']['pin'])}")
        for pad in e["pads"]:
            lines.append(f"焊盘 {pad['padId']}    {_refs(pad['evidence'])}")
    return "\n".join(lines)


def _local_attributes(part):
    value = part["attributes"]["Value"]
    stock = part["attributes"]["Supplier Part"]
    mark = _known(value.get("effective"))
    if value["state"] == "OVERRIDE_CONFIRMED":
        default = _known(value["observations"]["default"]["raw"])
        mark += f"（实例覆盖库默认值 {default}，PCB 与网表一致）"
    elif value["state"] == "DEFAULT_MATCHES_NETLIST":
        mark += "（实例未填写，网表与库默认值一致）"
    elif value["state"] == "EXPLICIT_NO_DEFAULT":
        mark += "（实例、PCB 与网表一致，库无默认值）"
    stock_note = {
        "EXPLICIT_EMPTY": "实例明确清空，未补回库默认值",
        "ABSENT": "实例、库和网表均未提供",
        "DEFAULT_MATCHES_NETLIST": "实例未填写，网表与库默认值一致",
        "EXPLICIT_MATCH": "实例与库记录一致，未核实采购身份",
    }[stock["state"]]
    return (f"标称值  {mark}      封装  {part['details']['footprintName']}\n"
            f"供应商料号  未知（{stock_note}）")


def _attributes(part):
    d = part["details"]
    lines = [
        f"型号（制造商）  {_known(d.get('manufacturerPart'))}      供应商料号  {_known(part['part'])}"
        f"      封装  {_known(d.get('footprintName'))}",
    ]
    fields = (("deviceName", "器件名"), ("partName", "物料名"), ("value", "标称值"),
              ("manufacturer", "制造商"), ("supplier", "供应商"))
    extra = "      ".join(f"{label}  {d[key]}" for key, label in fields if key in d)
    if extra:
        lines.append(extra)
    return "\n".join(lines)


def lookup_text(view, path, op, key):
    """在工作线程准备长列表，保持每个引脚的全部实体焊盘。"""
    rows, sources = _lookup(view, path, op, key)
    rows.insert(1, ("hint", _notice(view)))
    return rows, sources


def _lookup(view, path, op, key):
    reply, near = view.lookup(path, op, key)
    data = reply["data"]
    label = "位号" if op == "part" else "网络"
    if reply["status"] == "NOT_FOUND":
        return [("title", f"未找到{label}  ·  {key}"),
                ("body", "请核对工程与大小写。网络查询仅覆盖已关联器件上有名称的网络。")], []
    if reply["status"] != "OK":
        reason = (_object_line(data) if reply["reason"] == "NO_UID" else
                  f"无法确认此对象的工程关系（{reply['reason']}）。")
        return [("warn", f"证据不足  ·  {key}"), ("body", reason),
                ("hint", "未关联对象不参与跨图统计。请查看「未关联对象」和「数据来源」。")], []

    detail = []
    if op == "part":
        ends = data["connections"]
        peers = near["peers"]
        peer_text = "\n".join(f"{p['ref']}    共同网络  {'、'.join(p['sharedNets'])}" for p in peers)
        attrs = _local_attributes(data) if view.limitations["mode"] == "LOCAL_ONLY" else _attributes(data)
        rows = [("title", f"{key}  ·  {len(ends)} 个引脚  /  {sum(len(e['pads']) for e in ends)} 个焊盘"),
                ("body", attrs),
                ("head", f"直接相连的其他器件  ·  {len(peers)} 个"),
                ("body", peer_text or "在有名称的网络中未找到其他已关联器件。")]
        detail.append(("body", f"器件标识  {data['device']}    封装标识  {data['footprint']}    UID  {data['uid']}"))
    else:
        ends = data["endpoints"]
        rows = [("title", f"{key}  ·  {data['pinCount']} 个引脚  /  {data['padCount']} 个焊盘")]
    ends = sorted(ends, key=lambda e: (_natural(e["ref"]), e["ref"], _natural(e["number"])))
    rows.extend([("head", "连接端点  ·  位号、脚号和脚名  →  网络  |  实体焊盘标识"),
                 ("body", "\n".join(map(_endpoint, ends))),
                 ("hint", "仅按有名称的网络判断直接连接，不含空网名和未关联对象。各端点的记录位置见「数据来源」。")])
    detail.append(("hint", _evidence(ends)))
    if near and near["peers"]:
        others = [e for route in near["via"].values() for e in route["others"]]
        detail.extend([("head", "共同网络上的其他端点"),
                       ("body", "\n".join(map(_endpoint, others))),
                       ("hint", _evidence(others))])
    return rows, [("head", f"{label} {key} 的查询依据"), *detail]
