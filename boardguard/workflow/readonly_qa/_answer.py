"""模型选择本次证据及次序。本地核对问题、生成事实，旧格式逐字段严格校验。"""

from dataclasses import dataclass

from ._coverage import assess
from ._protocol import Stop, encode, parse_object, require


@dataclass(frozen=True)
class Point:
    id: str
    field: str | None  # 仅引用整卡时不声称模型选择了某一字段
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


def _references(obj, cards):
    if obj.keys() == {"insufficient"} and obj["insufficient"] is True:
        raise Stop("MODEL_INSUFFICIENT")
    if obj.keys() == {"cite"}:
        ids = obj["cite"]
        require(type(ids) is list and 0 < len(ids) <= len(cards), "INVALID_ANSWER")
        require(all(type(k) is str and k in cards and cards[k].id == k for k in ids), "INVALID_CITATION")
        points = tuple(Point(k, None, None, "（本地说明）" + cards[k].notes[0]) for k in ids)
    else:
        # 旧协议不能降格为只取 id。即使该卡后来不展示，也必须先核对全部声明。
        require(obj.keys() == {"points"} and type(obj["points"]) is list
                and 0 < len(obj["points"]) <= len(cards), "INVALID_ANSWER")
        points = tuple(_point(p, cards) for p in obj["points"])
    require(len({p.id for p in points}) == len(points), "INVALID_CITATION")
    return points


def _show(value):
    return "未知或已隐藏" if value is None else encode(value)


def _ground(ref, number, net, needs):
    if not any(n.kind == "ground" and (n.subject, n.detail) == (ref, number) for n in needs):
        return ""
    if not net:
        return ""
    comparison = "为 GND" if net == "GND" else "并非 GND"
    return f"。该脚的设计网名{comparison}。网名不能证明实际接地或电气导通"


def _describe(card, needs, *, focus):
    q, f = card.query, card.facts
    ref = _show(q.get("ref", f.get("ref")))
    if card.status == "NOT_FOUND":
        subject = _show(q["name"]) if "name" in q else ref
        if "number" in q:
            subject += " 的脚 " + _show(q["number"])
        text = f"关联范围内未找到 {subject}"
    elif card.status != "OK":
        side = "PCB" if f["side"] == "pcb" else "原理图"
        text = f"{side} 上的 {ref} 未绑定，缺少跨图唯一标识，无法可靠关联原理图与 PCB 上的器件"
    elif card.tool == "stats":
        text = (f"原理图 {f['schRaw']} 个对象，PCB {f['pcbCount']} 个对象，已关联 {f['linked']} 对。"
                f"已关联部分有 {f['pins']} 个逻辑脚、{f['pads']} 个焊盘、{f['namedNets']} 个有名网络。"
                f"空网名焊盘 {f['emptyNetPads']} 个，未绑定原理图对象 {f['schUnbound']} 个、"
                f"PCB 对象 {f['pcbUnbound']} 个")
    elif card.tool == "part" or card.reason == "PCB_COMPONENT":
        labels = {"deviceName": "器件名", "manufacturerPart": "型号", "part": "工程记录料号",
                  "value": "标注值", "footprintName": "封装"}
        if card.limitations["mode"] == "LOCAL_ONLY":
            del labels["part"]
        if (any(n.kind == "peer" and n.detail == f["ref"] for n in needs)
                and not any(n.subject == f["ref"] and n.kind in ("part", "lookup", "attribute") for n in needs)):
            labels = {}  # 仅证明目标器件身份，不附带型号、料号等无关属性。
        if focus:
            wanted = {n.detail for n in needs if n.kind == "attribute" and n.subject == f["ref"]}
            if wanted & {"resistance", "capacitance", "inductance"}:
                wanted.add("value")
            if wanted:
                labels = {k: v for k, v in labels.items() if k in wanted}
        fields = [label + " " + _show(f[k]) for k, label in labels.items() if k in f]
        text = "，".join([f"{ref} 有 {f['pinCount']} 个逻辑脚", *fields])
        if any(n.kind == "mapping" and n.subject == f["ref"] for n in needs):
            text = f"原理图与 PCB 已关联到同一位号 {ref}。" + text
    elif card.tool == "pin" or card.reason == "PCB_PAD":
        net = "网名为空" if f["net"] == "" else "网名为 " + _show(f["net"])
        text = f"{ref} 的脚 {_show(f['number'])} {net}，对应 {f['padCount']} 个实体焊盘"
        text += _ground(f["ref"], f["number"], f["net"], needs)
    elif card.tool == "net":
        text = f"网络 {_show(q['name'])} 有 {f['pinCount']} 个逻辑脚、{f['padCount']} 个实体焊盘"
        if "componentCount" in f:
            text += f"，按位号去重共 {f['componentCount']} 个器件"
        elif not card.truncated:
            text += f"，按位号去重共 {len({r['ref'] for r in card.rows})} 个器件"
        else:
            text += "，无法从可见行确定器件总数"
        scope = "清单不完整，仅列出" if card.truncated else "在已关联的有名网络范围内已列全"
        text += f"。{scope} {card.shown}/{card.total} 个逻辑脚"
    elif card.tool == "neighbors":
        text = f"与 {ref} 直接共用有名网络的器件有 {f['peerCount']} 个"
    elif card.tool == "connections":
        text = f"{ref} 有 {f['pinCount']} 个逻辑脚，其中 {f['unnamedPins']} 个网名为空"
    else:
        text = f"有 {f['unboundCount']} 个未绑定对象"

    if card.total and card.tool != "net":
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
            ground = (_ground(row["ref"], row["number"], q["name"], needs) if card.tool == "net"
                      else _ground(q["ref"], row["number"], row["net"], needs))
            lines.append(f"  {subject} 脚 {_show(row['number'])}{net}，{row['padCount']} 个焊盘{ground}")
    return "\n".join(lines)


_MISSING = {
    "EMPTY_NET": "网名为空，无法根据设计网名判断是否接地。",
    "ATTRIBUTE_NOT_COVERED": "没有查到该器件所需的属性，或标注无法证明所问参数。",
    "PIN_NOT_COVERED": "缺少指定器件和脚号对应的引脚或焊盘证据。",
    "NET_NOT_COVERED": "缺少所问网络的端点清单。仅凭本脚网名或焊盘数无法确认其他连接对象。",
    "EMPTY_RELATION": "网名为空，无法据此确认其他连接对象或比较网络。",
    "TARGET_ROLE_AMBIGUOUS": "无法确定所问名称是器件位号还是网名。请明确写出“器件”或“网络”。",
    "PEER_NOT_COVERED": "还缺少指定器件的关联证据，不能据此判断该脚是否与它同网。",
    "TARGET_NOT_COVERED": "查询结果未覆盖指定器件。",
    "CONNECTIONS_NOT_COVERED": "缺少所问对象的连接关系。",
    "NOT_PROVABLE_FROM_SNAPSHOT": "已保存的静态快照无法证明这一结论。",
    "QUESTION_UNCLEAR": "无法可靠识别问题中的对象或所求信息，请明确位号、脚号、网名或属性。",
}


def _relations(cards, needs):
    """只在完整覆盖后总结直接共网关系。判断范围与可见的网络清单一致。"""
    lines = []
    for need in needs:
        if need.kind != "peer":
            continue
        ref, number = need.subject
        target = need.detail
        net = next(c for c in cards if c.tool == "net" and
                   any((r["ref"], r["number"]) == need.subject for r in c.rows))
        pins = [_show(r["number"]) for r in net.rows if r["ref"] == target]
        origin = f"{_show(ref)} 的脚 {_show(number)}"
        if pins:
            text = f"{origin} 与器件 {_show(target)} 的脚 {'、'.join(pins)} 同属网络 {_show(net.query['name'])}"
        else:
            text = f"{origin} 所在网络 {_show(net.query['name'])} 的完整端点清单中没有器件 {_show(target)}"
        lines.append(f"在已关联的有名网络范围内，{text}。这不代表实际电气导通情况。")
    return lines


def answer(question, raw, cards, role_lookup=None):
    if not cards:
        raise Stop("NO_EVIDENCE")
    obj = parse_object(raw, 4096, "INVALID_ANSWER")
    points = _references(obj, cards)
    cited = [cards[p.id] for p in points]
    gap, selected, needs = assess(question, cited, role_lookup)
    text = "\n".join(_describe(c, needs, focus="cite" in obj) for c in selected)
    shown = {c.id for c in selected}
    if gap == "UNRESOLVED_OBJECT":
        return Answer("INSUFFICIENT_EVIDENCE", gap, "仅查询结果，无法确认所问内容。\n" + text,
                      tuple(p for p in points if p.id in shown))
    if gap:
        explanation = _MISSING.get(gap, "缺少回答这个问题所需的查询。")
        return Answer("INSUFFICIENT_EVIDENCE", gap, explanation + ("仅查询结果如下。\n" + text if text else ""))
    # 过滤无关卡只影响展示。主动引用的未命中、未知值和截断不能因过滤而升级为完成。
    require(all(c.status == "OK" for c in cited), "INVALID_CITATION")
    if any(p.field is not None and p.value is None for p in points):
        return Answer("INSUFFICIENT_EVIDENCE", "UNKNOWN_VALUE", "仅查询结果。\n" + text)
    points = tuple(p for p in points if p.id in shown)
    if any(c.truncated for c in selected):
        if any(n.kind == "peer" for n in needs):
            text = "查询结果有省略，不能根据缺失的行否定连接。\n" + text
        return Answer("PARTIAL", "TRUNCATED", text, points)
    require(not any(c.truncated for c in cited), "INVALID_CITATION")
    return Answer("COMPLETED", "QUERIES_RETURNED", "\n".join([*_relations(selected, needs), text]), points)
