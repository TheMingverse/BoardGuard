"""只判定最终展示的事实能否覆盖问题，不参与模型选工具、工程访问或授权。

有限词表解释简单问题及并列子句。名称精确匹配，未知意图和歧义保留为缺证。
只展示所选卡中与问题相关的证据，未选卡、隐藏行和工具请求本身不作证。
"""

from dataclasses import dataclass
import re

from ._protocol import require


# 词表只描述用户所求信息，不规定查询顺序。先按最长词切分，再按子句绑定主语。
_WORDS = {
    "skip": ("请问 麻烦 帮我 请 给我 能否 能不能 能 想知道 看看 看下 查一下 查查 查找 查询 查 列举 "
             "列出 列一下 显示 告诉我 核对 不要修改工程 只 还 分别 各 各自 它 一下 一共 总共 所有 全部 都 名为 叫什么名字 "
             "板上 板子 当前 工程 这个 这块板 这条 该 所在 的 了 有 到 哪一条 哪条 哪一 哪一个 哪个 什么 哪些 哪 "
             "个 对吗 吗 呢 第 号 号的 # 给出 到底 "
             "please show list tell me what which how are the of to does do for"),
    "join": "并且 同时 还有 另外 并 也 再 , ， ； ; ？ ? 。",
    "parallel": "以及 和 与 及 and 、",
    "count": "多少 几个 几块 数量 总数 数 many count",
    "stats": "统计 概览 stats overview",
    "unbound": "未绑定 未关联 未匹配 对不上 unbound",
    "objects": "器件 元件 元器件 芯片 对象 项 位号 components component parts part",
    "reverse": "反查 reverse",
    "predicate": "是 是否 是不是 is",
    "where": "哪里 哪儿",
    "on": "在 on 上 属于",
    "link": "对应 连接到 连接 相连 接入 接至 连至 连着 接着 连 接 connected connects connect",
    "ground": "接到地线 接地线 接到地 接地 地线 地网 接了地 连地 连到地 grounded",
    "mapping": "对应原理图 对应的原理图 在原理图 在原理图中 在原理图里 原理图中对应",
    "inventory": ("清单 这份清单 这份列表 列表 名单 明细 齐全 完整 全不全 完不完整 齐不齐 是否全 列全 列齐 列完 "
                  "全了吗 这些是全部 已经列全 说明是否 有没有遗漏 有无遗漏 有遗漏 有没有漏项 有没有截断 "
                  "被截断 截断 complete"),
    "neighbors": "相邻 邻居 共网 共用 共享 和谁 谁 neighbors neighbours",
    "other": "另一端 对端",
    "net": "网络 网名 网络名 网络名称 网 nets net",
    "ends": "端点 同网 其他 其它 其余 endpoints",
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
        if token in ("join", "parallel"):
            if clause:
                yield clause, token == "parallel"
                clause = []
        else:
            clause.append(token)
    if clause:
        yield clause, False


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


_ENDPOINT_WORDS = {"pins", "objects", "ends", "neighbors", "inventory", "other"}


def _pin_needs(pins, kinds, target, on_net, role_lookup):
    """先定所求关系，再按每个精确的（位号，脚号）要求证据。"""
    if kinds - (_ENDPOINT_WORDS | {"link", "net", "count", "pads", "reverse", "ground"}):
        yield Need("unknown")
        return
    for pin in pins:
        yield Need("ground" if "ground" in kinds else "pin", *pin)
    if target is None:
        if kinds <= {"link", "count"} and kinds:
            yield Need("unknown")
        elif kinds & _ENDPOINT_WORDS:
            for pin in pins:
                yield Need("pinNet", *pin)
        return

    # 位号和网名共享字符串空间。显式角色优先，裸名只用本地快照消歧。
    if kinds & {"pads", "ground", "count", "reverse"} or ("net" in kinds and kinds & _ENDPOINT_WORDS):
        yield Need("unknown")
        return
    if "objects" in kinds or "pins" in kinds:
        role = "part"
    elif "net" in kinds or (target == "GND" and role_lookup is None):
        role = "net"
    else:
        role = role_lookup(target) if role_lookup else "unknown"
        # 保留明确的网名猜想，包括“在 ... 上”和含独立 net 词段的工程命名。
        # 仅在确认两类都不存在时使用，不覆盖真实器件、同名或未绑定。
        if role == "missing" and (on_net or target == "GND" or
                                  re.search(r"(?:^|_)net[0-9]*(?:_|$)", target, re.I)):
            role = "net"
    for pin in pins:
        if role == "part" and target != pin[0]:
            yield Need("peer", pin, target)
        elif role == "net" and not kinds & _ENDPOINT_WORDS:
            yield Need("ground" if target == "GND" else "namedPin", *pin)
        else:
            yield Need("ambiguous", pin, target)


def _requirements(question, role_lookup=None):
    """并列主语共用后面的字段。省略谓语的引脚追问沿用最近的关系要求。"""
    pending, previous = [], []
    previous_kinds = set()
    last_pins, bare_pins = [], []
    target_kinds = None
    reverse = False
    relations = []

    def pin_clause(pins, kinds, target, on_net, *, additional=False):
        # 只传递已经识别的关系谓语及目标，不传递来源脚、网名或查询结果。
        if not additional:
            relations.clear()
        needs = list(_pin_needs(pins, kinds, target, on_net, role_lookup))
        if any(n.kind in ("pinNet", "peer") for n in needs):
            relations.append((kinds, target, on_net))
        yield from needs

    for words, parallel in _clauses(_tokens(question)):
        if "unknown" in words:
            yield Need("unknown")
            return
        if "other" in words and "neighbors" in words:
            relations.clear()
            if len(last_pins) == 1 and set(words) <= {"other", "objects", "neighbors", "link"}:
                yield Need("other", *last_pins[0])
            else:
                yield Need("unknown")
            continue

        reverse |= "reverse" in words
        pad = None
        if reverse and words[-1] == "pads" and len(words) >= 2 and words[-2].startswith("@"):
            pad = words[-2][1:]
            del words[-2:]
        number = _extract_pin(words, bool(previous))
        on_net = words.count("on") >= 2
        words = ["link" if w == "on" else w for w in words if w != "where" or number is not None]
        words = ["net" if w == "where" else w for w in words]
        # 连接谓语之后的名称是待核实的对象。不能抹去第二个名称或借用来源脚号。
        target = None
        boundary = next((i for i, w in enumerate(words) if w in ("predicate", "link")), None)
        if boundary is not None and (number is not None or last_pins):
            before, after = words[:boundary], words[boundary:]
            candidates = [w for w in after if w.startswith("@")]
            has_source = number is not None and any(w.startswith("@") for w in before)
            if candidates and (has_source or (not before and (last_pins or pending))):
                if len(candidates) != 1 or any(w.startswith("#") for w in after):
                    yield Need("unknown")
                    return
                target = candidates[0][1:]
                # “某脚所在的网络接到 X”中的网络修饰来源，“接到网络 X”才指定目标角色。
                if "link" in after:
                    before = [w for w in before if w != "net"]
                words = before + [w for w in after if not w.startswith("@")]
        if number is not None and len(words) > 1 and words[0] == "objects" and words[1].startswith("@"):
            words.pop(0)
        names = [w[1:] for w in words if w.startswith("@")]
        kinds = {w for w in words if not w.startswith("@") and w != "predicate"}
        if not names and not pending and kinds == {"inventory"}:
            # “引脚列表完整吗”沿用前句清单的类型，不能误查同名网络。
            kinds = kinds | (previous_kinds & {"pins", "link", "net", "neighbors", "objects", "ends"})
        previous_kinds = kinds
        if target_kinds is not None and number is None and names and kinds <= {"objects"}:
            # 省略谓语的并列目标只接受可逐一核实的器件，不把多个猜测当作一个网名。
            for name in names:
                if "objects" not in (kinds or target_kinds) and (not role_lookup or role_lookup(name) != "part"):
                    yield Need("ambiguous", "", name)
                else:
                    yield from pin_clause(last_pins, {"objects"}, name, False, additional=True)
            continue
        target_kinds = kinds if target else None
        if not kinds and number is None and not target:
            pending.extend(names)
            continue

        # “U5 的 1、2 脚”和“U5 第一脚、第二脚”共用后面的关系要求。
        if number is not None and not names and len(pending) > 1 and all(n.isdecimal() for n in pending[1:]):
            bare_pins.extend((pending[0], n) for n in pending[1:])
            pending = pending[:1]
        targets = pending + names or previous
        pending = []
        for kind in ("stats", "unbound", "reverse"):
            if kind in kinds:
                yield Need(kind)
        if number is not None:
            if not targets or len(names) > 1:
                yield Need("unknown")
                return
            pins = [(ref, number) for ref in targets]
            last_pins = bare_pins + pins
            if relations and not kinds and target is None and pad is None:
                if parallel:
                    # 后接并列项时先等共同谓语，例如前问关系，随后改问两脚的网名。
                    bare_pins = last_pins
                    previous = targets
                    continue
                # 新来源必须独立满足每项要求；连续追问仍沿用同一组谓语。
                for relation in relations:
                    yield from _pin_needs(last_pins, *relation, role_lookup)
            else:
                yield from pin_clause(last_pins, kinds, target, on_net)
            if pad is not None:
                for pin in pins:
                    yield Need("pad", pin, pad)
            bare_pins = last_pins if not kinds and not target and not relations else []
            previous = targets
            continue
        if last_pins and not names and (target or kinds & (_ENDPOINT_WORDS | {"pads", "net", "ground"})):
            yield from pin_clause(last_pins, kinds, target, on_net)
            bare_pins = []
            continue
        if (bare_pins and names and kinds <= {"link", "objects", "neighbors", "ends"}
                and kinds & {"link", "neighbors", "ends"}):
            for i, name in enumerate(targets):
                yield from pin_clause(bare_pins, kinds, name, False, additional=i > 0)
            bare_pins = []
            continue
        if relations and bare_pins:
            yield Need("unknown")
        relations.clear()
        bare_pins = []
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
                if ("net" not in kinds and role_lookup and (kinds & {"pins", "link", "ends"})
                        and not kinds & _ATTRIBUTES and role_lookup(name) == "unknown"):
                    yield Need("ambiguous", "", name)
                yield from _subject_needs(name, kinds)
        previous = targets
        last_pins = []
    if relations and (bare_pins or pending):
        # 追问缺少脚号或未完成并列，普通器件卡不能补齐。
        yield Need("unknown")
        return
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

    def __init__(self, cards):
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
        if kind == "ambiguous":
            return "TARGET_ROLE_AMBIGUOUS"
        if kind in ("pinNet", "peer"):
            pin = name if kind == "peer" else (name, detail)
            net = self.endpoints.get(pin)
            if net == "":
                return "EMPTY_RELATION"
            card = self.nets.get(net)
            if not card:
                return "NET_NOT_COVERED"
            # 被裁剪的同网卡只允许交给 PARTIAL 分支，不据缺行推断关系。
            if card.truncated:
                return None
            ends = {(row["ref"], row["number"]) for row in card.rows}
            require(len(ends) == card.total == card.shown == card.facts["pinCount"]
                    and all(ref and number for ref, number in ends) and pin in ends, "CONTRADICTION")
            require(all(key in ends for key, value in self.endpoints.items() if value == net), "CONTRADICTION")
            if (kind == "peer" and not any(ref == detail for ref, _ in ends)
                    and detail not in self.parts and detail not in self.connections):
                return "PEER_NOT_COVERED"
            return None
        if kind == "pad":
            handles = self.handles.get(name, ())
            index = int(detail) - 1 if detail.isdecimal() else -1
            if 0 <= index < len(handles) and handles[index] in self.returned_handles:
                return None
            return "PIN_NOT_COVERED"
        if kind in ("pinList", "pinCount") and name in self.nets:
            return None
        if name and name not in self.refs:
            return "TARGET_NOT_COVERED"
        if kind in ("part", "mapping"):
            return None if name in self.parts else "TARGET_NOT_COVERED"
        if kind == "attribute":
            if name in self.parts and _has_attribute(self.parts[name], detail):
                return None
            return "ATTRIBUTE_NOT_COVERED"
        if kind in ("ground", "namedPin") and self.endpoints.get((name, detail)) == "":
            return "EMPTY_NET" if kind == "ground" else "EMPTY_RELATION"
        if kind in ("pin", "ground", "namedPin"):
            return None if self.endpoints.get((name, detail)) is not None else "PIN_NOT_COVERED"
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
            elif need.kind in ("peer", "ambiguous") and need.detail == q["ref"]:
                return True
            elif (need.subject == q["ref"] and need.kind != "net"
                  and ("number" not in q or need.detail == q["number"])):
                return True
        return False

    single = _Visible([card])
    for need in needs:
        if single.gap(need) in (None, "EMPTY_NET"):
            return True
        if need.kind in ("pinNet", "peer"):
            pin = need.subject if need.kind == "peer" else (need.subject, need.detail)
            if card is visible.nets.get(visible.endpoints.get(pin)):
                return True  # 当前脚可能在被裁剪的行中，须保留截断提示
            if need.kind == "peer" and (need.detail in single.parts or need.detail in single.connections):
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
    visible = _Visible([c for c in selected if c.status == "OK"])
    if _NONSTATIC.search(question):
        return "NOT_PROVABLE_FROM_SNAPSHOT", [], []
    needs = list(dict.fromkeys(_requirements(question, role_lookup)))
    related = [c for c in selected if _related(c, needs, visible)]
    if not needs:
        return "QUESTION_UNCLEAR", [], needs
    if any(c.status != "OK" for c in related):
        return "UNRESOLVED_OBJECT", related, needs
    proof = _Visible(related)
    for need in needs:
        gap = proof.gap(need)
        if gap:
            # 保留“查错脚”和“完全没查到器件”等具体拒绝原因。
            return visible.gap(need) or gap, related, needs
    return None, related, needs
