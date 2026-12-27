"""模型选取证据、字段、解释及次序。准确的数值和中文事实句均由宿主重建。"""

from dataclasses import dataclass
import re

from ._protocol import Stop, encode, parse_object, require


@dataclass(frozen=True)
class Point:
    id: str
    field: str
    value: str | int | bool | None
    explanation: str


@dataclass(frozen=True)
class Answer:
    status: str
    reason: str
    text: str
    points: tuple[Point, ...] = ()


def _point(item, cards):
    require(type(item) is dict and item.keys() == {"id", "tool", "field", "value", "explanation"},
            "INVALID_ANSWER")
    key, name, value = item["id"], item["field"], item["value"]
    require(type(key) is str and key in cards, "INVALID_CITATION")
    card = cards[key]
    require(item["tool"] == card.tool and type(name) is str and name in card.facts,
            "INVALID_CITATION")
    actual = card.facts[name]
    require(type(value) is type(actual) and value == actual, "CONTRADICTION")
    # 任意自由文本即使带真实编号也可能编造别的结论。仅接受模型从该卡选出的说明。
    require(item["explanation"] in card.notes, "UNSUPPORTED_EXPLANATION")
    return Point(key, name, actual, item["explanation"])


def _show(value):
    return "未知或已隐藏" if value is None else encode(value)


def _describe(card):
    q, f = card.query, card.facts
    ref = _show(q.get("ref", f.get("ref")))
    if card.status == "NOT_FOUND":
        subject = _show(q["name"]) if "name" in q else ref
        if "number" in q:
            subject += " 的脚 " + _show(q["number"])
        text = f"关联范围内未找到 {subject}"
    elif card.status != "OK":
        text = f"{ref} 未绑定，无法确认跨图关系"
    elif card.tool == "stats":
        text = (f"原理图 {f['schRaw']} 个对象，PCB {f['pcbCount']} 个对象，已关联 {f['linked']} 对。"
                f"已关联部分有 {f['pins']} 个逻辑脚、{f['pads']} 个焊盘、{f['namedNets']} 个有名网络。"
                f"空网名焊盘 {f['emptyNetPads']} 个，未绑定原理图对象 {f['schUnbound']} 个、"
                f"PCB 对象 {f['pcbUnbound']} 个")
    elif card.tool == "part" or card.reason == "PCB_COMPONENT":
        labels = {"deviceName": "器件名", "manufacturerPart": "型号", "part": "采购料号",
                  "value": "标注值", "footprintName": "封装"}
        fields = [label + " " + _show(f[k]) for k, label in labels.items() if k in f]
        text = f"{ref} 有 {f['pinCount']} 个逻辑脚，" + "，".join(fields)
    elif card.tool == "pin" or card.reason == "PCB_PAD":
        net = "网名为空" if f["net"] == "" else "网名为 " + _show(f["net"])
        text = f"{ref} 的脚 {_show(f['number'])} {net}，对应 {f['padCount']} 个实体焊盘"
    elif card.tool == "net":
        text = f"网络 {_show(q['name'])} 有 {f['pinCount']} 个逻辑脚、{f['padCount']} 个实体焊盘"
    elif card.tool == "neighbors":
        text = f"与 {ref} 直接共用有名网络的器件有 {f['peerCount']} 个"
    elif card.tool == "connections":
        text = f"{ref} 有 {f['pinCount']} 个逻辑脚，其中 {f['unnamedPins']} 个网名为空"
    else:
        text = f"有 {f['unboundCount']} 个未绑定对象"

    if card.total:
        text += f"。以下展示 {card.shown}/{card.total} 项"
    if card.truncated:
        text += "。部分数据已省略，不能当作完整清单"
    lines = [f"[{card.id}] {text}。"]
    for row in card.rows:
        if card.tool == "neighbors":
            names = "、".join(map(_show, row["sharedNets"]))
            lines.append(f"  {_show(row['ref'])} 共用 {row['sharedNetCount']} 个网络，显示 {names}")
        elif card.tool == "unbound":
            side = "原理图" if row["side"] == "schematic" else "PCB"
            lines.append(f"  {side}  {_show(row['ref'])}")
        else:
            subject = _show(row["ref"]) if card.tool == "net" else ref
            net = "" if card.tool == "net" else "，网名 " + _show(row["net"])
            lines.append(f"  {subject} 脚 {_show(row['number'])}{net}，{row['padCount']} 个焊盘")
    return "\n".join(lines)


_DESIGNATOR = r"(?<![A-Za-z0-9_])[A-Za-z]+\d+[A-Za-z]?(?![A-Za-z0-9_])"
_PIN = re.compile(rf"({_DESIGNATOR})\s*(?:的|[.·])?\s*(?:第|引脚|脚号|pin\s+)?\s*"
                  r"([a-zA-Z0-9]+)\s*(?:号?引?脚|号管脚)", re.I)


_PIN_PREFIX = re.compile(rf"({_DESIGNATOR})\s*(?:的?\s*(?:引脚|脚号|pin\b)|[.·])\s*([a-zA-Z0-9]+)", re.I)
_NAMED_NET = re.compile(r"(?<![A-Za-z0-9_])([A-Z][A-Z0-9_+-]*)\s*(?:网络|网的|网上)")


def _coverage_gap(question, selected):
    """只判断明显缺证，不从自然语言构造查询。允许不同操作证明同一端点。"""
    if re.search(r"导通|铜通|断路|悬空|短路|电气|信号方向|正常工作|未保存|实时状态", question):
        return "NOT_PROVABLE_FROM_SNAPSHOT"
    observed, endpoints, networks = set(), set(), set()
    part_fields = []
    for card in selected:
        query, facts = card.query, card.facts
        if card.tool == "part" or card.reason == "PCB_COMPONENT":
            part_fields.append(facts)
        for row in (query, facts, *card.rows):
            observed.update(row.get(k) for k in ("ref", "name", "number", "net", "part", "manufacturerPart"))
            observed.update(row.get("sharedNets", ()))
            networks.update(row.get("sharedNets", ()))
            networks.update([row.get("name"), row.get("net")])
            if "number" in row:
                endpoints.add((row.get("ref", query.get("ref")), row["number"]))
    if set(re.findall(_DESIGNATOR, question)) - observed:
        return "TARGET_NOT_COVERED"
    if (set(_PIN.findall(question)) | set(_PIN_PREFIX.findall(question))) - endpoints:
        return "PIN_NOT_COVERED"
    count_only = all(c.tool == "stats" for c in selected) and re.search(r"多少|几个|统计|总数", question)
    if not count_only and re.search(r"网络|网名|接到|连到|接哪|共网|相邻", question):
        if not any(c.tool in {"net", "neighbors", "connections", "pin"}
                   or c.reason == "PCB_PAD" for c in selected):
            return "CONNECTIONS_NOT_COVERED"
    if set(_NAMED_NET.findall(question)) - networks and not _PIN.search(question):
        return "NET_NOT_COVERED"
    for label, key in (("料号", "part"), ("封装", "footprintName"), ("标注值", "value"),
                       ("型号", "manufacturerPart")):
        if label in question and (not part_fields or any(not row.get(key) for row in part_fields)):
            return "ATTRIBUTE_NOT_COVERED"
    return None


def answer(question, raw, cards):
    if not cards:
        raise Stop("NO_EVIDENCE")
    obj = parse_object(raw, 4096, "INVALID_ANSWER")
    if obj.keys() == {"insufficient"} and obj["insufficient"] is True:
        raise Stop("MODEL_INSUFFICIENT")
    require(obj.keys() == {"points"} and type(obj["points"]) is list
            and 0 < len(obj["points"]) <= len(cards), "INVALID_ANSWER")
    points = tuple(_point(p, cards) for p in obj["points"])
    selected = [cards[p.id] for p in points]
    require(len(set(p.id for p in points)) == len(points), "INVALID_CITATION")
    text = "\n".join(map(_describe, selected))
    if any(c.status != "OK" for c in selected):
        return Answer("INSUFFICIENT_EVIDENCE", "UNRESOLVED_OBJECT", text, points)
    gap = _coverage_gap(question, selected)
    if gap:
        return Answer("INSUFFICIENT_EVIDENCE", gap, "以下查询不足以回答原问题。\n" + text)
    if any(c.truncated for c in selected):
        return Answer("PARTIAL", "TRUNCATED", text, points)
    if any(p.value is None for p in points):
        return Answer("INSUFFICIENT_EVIDENCE", "UNKNOWN_VALUE", text, points)
    return Answer("COMPLETED", "QUERIES_RETURNED", text, points)
