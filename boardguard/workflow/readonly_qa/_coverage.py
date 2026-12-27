"""只判定最终展示的事实能否覆盖问题，不参与模型选工具、工程访问或授权。

有限词表解释简单问题及并列子句。名称精确匹配，未知意图和歧义保留为缺证。
只展示所选卡中与问题相关的证据，未选卡、隐藏行和工具请求本身不作证。
"""

from dataclasses import dataclass
import re

from ._protocol import require


# 词表只描述用户所求信息，不规定查询顺序。先按最长词切分，再按子句绑定主语。
_WORDS = {
    "skip": ("请问 麻烦 帮我 请 给我 能否 能不能 能 想知道 看看 看下 查一下 查查 查找 查询 查 "
             "列出 列一下 显示 告诉我 核对 不要修改工程 只 还 分别 各 各自 它 一下 一共 总共 所有 全部 都 名为 叫什么名字 "
             "板上 板子 当前 工程 这个 这块板 的 了 有 到 哪一条 哪一个 哪个 什么 哪些 哪里 哪儿 哪 "
             "个 对吗 吗 呢 第 号 号的 # 给出 到底 "
             "please show list tell me what which how are the of to does do for"),
    "join": "以及 并且 同时 还有 另外 和 与 及 并 也 再 and , ， 、 ； ; ？ ? 。",
    "count": "多少 几个 几块 数量 总数 数 many count",
    "stats": "统计 概览 stats overview",
    "unbound": "未绑定 未关联 未匹配 对不上 unbound",
    "objects": "器件 元件 元器件 芯片 对象 项 位号 components component parts part",
    "reverse": "反查 reverse",
    "predicate": "是 是否 是不是 is",
    "link": "在 on 上 属于 对应 连接到 连接 相连 接入 连着 接着 连 接 connected connects connect",
    "ground": "接到地线 接地线 接到地 接地 地线 地网 接了地 连地 连到地 grounded",
    "mapping": "对应原理图 对应的原理图 在原理图 在原理图中 在原理图里 原理图中对应",
    "inventory": ("清单 这份清单 这份列表 列表 名单 明细 齐全 完整 全不全 完不完整 齐不齐 是否全 列全 列齐 列完 "
                  "全了吗 这些是全部 已经列全 说明是否 有没有遗漏 有无遗漏 有遗漏 有没有漏项 有没有截断 "
                  "被截断 截断 complete"),
    "neighbors": "相邻 邻居 共网 共用 共享 和谁 谁 neighbors neighbours",
    "other": "另一端 对端",
    "net": "网络 网名 网络名 网络名称 网 nets net",
    "ends": "端点 endpoints",
    "pins": "逻辑引脚 逻辑脚 引脚 管脚 脚号 脚 pins pin",
    "pinTable": "两脚 两个引脚 各脚 每个引脚",
    "pads": "实体焊盘 物理焊盘 实际焊盘 实际的焊盘 实体焊点 物理焊点 焊盘 焊点 pads pad",
    "part": "采购料号 供应商料号 料号 物料号 采购编号 sku",
    "manufacturerPart": "制造商型号 厂家型号 型号 mpn model",
    "footprintName": "封装名称 封装名 封装 footprint package",
    "deviceName": "器件名称 器件名 名称",
    "value": "标注值 标注 参数值 数值 值 value",
    "resistance": "电阻值 电阻 阻值 多少欧姆 多少欧 resistance",
    "capacitance": "电容量 电容 容量 容值 capacitance",
    "inductance": "电感值 电感 感值 inductance",
}
_WORD = {word: kind for kind, words in _WORDS.items() for word in words.split()}
_LITERAL = re.compile("|".join(re.escape(w) for w in sorted(_WORD, key=len, reverse=True)
                               if not w.isascii() or not w.isalpha()))
_NUMBER = re.compile("[零〇一二两三四五六七八九十百]+")
_DIGITS = dict(zip("零一二三四五六七八九〇两", "012345678902"))
_NAME = re.compile(r"[a-zA-Z0-9_+-]+(?:[/.][a-zA-Z0-9_+-]+)*")
_HIERARCHY = re.compile(r"[\u3400-\u9fff]+/[\u3400-\u9fffA-Za-z0-9_+-]+?(?=网络|网名|接|连|\s|[?？]|$)")
_PIN_LABEL = re.compile(r"pin([0-9]+)", re.I)
_ENGLISH = ("zero one two three four five six seven eight nine ten eleven twelve".split(),
            "zeroth first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth".split())
_SPOKEN = {word: str(i) for sequence in _ENGLISH for i, word in enumerate(sequence)}
_QUOTED = re.compile(r'["“「\x60]([^"”」\x60]+)["”」\x60]')
_NONSTATIC = re.compile(r"导通|铜通|断路|悬空|短路|电气|信号方向|正常工作|未保存|实时状态")
_ATTRIBUTES = {"value", "part", "manufacturerPart", "deviceName", "footprintName",
               "resistance", "capacitance", "inductance"}


def _number(text):
    """中文十进制脚号。数字串保留前导零，歧义的省略写法不推算。"""
    if "十" not in text and "百" not in text:
        return "".join(_DIGITS[c] for c in text)
    match = re.fullmatch(r"(?:([一二两三四五六七八九])百)?(?:([一二三四五六七八九]?)十|零)?([一二三四五六七八九]?)", text)
    if not match or text.endswith("零") or ("百" in text and "十" not in text and "零" not in text and match[3]):
        return None
    hundreds, tens, units = match.groups()
    h = int(_DIGITS.get(hundreds, 0))
    t = int(_DIGITS.get(tens, 1 if "十" in text else 0))
    return str(100 * h + 10 * t + int(_DIGITS.get(units, 0)))


def _tokens(question):
    """@ 表示名称或数字，# 表示已明确的点号脚号。大小写及原始标识不做模糊归并。"""
    text = question.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    i = 0
    while i < len(text):
        if text[i].isspace():
            i += 1
            continue
        if match := _QUOTED.match(text, i):
            yield "@" + match[1]
        elif match := _LITERAL.match(text, i):
            # 前置“电阻 R1”描述器件类别，后置“R1 的电阻”才询问参数。
            if match[0] in {"电阻", "电容", "电感"} and re.match(r"\s*[A-Za-z]+\d", text[match.end():]):
                i = match.end()
                continue
            kind = _WORD[match[0]]
            if kind != "skip":
                yield kind
        elif match := _NUMBER.match(text, i):
            n = _number(match[0])
            yield "@" + n if n is not None else "unknown"
        elif match := _NAME.match(text, i):
            word = match[0]
            kind = _WORD.get(word.lower())
            if re.fullmatch(r"[A-Za-z]+[0-9]+[A-Za-z]?\.[A-Za-z0-9]+", word):
                ref, number = word.split(".")
                yield "@" + ref
                yield "#" + number
            elif pin := _PIN_LABEL.fullmatch(word):
                yield "#" + pin[1]
            elif kind:
                if kind != "skip":
                    yield kind
            else:
                yield "@" + word
        else:
            # 允许中文层级网名。其他非标准名称可用引号显式界定。
            match = _HIERARCHY.match(text, i)
            if not match:
                yield "unknown"
                return
            yield "@" + match[0]
        i = match.end()


@dataclass(frozen=True)
class Need:
    kind: str
    subject: str | tuple[str, str] = ""
    detail: str = ""


def _extract_pin(words, inherited):
    """取走脚号及其标记，保留位号。支持 U1.2、U1 第二脚、pin 2 of U1。"""
    name_count = sum(w.startswith("@") for w in words)
    for i, word in enumerate(words):
        if word.startswith("#"):
            return words.pop(i)[1:]
        if word != "pins":
            continue
        for j in (i + 1, i - 1):
            if 0 <= j < len(words) and words[j].startswith("@"):
                number = words[j][1:]
                if name_count == 1 and not number.isdecimal():
                    if not inherited or len(number) > 1:
                        continue
                del words[min(i, j):max(i, j) + 1]
                ordinal = re.fullmatch(r"([0-9]+)(?:st|nd|rd|th)", number, re.I)
                return ordinal[1] if ordinal else _SPOKEN.get(number.lower(), number)
    return None


def _clauses(tokens):
    clause = []
    for token in tokens:
        if token == "join":
            if clause:
                yield clause
                clause = []
        else:
            clause.append(token)
    if clause:
        yield clause


def _subject_needs(name, kinds):
    """同一对象的多个属性必须分别得到支持。网络清单不能用单个器件的脚表代替。"""
    attrs = kinds & _ATTRIBUTES
    for key in sorted(attrs):
        yield Need("attribute", name, key)
    if "mapping" in kinds:
        yield Need("mapping" if kinds - attrs <= {"mapping", "link", "objects"} else "unknown", name)
    elif "ground" in kinds:
        yield Need("unknown")
    elif "neighbors" in kinds:
        yield Need("neighbors", name)
    elif "pinTable" in kinds:
        yield Need("connections", name)
    elif kinds & {"ends", "net"} or {"link", "objects", "pins"} <= kinds:
        yield Need("net", name)
    elif "inventory" in kinds:
        yield Need("pinList" if "pins" in kinds else "net", name)
    elif "link" in kinds:
        yield Need("linked", name)
    elif "pads" in kinds:
        yield Need("connections", name)
    elif "pins" in kinds:
        yield Need("pinCount" if "count" in kinds else "pinList", name)
    elif not attrs:
        yield Need("unknown" if kinds == {"count"} else "part", name)


def _general(kinds):
    """无明确位号和网名时，仅对可辨识的工程级问题或清单给出结论。"""
    if kinds & _ATTRIBUTES:
        yield Need("unknown")
    elif kinds & {"stats", "unbound", "reverse"}:
        return
    elif kinds == {"objects"}:
        yield Need("overview")
    elif kinds == {"pins"}:
        yield Need("list")
    elif "count" in kinds and kinds & {"net", "pins", "pads", "objects"}:
        yield Need("stats")
    else:
        yield Need("unknown")


def _requirements(question):
    """并列主语共用后面的字段。省略主语的字段沿用上一明确对象。"""
    pending, previous = [], []
    previous_kinds = set()
    last_pin = None
    reverse = False
    for words in _clauses(_tokens(question)):
        if "unknown" in words:
            yield Need("unknown")
            return
        if "other" in words:
            if last_pin and set(words) <= {"other", "objects", "neighbors", "link"}:
                yield Need("other", *last_pin)
            else:
                yield Need("unknown")
            continue

        reverse |= "reverse" in words
        pad = None
        if reverse and words[-1] == "pads" and len(words) >= 2 and words[-2].startswith("@"):
            pad = words[-2][1:]
            del words[-2:]
        number = _extract_pin(words, bool(previous))
        names = [w[1:] for w in words if w.startswith("@")]
        kinds = {w for w in words if not w.startswith("@") and w != "predicate"}
        if not names and not pending and kinds == {"inventory"}:
            # “引脚列表完整吗”沿用前句清单的类型，不能误查同名网络。
            kinds = kinds | (previous_kinds & {"pins", "link", "net", "neighbors", "objects", "ends"})
        previous_kinds = kinds
        if not kinds and number is None:
            pending.extend(names)
            continue

        if number is not None and len(names) == 2 and kinds <= {"link", "net"} and "net" in kinds:
            # “某脚接 N 吗”中的 N 是待验证的猜想。不能忽略独立子句中的网名。
            boundary = next((i for i, w in enumerate(words) if w in ("predicate", "link")), None)
            if boundary is not None and any(w.startswith("@") for w in words[:boundary]):
                if names[1] == "GND":
                    kinds.add("ground")
                names = names[:1]
        if (number is not None and len(names) == 2 and "predicate" in words
                and "link" not in kinds and "net" not in kinds):
            # “某脚是 CLK 吗”是网名比较。没有连接对象词时，保留
            # 单脚网名查询的既有语义，实际网名仍由引脚卡返回。
            if names[1] == "GND":
                kinds.add("ground")
            names = names[:1]
        # 并列脚号可省去前面的“脚”，例如“U5 的 1、2 脚”。
        if number is not None and not names and len(pending) > 1 and all(n.isdecimal() for n in pending[1:]):
            for n in pending[1:]:
                yield Need("pin", pending[0], n)
            pending = pending[:1]
        targets = pending + names or previous
        pending = []
        for kind in ("stats", "unbound", "reverse"):
            if kind in kinds:
                yield Need(kind)
        if number is not None:
            if not targets or kinds - {"pins", "link", "net", "count", "pads", "reverse", "objects", "ground"}:
                yield Need("unknown")
                return
            # “某脚接到 R78 吗”中的第二个名称不能在没有端点证据时
            # 默认为网名。只有明确写出“网络/网名”时才按网名比较，
            # 其他显式目标都保留为需要核实的连接对象。
            explicit_target = None
            if (len(names) == 2 and len(targets) == 2
                    and ("link" in kinds or names[1] == "GND")
                    and "net" not in kinds):
                source, candidate = targets
                names = [source]
                targets = [source]
                explicit_target = (source, candidate)
                if candidate == "GND":
                    kinds.add("ground")
            last_pin = (targets[0], number) if len(targets) == 1 else None
            for ref in targets:
                yield Need("ground" if "ground" in kinds else "pin", ref, number)
                if "objects" in kinds and "link" in kinds:
                    yield Need("pinNet", ref, number)
            if explicit_target and "ground" not in kinds:
                yield Need("explicitPart" if "objects" in kinds else "explicitTarget",
                           explicit_target, number)
            elif (not explicit_target and "link" in kinds and "pins" in kinds
                  and "net" not in kinds and "objects" not in kinds):
                # “哪些引脚/管脚”同样要求该脚所在网络的端点清单。
                # 单脚卡只能证明网名和焊盘数量，不能证明对端。
                yield Need("pinNet", targets[0], number)
            if pad is not None:
                yield Need("pad", (ref, number), pad)
            previous = targets
            continue
        if not names and last_pin and kinds & {"pads", "net"} and kinds <= {"pads", "net", "count"}:
            yield Need("pin", *last_pin)
            continue
        if not targets:
            yield from _general(kinds)
            continue
        shared = {"neighbors", "net"} <= kinds and not kinds & _ATTRIBUTES
        if shared and len(targets) == 2:
            yield Need("shared", *targets)
        elif shared and len(targets) == len(previous) == 1 and previous != targets:
            yield Need("shared", previous[0], targets[0])
        else:
            for name in targets:
                yield from _subject_needs(name, kinds)
        previous = targets
        last_pin = None
    for name in pending:
        yield Need("lookup", name)


# 不从器件库 ID、封装或型号推算参数。带单位的数值按量纲核对，常用无单位
# 标注须同时有匹配的器件前缀。只能回答快照中的标注，不能据此确认实测值。
_UNITS = {"resistance": ("R", "Ω|欧姆?|ohms?"), "capacitance": ("C", "F|法拉?"),
          "inductance": ("L", "H|亨利?")}


def _has_attribute(fields, name):
    if name not in _UNITS:
        return bool(fields.get(name))
    prefix, unit = _UNITS[name]
    value = fields.get("value") or ""
    if re.fullmatch(rf"\d+(?:\.\d+)?\s*[pnuμµmkM]?(?:{unit})", value, re.I):
        return True
    return (bool(re.fullmatch(prefix + r"\d+[A-Za-z]?", fields["ref"], re.I))
            and bool(re.fullmatch(r"\d+(?:\.\d+)?(?:[RrKkMm]\d*)?", value)))


class _Visible:
    """仅索引会随引用展示的卡。一个引脚、完整网络和相邻清单具有不同的证明范围。"""

    def __init__(self, cards, role_lookup=None):
        self.role_lookup = role_lookup
        self.tools = {c.tool for c in cards}
        self.returned_handles = {c.query["handle"] for c in cards if c.reason == "PCB_PAD"}
        self.handles = {}
        self.parts, self.endpoints, self.nets, self.peers = {}, {}, {}, {}
        self.connections, self.refs = set(), set()
        counts = {}

        def endpoint(ref, row, net):
            key = ref, row["number"]
            if None in key:
                return  # 被隐藏的名称不能合并为同一对象
            require(self.endpoints.setdefault(key, net) == net
                    and counts.setdefault(key, row["padCount"]) == row["padCount"], "CONTRADICTION")

        for card in cards:
            q, f = card.query, card.facts
            ref = q.get("ref", f.get("ref"))
            if ref:
                self.refs.add(ref)
            if card.tool == "part" or card.reason == "PCB_COMPONENT":
                require(self.parts.setdefault(ref, f) == f, "CONTRADICTION")
            elif card.tool == "pin" or card.reason == "PCB_PAD":
                endpoint(ref, f, f["net"])
                if card.tool == "pin":
                    self.handles[ref, f["number"]] = card.handles
            elif card.tool == "connections":
                self.connections.add(ref)
                for row in card.rows:
                    endpoint(ref, row, row["net"])
            elif card.tool == "net":
                name = q["name"]
                self.nets[name] = card
                for row in card.rows:
                    self.refs.add(row["ref"])
                    endpoint(row["ref"], row, name)
            elif card.tool == "neighbors":
                self.peers[ref] = {r["ref"] for r in card.rows}
                self.refs.update(self.peers[ref])

    def gap(self, need):
        name, detail, kind = need.subject, need.detail, need.kind
        if kind in ("stats", "unbound", "reverse"):
            return None if kind in self.tools else "QUERY_NOT_COVERED"
        if kind == "overview":
            return None if self.parts or "stats" in self.tools else "TARGET_NOT_COVERED"
        if kind == "list":
            return None if self.connections else "CONNECTIONS_NOT_COVERED"
        if kind == "lookup":
            return None if name in self.parts or name in self.nets else "TARGET_NOT_COVERED"
        if kind == "net":
            if not self.nets:
                return "CONNECTIONS_NOT_COVERED"
            return None if name in self.nets else "NET_NOT_COVERED"
        if kind == "linked":
            # 无明确“网络”二字时，形如位号的主语也可由该器件的邻接表覆盖。
            if name in self.nets or (name in self.peers and re.fullmatch(r"[A-Za-z]+\d+[A-Za-z]?", name)):
                return None
            return "NET_NOT_COVERED" if self.nets else "CONNECTIONS_NOT_COVERED"
        if kind == "pad":
            handles = self.handles.get(name, ())
            index = int(detail) - 1 if detail.isdecimal() else -1
            if 0 <= index < len(handles) and handles[index] in self.returned_handles:
                return None
            return "PIN_NOT_COVERED"
        if kind in ("pinList", "pinCount") and name in self.nets:
            return None
        if kind not in ("explicitTarget", "explicitPart") and name and name not in self.refs:
            return "TARGET_NOT_COVERED"
        if kind in ("part", "mapping"):
            return None if name in self.parts else "TARGET_NOT_COVERED"
        if kind == "attribute":
            if name in self.parts and _has_attribute(self.parts[name], detail):
                return None
            return "ATTRIBUTE_NOT_COVERED"
        if kind == "ground" and self.endpoints.get((name, detail)) == "":
            return "EMPTY_NET"
        if kind in ("pin", "ground"):
            return None if self.endpoints.get((name, detail)) is not None else "PIN_NOT_COVERED"
        if kind == "pinNet":
            net = self.endpoints.get((name, detail))
            card = self.nets.get(net)
            if card is None or card.truncated:
                return "NET_NOT_COVERED"
            if not any(row["ref"] == name and row["number"] == detail for row in card.rows):
                return "NET_NOT_COVERED"
            return None
        if kind in ("explicitTarget", "explicitPart"):
            source, target = name
            if kind == "explicitTarget" and self.role_lookup is not None:
                role = self.role_lookup(target)
                if role == (False, True):
                    # 已知是网络名时，脚卡的实际网名足以回答网络比较。
                    return None
                if role == (False, False):
                    # 未在快照中识别为器件或网络时，不把名称强行当作
                    # 对端器件。此类比较仍只发布引脚的实际网名。
                    return None
                if role != (True, False):
                    return "TARGET_ROLE_AMBIGUOUS"
            net = self.endpoints.get((source, detail))
            card = self.nets.get(net)
            if card is None or card.truncated:
                return "NET_NOT_COVERED"
            if not any(row["ref"] == source and row["number"] == detail for row in card.rows):
                return "NET_NOT_COVERED"
            if target == source:
                return "TARGET_NOT_CONNECTED"
            return None if any(row["ref"] == target for row in card.rows) else "TARGET_NOT_CONNECTED"
        if kind == "pinCount" and name in self.parts:
            return None
        if kind in ("connections", "pinList", "pinCount"):
            return None if name in self.connections else "CONNECTIONS_NOT_COVERED"
        if kind == "neighbors":
            return None if name in self.peers else "CONNECTIONS_NOT_COVERED"
        if kind == "shared":
            if detail in self.peers.get(name, ()) or name in self.peers.get(detail, ()):
                return None
            return "CONNECTIONS_NOT_COVERED"
        if kind == "other":
            net = self.endpoints.get((name, detail))
            if net in self.nets:
                card = self.nets[net]
                peers = {r["ref"] for r in card.rows} - {name}
                if not card.truncated and peers and peers <= self.peers.keys():
                    return None
            return "CONNECTIONS_NOT_COVERED"
        return "QUESTION_UNCLEAR"


def _related(card, needs, visible):
    """只展示能支撑具体子问的卡。未命中也须匹配所问对象，不能因模型引用就展示。"""
    if card.status != "OK":
        q = card.query
        for need in needs:
            if need.kind == "overview":
                return True
            if card.tool == "net":
                if need.kind in ("net", "linked", "lookup") and need.subject == q["name"]:
                    return True
                if need.kind in ("pinNet", "explicitTarget", "explicitPart"):
                    endpoint = need.subject if need.kind == "pinNet" else need.subject[0]
                    number = need.detail
                    if any(row["ref"] == endpoint and row["number"] == number for row in card.rows):
                        return True
            elif (need.subject == q["ref"] and need.kind != "net"
                  and ("number" not in q or need.detail == q["number"])):
                return True
        return False

    single = _Visible([card], visible.role_lookup)
    for need in needs:
        if single.gap(need) in (None, "EMPTY_NET"):
            return True
        if need.kind == "attribute" and need.subject in single.parts:
            # 同一器件的型号或料号可能不可见，可展示查询结果，但仍缺证。
            return True
        if need.kind == "list" and single.endpoints:
            return True
        if need.kind == "other":
            net = visible.endpoints.get((need.subject, need.detail))
            peers = visible.nets.get(net)
            if peers and (card is peers or any(r["ref"] in single.peers for r in peers.rows)):
                return True
        if need.kind == "pad" and card.reason == "PCB_PAD":
            if card.query["handle"] in visible.handles.get(need.subject, ()):
                return True
    return False


def assess(question, selected, role_lookup=None):
    """聚合证明只使用选中且相关的卡。缺证卡不进入正向事实索引。"""
    needs = list(_requirements(question))
    visible = _Visible([c for c in selected if c.status == "OK"], role_lookup)
    related = [c for c in selected if _related(c, needs, visible)]
    if _NONSTATIC.search(question):
        return "NOT_PROVABLE_FROM_SNAPSHOT", [], needs
    if not needs:
        return "QUESTION_UNCLEAR", [], needs
    if any(c.status != "OK" for c in related):
        return "UNRESOLVED_OBJECT", related, needs
    proof = _Visible(related, role_lookup)
    for need in needs:
        gap = proof.gap(need)
        if gap:
            # 保留“查错脚”和“完全没查到器件”等具体拒绝原因。
            return visible.gap(need) or gap, related, needs
    return None, related, needs
