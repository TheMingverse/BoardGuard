"""用户问题与所选卡片的对应关系。模拟模型发起合法查询，检查真实证据能否回答问题。"""

import json
import unittest

from tests.test_engineering_graph import _pair, _snapshot
from tests.test_readonly_qa import Base, call, final, point, response, result, sample


class CoverageTests(Base):
    def setUp(self):
        super().setUp()
        data = _snapshot("bench-two", "panel", "main", "layout", "r2")
        for ref, value, package in (("R18", "12kΩ", "0603"), ("R42", "36Ω", "0805"),
                                    ("C8", "10nF", None), ("L9", "33uH", "1210")):
            _pair(data, ref, "u" + ref, "s" + ref, "b" + ref, "device-" + ref,
                  [(n, "io", net, [ref + n]) for n, net in (
                      ("1", "CLK"), ("2", "DOUT9"), ("01", "CLK"), ("13", "SENSE_N"),
                      ("20", "VCC"), ("A1", "3V3"))])
            details = {"value": value, "manufacturerPart": "PN-" + ref}
            if package:
                details["footprintName"] = package
            data["schematic"][-1]["details"] = details
        self.design = data
        self.selected = sample(self.root, data, 3)

    def check(self, question, *queries, ok=False):
        steps = []
        fields = []
        for i, query in enumerate(queries):
            tool, arg, *rest = query
            if tool == "pin":
                args, field = dict(ref=arg, number=rest[0]), "net"
            elif tool == "net":
                args, field = dict(name=arg), "pinCount"
            else:
                args = dict(ref=arg)
                field = {"part": "part", "connections": "pinCount", "neighbors": "peerCount"}[tool]
            steps.append(response(call(str(i), tool, **args)))
            fields.append(field)
        out = self.ask(question, *steps, final(*fields))
        self.assertEqual(out.calls, len(queries))
        self.assertTrue(all(c.status == "OK" for c in out.cards))
        self.assertEqual(len(out.cards), len(queries))
        self.assertEqual(out.status, "COMPLETED" if ok else "INSUFFICIENT_EVIDENCE",
                         (question, queries, out.reason, out.text[:150]))
        if not ok:
            self.assertFalse(out.points)
        return out

    def test_component_value_aliases_need_actual_field(self):
        for ref, label, value in (("R18", "阻值", "12kΩ"), ("C8", "电容量", "10nF"),
                                  ("C8", "容值", "10nF"), ("L9", "电感值", "33uH"),
                                  ("R42", "电阻值", "36Ω"), ("R42", "Value", "36Ω")):
            with self.subTest(ref=ref, label=label):
                q = f"请查一下 {ref} 的{label}是多少？"
                self.check(q, ("pin", ref, "1"))
                self.assertIn(value, self.check(q, ("part", ref), ok=True).text)

    def test_binding_attributes_to_exact_subject(self):
        self.check("R18 的封装和 C8 的容值？", ("part", "C8"), ("part", "R18"), ok=True)
        self.check("R18 的容值和 C8 的封装？", ("part", "C8"), ("part", "R18"))
        self.check("R18 的阻值和 R42 的料号", ("pin", "R18", "1"), ("part", "R42"))
        self.check("R18 和 R42 的阻值", ("part", "R42"), ("net", "CLK"))
        self.check("R18 和 R42 的阻值", ("part", "R42"), ("part", "R18"), ok=True)
        # 正式采集要求已绑定器件有封装。用超长标题触发原有裁剪，保证型号可见但封装证据缺失。
        self.design["schematic"][2]["details"]["footprintName"] = "封装" * 70
        self.selected = sample(self.root, self.design, 4)
        missing = self.check("C8 的型号和封装", ("part", "C8"))
        self.assertEqual(missing.cards[0].facts["manufacturerPart"], "PN-C8")
        self.assertIsNone(missing.cards[0].facts["footprintName"])
        self.check("R42 的型号和封装", ("part", "R42"), ok=True)

    def test_actual_selected_card_only(self):
        def cite_net(messages):
            return response(content=json.dumps({"points": [point(result(messages), "pinCount")]}))

        out = self.ask("R42 的阻值？", response(call("a", "part", ref="R42"), call("b", "net", name="CLK")),
                       cite_net)
        self.assertEqual((out.status, out.calls), ("INSUFFICIENT_EVIDENCE", 2))
        self.assertNotIn("36Ω", out.text)
        self.assertFalse(out.points)

    def test_ordinal_pin_forms(self):
        for question, n in (("C8 的第二脚接到哪里？", "2"), ("C8 的 2 号管脚网名？", "2"),
                            ("C8 的第十三引脚有几个焊盘？", "13"), ("C8 引脚二十连到哪个网？", "20"),
                            ("C8 pin 2 net?", "2"), ("What net is pin 13 of C8 on?", "13"),
                            ("C8 的第２脚", "2"), ("C8 的第二个引脚接到哪儿？", "2"),
                            ("C8 second pin", "2"), ("C8 PIN2 net", "2"), ("C8 2nd pin", "2"),
                            ("C8 pin two", "2"), ("C8.A1 接哪个网", "A1"), ("C8.01 接哪个网", "01")):
            with self.subTest(question=question):
                self.check(question, ("pin", "C8", "1"))
                self.check(question, ("pin", "C8", n), ok=True)

    def test_pin_number_and_component_must_come_from_same_endpoint(self):
        q = "R18 第二脚和 R42 第一脚接哪个网？"
        self.check(q, ("pin", "R18", "1"), ("pin", "R42", "2"))
        self.check(q, ("pin", "R18", "2"), ("pin", "R42", "1"), ok=True)
        self.check("R18 的第一脚、第二脚", ("pin", "R18", "1"))
        self.check("R18 的第一脚、第二脚", ("connections", "R18"), ok=True)
        self.check("R18 的第二脚有几个焊盘？", ("net", "DOUT9"), ok=True)

    def test_exact_network_and_enumeration_scope(self):
        for name in ("CLK", "DOUT9", "VCC", "SENSE_N", "3V3"):
            with self.subTest(name=name):
                q = f"{name}接了哪些器件？"
                other = "CLK" if name != "CLK" else "SENSE_N"
                self.check(q, ("net", other))
                self.check(q, ("connections", "C8"))
                self.check(q, ("net", name), ok=True)
        self.check("网络 CLK 有多少引脚？", ("pin", "R42", "1"))
        self.check("网络 CLK 有多少引脚？", ("net", "CLK"), ok=True)
        self.check("clk 接了哪些器件", ("net", "CLK"))
        self.check("CLK 和 VCC 分别接了哪些器件？", ("net", "CLK"))
        self.check("CLK 和 VCC 分别接了哪些器件？", ("net", "CLK"), ("net", "VCC"), ok=True)

    def test_premise_can_be_wrong_even_if_it_looks_like_a_designator(self):
        for q in ("R18 的第二脚接 VCC 吗？", "R18.2 是否接到 CLK？", "R18 的 2 脚在 SDA7 上对吗？",
                  "R18 pin 2 connected to NET1?", "R18 的第二脚是 CLK 吗？", "R18 第二脚的网络是 SDA7 吗？"):
            with self.subTest(question=q):
                self.check(q, ("pin", "R18", "1"))
                out = self.check(q, ("pin", "R18", "2"), ok=True)
                self.assertIn("DOUT9", out.text)
                self.check(q, ("connections", "R18"), ok=True)

    def test_multiple_questions_cannot_hide_an_independent_network(self):
        q = "R18 的第二脚接 CLK 吗？VCC 接了哪些器件？"
        self.check(q, ("pin", "R18", "2"))
        self.check(q, ("pin", "R18", "2"), ("net", "CLK"))
        self.check(q, ("pin", "R18", "2"), ("net", "VCC"), ok=True)
        q = "R42 的阻值和第二脚的网名"
        self.check(q, ("part", "R42"))
        self.check(q, ("pin", "R42", "2"))
        self.check(q, ("part", "R42"), ("connections", "R42"), ok=True)

    def test_unknown_or_unavailable_property_does_not_pass(self):
        for q in ("R18 的额定功率？", "C8 的耐压和容值是多少？", "R42 的温漂？", "请评估 C8 的寿命",
                  "R18 的阻值和成本？", "R18 的阻值，C8 能耐多少伏？", "C8 的阻值"):
            with self.subTest(question=q):
                self.check(q, ("part", "C8"), ("part", "R18"), ("part", "R42"))
        self.check("R42 的型号", ("part", "R42"), ok=True)
        self.check("R42 的型号", ("pin", "R42", "2"))

    def test_network_list_and_an_individual_endpoint_are_distinct(self):
        self.check("C8 第二脚接了哪些器件？", ("pin", "C8", "2"))
        self.check("C8 第二脚接了哪些器件？", ("net", "DOUT9"), ok=True)
        self.check("C8 第二脚接了哪些器件？", ("pin", "C8", "2"), ("net", "CLK"))
        self.check("C8 的全部引脚", ("part", "C8"))
        self.check("C8 的全部引脚", ("connections", "C8"), ok=True)
        self.check("C8 有几个引脚", ("part", "C8"), ok=True)
        self.check("C8 和 L9 的第二脚接哪个网？", ("pin", "C8", "2"))
        self.check("C8 和 L9 的第二脚接哪个网？", ("net", "DOUT9"), ok=True)

    def test_unrelated_cards_and_matching_names_do_not_fill_a_gap(self):
        # 相同字符串可以同时充当位号、网名和属性值。
        data = _snapshot("other", "b", "s", "p", "r")
        _pair(data, "D7", "du", "ds", "dp", "led", [("A", "out", "CLK", ["a"])])
        _pair(data, "Q5", "qu", "qs", "qp", "fet", [("G", "gate", "D7", ["g"])])
        data["schematic"][1]["details"] = {"value": "D7"}
        self.selected = sample(self.root, data, 4)
        self.check("D7 的料号", ("net", "D7"), ("part", "Q5"))
        self.check("D7 的料号", ("part", "D7"), ok=True)
        self.check("网络 D7 连接了哪些器件", ("neighbors", "D7"), ("net", "CLK"))
        self.check("网络 D7 连接了哪些器件", ("net", "D7"), ok=True)
        self.check("D7 的标注值", ("part", "D7"), ("part", "Q5"))

    def test_omitted_subjects_and_prefixes(self):
        self.check("电容 C8 的 1、2 脚各接哪个网？", ("pin", "C8", "2"))
        self.check("电容 C8 的 1、2 脚各接哪个网？", ("connections", "C8"), ok=True)
        self.check("电阻 R18 的两脚接到哪里？", ("pin", "R18", "1"))
        self.check("电阻 R18 的两脚接到哪里？", ("pin", "R18", "2"))
        self.check("电阻 R18 的两脚接到哪里？", ("connections", "R18"), ok=True)
        self.check("电阻 R18 的第二个脚是否属于 VCC 网络？", ("pin", "R18", "2"), ok=True)
        self.check("CLK 上有哪些器件？", ("net", "DOUT9"))
        self.check("CLK 上有哪些器件？", ("net", "CLK"), ok=True)
        self.check("电阻 R18 的阻值是多少，另外 VCC 接了哪些器件？", ("part", "R18"))
        self.check("电阻 R18 的阻值是多少，另外 VCC 接了哪些器件？", ("part", "R18"), ("net", "VCC"), ok=True)

    def test_unknown_scope_and_missing_value(self):
        self.selected = self.other
        self.check("X7 的 Value", ("part", "X7"))
        self.check("X7 的料号", ("part", "X7"), ok=True)
        self.check("X7 的第十一脚有几个焊盘", ("pin", "X7", "11"), ok=True)
        self.check("X7 的第十二脚有几个焊盘", ("pin", "X7", "11"))
        out = self.check("X7 的绝缘等级", ("part", "X7"))
        self.assertEqual(out.reason, "QUESTION_UNCLEAR")
        self.assertIn("无法可靠识别", out.text)

    def test_partial_chain_cannot_stand_in_for_peer_and_net(self):
        q = "C8 第二脚接哪个网，另一端器件还和谁共网？"
        self.check(q, ("pin", "C8", "2"))
        self.check(q, ("pin", "C8", "2"), ("net", "DOUT9"), ("neighbors", "C8"))
        self.check("C8 的引脚和相邻器件？", ("connections", "C8"))
        self.check("C8 的引脚和相邻器件？", ("neighbors", "C8"), ("connections", "C8"), ok=True)


if __name__ == "__main__":
    unittest.main()
