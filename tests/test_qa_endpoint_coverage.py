"""在正式只读入口与桌面展示行验证静态端点关系。仅合成工程和动态离线引用。"""

import json
from unittest.mock import patch

from tests.test_engineering_graph import _pair, _sensor, _snapshot
from tests.test_qa_delivery import cite, display
from tests.test_readonly_qa import Base, call, point, response, result, sample


def pin(ref, number):
    return call("p" + ref + number, "pin", ref=ref, number=number)


def net(name):
    return call("n" + name, "net", name=name)


def legacy(*indices):
    def finish(messages):
        points = []
        for index in indices:
            card = result(messages, index)
            # 特意引用单脚焊盘数，旧格式也不能据此省掉网络证据。
            field = "padCount" if "padCount" in card["facts"] else next(iter(card["facts"]))
            points.append(point(card, field))
        return response(content=json.dumps(dict(points=points)))
    return finish


class EndpointCoverageTests(Base):
    def setUp(self):
        super().setUp()
        data = _snapshot("board", "clock", "sheet", "pcb", "capture")
        for i, (ref, pins) in enumerate([
            ("K52", [("7", "clock", "TICK", ["a", "b"]), ("07", "out", "IO4", ["c"]),
                     ("8", "g", "GND", ["d"]), ("9", "open", "", ["e"])]),
            ("U27", [("11", "in", "TICK", ["f"]), ("01", "in", "TICK", ["g"])]),
            ("Z86", [("7", "in", "IO4", ["h"]), ("2", "led", "D72", ["i"])]),
            ("D72", [("A", "in", "TICK", ["j"])]),
        ]):
            _pair(data, ref, f"u{i}", f"s{i}", f"p{i}", f"dev{i}", pins)
        self.design = data
        self.selected = sample(self.root, data, 3)

    def both(self, question, expected, *tools, indices=None, contains=(), excludes=()):
        steps = [response(*tools[i:i + 2]) for i in range(0, len(tools), 2)]
        for protocol in (legacy, cite):
            with self.subTest(question=question, protocol=protocol.__name__, expected=expected):
                out = self.ask(question, *steps, protocol(*(indices or range(len(tools)))))
                self.assertEqual(out.reason, expected, out.text)
                status = {"QUERIES_RETURNED": "COMPLETED", "TRUNCATED": "PARTIAL"}.get(
                    expected, "INSUFFICIENT_EVIDENCE")
                self.assertEqual((out.status, out.write, out.live), (status, False, False))
                text = display(out)
                for fragment in contains:
                    self.assertIn(fragment, text)
                for fragment in excludes:
                    self.assertNotIn(fragment, text)
                if status == "INSUFFICIENT_EVIDENCE" and expected != "UNRESOLVED_OBJECT":
                    self.assertFalse(out.points)
                    self.assertNotIn("模型分析", text)
                if indices:
                    for i, card in enumerate(out.cards):
                        if i not in indices:
                            self.assertNotIn(card.id, text)

    def test_list_requires_matching_net_for_every_wording(self):
        for q in ("K52 第七脚连了哪些引脚？", "K52.7 连接哪些管脚？", "K52 的7号引脚接到哪些器件的哪些脚？",
                  "K52.7 同网还有哪些其他脚？", "K52.7 的连接清单完整吗？", "K52.7 的网络还连接了哪些引脚和器件？",
                  "K52.7 连到了哪个网络？它的端点清单完整吗？"):
            self.both(q, "NET_NOT_COVERED", pin("K52", "7"), contains=("缺少所问网络的端点清单", "TICK"))
            self.both(q, "QUERIES_RETURNED", net("TICK"),
                      contains=('"K52" 脚 "7"', '"U27" 脚 "11"', '"U27" 脚 "01"', "3 个器件", "4/4"))

    def test_correct_pin_wrong_net_or_uncited_evidence(self):
        q = "K52.07 接到哪些元件？"
        self.both(q, "NET_NOT_COVERED", pin("K52", "07"), net("TICK"), excludes=("TICK", "U27"))
        self.both(q, "PIN_NOT_COVERED", net("TICK"), excludes=("TICK",))
        self.both(q, "NET_NOT_COVERED", pin("K52", "07"), net("IO4"), indices=[0], excludes=("Z86",))
        self.both(q, "QUERIES_RETURNED", net("IO4"), contains=('"K52" 脚 "07"', '"Z86" 脚 "7"'))

    def test_pin_fields_still_need_only_one_pin(self):
        for q, number, phrase in (("K52.7 接到了哪个网络？", "7", '网名为 "TICK"'),
                                  ("K52 第7脚有几个实体焊盘？", "7", "2 个实体焊盘"),
                                  ("K52.7 是 GND 吗？", "7", "并非 GND"),
                                  ("K52.8 接到 GND 吗？", "8", "设计网名为 GND"),
                                  ("K52.7 接 IO4 吗？", "7", '网名为 "TICK"'),
                                  ("K52.07 网名是 IO4 吗？", "07", '网名为 "IO4"')):
            self.both(q, "QUERIES_RETURNED", pin("K52", number), contains=(phrase,))

    def test_specific_peer_and_different_network(self):
        for q in ("K52.7 接到 U27 吗？", "K52 第七脚连接到位号 U27 吗？", "K52.7 和 U27 相连吗？"):
            self.both(q, "NET_NOT_COVERED", pin("K52", "7"), call("u", "part", ref="U27"))
            self.both(q, "QUERIES_RETURNED", net("TICK"), contains=('"U27" 的脚 "01"、"11"', '同属网络 "TICK"'))
        q = "K52.7 接到 Z86 吗？"
        self.both(q, "NET_NOT_COVERED", pin("K52", "7"), call("k", "neighbors", ref="K52"))
        self.both(q, "PEER_NOT_COVERED", net("TICK"), call("z", "part", ref="Z86"), indices=[0],
                  contains=("不能据此判断",), excludes=("没有器件", "Z86"))
        self.both(q, "QUERIES_RETURNED", call("z", "connections", ref="Z86"), net("TICK"),
                  contains=('完整端点清单中没有器件 "Z86"', "已关联的有名网络", "不代表实际电气导通"))

    def test_role_resolution_does_not_rely_on_ref_format_or_unrelated_cards(self):
        for name in ("D72", "U999", "unknownLabel"):
            self.both(f"K52.7 接到 {name} 吗？", "TARGET_ROLE_AMBIGUOUS", pin("K52", "7"),
                      contains=("请明确", "TICK"), excludes=("没有器件",))
        self.both("K52.7 接到 D72 吗？", "TARGET_ROLE_AMBIGUOUS", net("TICK"), contains=("请明确",))
        self.both("K52.7 接到器件 D72 吗？", "QUERIES_RETURNED", net("TICK"), contains=('器件 "D72" 的脚 "A"',))
        self.both("K52.7 接到网络 D72 吗？", "QUERIES_RETURNED", pin("K52", "7"), contains=("TICK",))
        self.both("D72 接了哪些器件？", "TARGET_ROLE_AMBIGUOUS", net("D72"), contains=("请明确",))
        self.both("K52.7 接到 IO4 吗？", "QUERIES_RETURNED", pin("K52", "7"), net("IO4"),
                  excludes=("Z86", "IO4"))

    def test_no_guess_on_unbound_empty_or_nonstatic(self):
        self.both("K52.9 接到哪些脚？", "EMPTY_RELATION", pin("K52", "9"), contains=("网名为空",))
        self.both("K52.9 接到 Z86 吗？", "EMPTY_RELATION", pin("K52", "9"), excludes=("没有器件",))
        self.both("K52.7 和 U27 实际导通吗？", "NOT_PROVABLE_FROM_SNAPSHOT", net("TICK"))
        self.both("K52.7 接到哪个内部单元？", "QUESTION_UNCLEAR", pin("K52", "7"))
        self.both("K52.7 接到器件 Z800 吗？", "UNRESOLVED_OBJECT", net("TICK"),
                  call("m", "part", ref="Z800"), contains=("未找到",), excludes=("没有器件",))

    def test_unbound_is_never_a_net_premise(self):
        self.selected = sample(self.root, _sensor(), 4)
        self.both("X7.A 接到 LOGO 吗？", "TARGET_ROLE_AMBIGUOUS", pin("X7", "A"), contains=("请明确",))
        self.both("X7.A 接到位号 LOGO 吗？", "UNRESOLVED_OBJECT", net("DATA"),
                  call("m", "part", ref="LOGO"), contains=("未绑定",), excludes=("没有器件",))

    def test_multi_pin_and_compound_questions(self):
        for q in ("K52 第7脚和第07脚分别连接哪些引脚？", "K52 的7、07脚连接哪些管脚？",
                  "K52.7 连接哪些脚，K52.07 连接哪些脚？",
                  "K52.7 和 K52.07 各接哪个网？还连接了哪些其他管脚？"):
            self.both(q, "NET_NOT_COVERED", call("c", "connections", ref="K52"), net("TICK"))
            self.both(q, "QUERIES_RETURNED", net("IO4"), net("TICK"), contains=("IO4", "TICK"))
        self.both("K52.7 网名和焊盘数，还接到 Z86 吗？", "NET_NOT_COVERED", pin("K52", "7"))
        self.both("K52.7 接到 U27 吗？也接到 Z86 吗？", "PEER_NOT_COVERED", net("TICK"))
        self.both("K52.7 接到 U27 的第2脚吗？", "QUESTION_UNCLEAR", net("TICK"))

    def test_ellipsis_requires_each_net(self):
        for question, second in (
                ("K52.7 接了哪些器件，Z86.7 呢？", pin("Z86", "7")),
                ("K52 第七脚连了哪些引脚？Z86 第七脚呢？", pin("Z86", "7")),
                ("K52.7 接了哪些器件，Z86.7 接了哪些器件？", pin("Z86", "7")),
                ("K52.7 连接哪些管脚，07 脚呢？", pin("K52", "07"))):
            self.both(question, "NET_NOT_COVERED", net("TICK"), second,
                      contains=("缺少所问网络的端点清单", '网名为 "IO4"'), excludes=('网络 "IO4" 有',))
            self.both(question, "QUERIES_RETURNED", net("IO4"), net("TICK"),
                      contains=('网络 "TICK" 有', '网络 "IO4" 有', '"Z86" 脚 "7"'))
        self.both("Z86.7 接了哪些器件，K52.7 呢？", "NET_NOT_COVERED", pin("K52", "7"), net("IO4"))
        self.both("K52.7 连接哪些引脚，U27.01 呢？", "QUERIES_RETURNED", net("TICK"))

    def test_ellipsis_carries_specific_peer(self):
        q = "U27.11 接 K52 吗，Z86.7 呢？"
        self.both(q, "NET_NOT_COVERED", net("TICK"), pin("Z86", "7"), excludes=("同属网络",))
        self.both(q, "QUERIES_RETURNED", net("TICK"), net("IO4"),
                  contains=('"U27" 的脚 "11" 与器件 "K52"', '"Z86" 的脚 "7" 与器件 "K52"'))
        q = "K52.7 和 U27 相连吗？Z86.7 呢？"
        self.both(q, "PEER_NOT_COVERED", net("TICK"), net("IO4"), excludes=("没有器件",))
        self.both(q, "QUERIES_RETURNED", net("TICK"), net("IO4"), call("u", "part", ref="U27"),
                  contains=('与器件 "U27"', '网络 "IO4" 的完整端点清单中没有器件 "U27"'))

    def test_ellipsis_respects_switches_and_repeated_followups(self):
        first, second = pin("K52", "7"), pin("Z86", "7")
        self.both("K52.7 的网名是什么，Z86.7 呢？", "QUERIES_RETURNED", first, second,
                  contains=('网名为 "TICK"', '网名为 "IO4"'))
        self.both("K52.7 接 U27 吗，Z86.7 的网名是什么，K52.8 呢？", "QUERIES_RETURNED",
                  net("TICK"), second, pin("K52", "8"), contains=('网名为 "GND"', '网名为 "IO4"'))
        self.both("K52.7 接了哪些器件，Z86.7 有几个实体焊盘？", "QUERIES_RETURNED", net("TICK"), second)
        self.both("K52.7 接了哪些器件，Z86.7 和 K52.8 的网名呢？", "QUERIES_RETURNED",
                  net("TICK"), second, pin("K52", "8"), contains=('网名为 "IO4"', '网名为 "GND"'))
        self.both("K52.7 接了哪些器件，Z86.7 和 K52.8 呢？", "NET_NOT_COVERED",
                  net("TICK"), second, net("GND"))
        self.both("K52.7 接了哪些器件，Z86 呢？", "QUESTION_UNCLEAR",
                  net("TICK"), call("z", "part", ref="Z86"), contains=("无法可靠识别",))
        self.both("K52.7 网名是什么，Z86.7 连接哪些脚，K52.8 呢？", "NET_NOT_COVERED",
                  first, net("IO4"), pin("K52", "8"))
        self.both("K52.7 连接哪些脚，Z86.7 呢，K52.8 呢？", "NET_NOT_COVERED",
                  net("TICK"), net("IO4"), pin("K52", "8"))
        self.both("K52.7 连接哪些脚，Z86.7 呢，K52.8 呢？", "QUERIES_RETURNED",
                  net("IO4"), net("TICK"), net("GND"))

    def test_ellipsis_needs_cited_rows_and_keeps_partial_results(self):
        q = "K52.07 接了哪些器件，K52.7 呢？"
        self.both(q, "NET_NOT_COVERED", net("IO4"), net("TICK"), pin("K52", "7"),
                  indices=[2, 0], excludes=('网络 "TICK" 有', '"U27"'))
        self.both(q, "NET_NOT_COVERED", net("IO4"), pin("K52", "7"), net("GND"), excludes=("GND",))
        self.both("K52.7 连接哪些引脚，K52.9 呢？", "EMPTY_RELATION", net("TICK"), pin("K52", "9"))
        _pair(self.design, "A15", "wide", "s-wide", "p-wide", "many",
              [(str(i), "clk", "TICK", [f"v{i}"]) for i in range(12)])
        self.selected = sample(self.root, self.design, 4)
        self.both(q, "TRUNCATED", net("IO4"), net("TICK"), pin("K52", "7"),
                  contains=("清单不完整", "10/16"), excludes=('"U27"', "已列全 16/16"))

    def test_all_named_targets_require_their_own_proof(self):
        for question in ("K52.7 接到 U27 和 Z86 吗？", "K52.7 连接到器件 U27 和器件 Z86 吗？",
                         "K52.7 和 U27、Z86 相连吗？", "K52.7 和 Z86 同网吗？", "K52.7 所在的网络接到 Z86 吗？"):
            self.both(question, "PEER_NOT_COVERED", net("TICK"))
            self.both(question, "QUERIES_RETURNED", net("TICK"), call("z", "part", ref="Z86"),
                      contains=('完整端点清单中没有器件 "Z86"',))
        for question in ("K52.7 连了多少？", "K52.7 接到哪些？", "K52.7 接到网络 IO4 的哪些引脚？"):
            self.both(question, "QUESTION_UNCLEAR", pin("K52", "7"))

    def test_truncation_including_source_or_target_outside_visible_rows(self):
        _pair(self.design, "A15", "more", "s-more", "p-more", "many",
              [(str(i), "clk", "TICK", [f"v{i}"]) for i in range(12)])
        self.selected = sample(self.root, self.design, 4)
        for q, src in (("K52.7 接到了哪些引脚？", pin("K52", "7")),
                       ("A15.0 接到器件 U27 吗？", pin("A15", "0"))):
            self.both(q, "TRUNCATED", src, net("TICK"), contains=("清单不完整", "10/16"),
                      excludes=("已列全", "没有器件", "同属网络", '"U27"'))
        self.both("K52.7 连接哪些器件？", "TARGET_NOT_COVERED", net("TICK"), excludes=("已列全",))

    def test_inconsistent_complete_net_cannot_omit_origin(self):
        snap = self.selected.snapshot
        original = snap.query

        def drop(req):
            reply = original(req)
            if req["op"] == "net":
                data = reply["data"]
                data["endpoints"] = [e for e in data["endpoints"] if e["ref"] != "K52"]
                data.update(pinCount=len(data["endpoints"]), padCount=sum(len(e["pads"]) for e in data["endpoints"]))
            return reply

        with patch.object(snap, "query", drop):
            self.both("K52.7 接哪些脚？", "CONTRADICTION", pin("K52", "7"), net("TICK"), excludes=("已列全",))

    def test_local_role_check_is_guarded_and_does_not_supply_answer_data(self):
        snap = self.selected.snapshot
        original = snap.query

        def bad_role(req):
            if req["op"] == "part":
                raise RuntimeError("private message")
            return original(req)

        with patch.object(snap, "query", bad_role):
            out = self.ask("K52.7 接 U27 吗？", response(pin("K52", "7")), cite(0))
            self.stopped(out, "TOOL_ERROR")
            self.assertNotIn("private message", display(out))

        def escalate(req):
            reply = original(req)
            if req["op"] == "net":
                reply["limitations"]["write"] = True
            return reply

        with patch.object(snap, "query", escalate):
            self.stopped(self.ask("K52.7 接 IO4 吗？", response(pin("K52", "7")), cite(0)), "SOURCE_LIMITS")
        self.both("K52.7 接 U27 吗？", "NET_NOT_COVERED", pin("K52", "7"), call("p", "part", ref="U27"),
                  excludes=("sku-dev1",))
        self.both("K52.7 接 TICK 和 GND 吗？", "TARGET_ROLE_AMBIGUOUS", pin("K52", "7"))

    def test_dynamic_query_then_only_cited_net_shown(self):
        def follow(messages):
            return response(net(result(messages)["facts"]["net"]))

        out = self.ask("K52.7 接到 U27 吗？", response(pin("K52", "7")), follow, cite(1))
        self.assertEqual((out.status, out.calls, out.rounds), ("COMPLETED", 2, 3))
        self.assertNotIn(out.cards[0].id, display(out))
        self.assertIn(out.cards[1].id, display(out))
        self.assertIn("raw.json#schematic/netlist", display(out))
        self.assertNotIn("raw.json", str(self.model.requests))
