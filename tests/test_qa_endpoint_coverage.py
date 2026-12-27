"""G-3.2f-2 引脚连接关系的证据范围专项回归。"""

import json
import unittest

from boardguard.desktop.qa_dialog import _answer_rows
from tests.test_engineering_graph import _pair, _snapshot
from tests.test_readonly_qa import Base, call, final, result, response, sample


def cite(*indices):
    def reply(messages):
        return response(content=json.dumps({
            "cite": [result(messages, i)["id"] for i in indices],
        }, ensure_ascii=False))
    return reply


class EndpointCoverageTests(Base):
    def setUp(self):
        super().setUp()
        data = _snapshot("endpoint", "board", "schematic", "page", "pcb")
        _pair(data, "J14", "u-j14", "s-j14", "p-j14", "header", [
            ("1", "one", "VDD", ["j14-1"]),
            ("3", "three", "SYNC", ["j14-3"]),
        ])
        _pair(data, "R78", "u-r78", "s-r78", "p-r78", "resistor", [
            ("1", "one", "VDD", ["r78-1"]),
            ("3", "three", "SYNC", ["r78-3"]),
        ])
        _pair(data, "TP9", "u-tp9", "s-tp9", "p-tp9", "testpoint", [
            ("1", "one", "OUT", ["tp9-1"]),
            ("3", "three", "OUT", ["tp9-3"]),
        ])
        self.selected = sample(self.root, data, 4)

    def ask_old(self, question, *tools):
        fields = ["net" if tool[0] == "pin" else "pinCount" for tool in tools]
        batch = response(*(call(str(i), tool[0], **tool[1]) for i, tool in enumerate(tools)))
        return self.ask(question, batch, final(*fields))

    def ask_new(self, question, *tools):
        def calls(messages):
            return cite(*range(len(tools)))(messages)
        batch = response(*(call(str(i), tool[0], **tool[1]) for i, tool in enumerate(tools)))
        return self.ask(question, batch, calls)

    def assert_desktop_contains(self, output, *terms):
        text = "\n".join(value for _, value in _answer_rows(output))
        for term in terms:
            self.assertIn(term, text)
        return text

    def test_endpoint_questions_reject_single_pin_under_both_protocols(self):
        for question in ("J14 第3脚连了哪些引脚？", "J14 第3脚连接哪些管脚？",
                         "J14 第3脚接到哪些器件？", "J14 第3脚接到哪些器件的哪些脚？"):
            for ask in (self.ask_old, self.ask_new):
                with self.subTest(question=question, protocol=ask.__name__):
                    out = ask(question, ("pin", {"ref": "J14", "number": "3"}))
                    self.assertEqual((out.status, out.reason), ("INSUFFICIENT_EVIDENCE", "NET_NOT_COVERED"))
                    self.assertFalse(out.points)
                    self.assert_desktop_contains(out, "缺少所问网络的端点清单", "网名为 \"SYNC\"")

    def test_endpoint_list_completes_only_with_exact_net_rows(self):
        for question in ("J14 第3脚连了哪些引脚？", "J14 第3脚接到哪些器件？"):
            for ask in (self.ask_old, self.ask_new):
                with self.subTest(question=question, protocol=ask.__name__):
                    out = ask(question, ("pin", {"ref": "J14", "number": "3"}),
                             ("net", {"name": "SYNC"}))
                    self.assertEqual((out.status, out.reason), ("COMPLETED", "QUERIES_RETURNED"))
                    self.assertIn('"R78" 脚 "3"', out.text)

    def test_named_net_and_pad_count_remain_single_pin_questions(self):
        for question, field, phrase in (
                ("J14 第3脚连到了哪个网络？", "net", '网名为 "SYNC"'),
                ("J14 第3脚有几个实体焊盘？", "net", "对应 1 个实体焊盘"),
                ("J14 第3脚是接地吗？", "net", "并非 GND")):
            for out in (
                    self.ask_old(question, ("pin", {"ref": "J14", "number": "3"})),
                    self.ask_new(question, ("pin", {"ref": "J14", "number": "3"}))):
                with self.subTest(question=question):
                    self.assertEqual((out.status, out.reason), ("COMPLETED", "QUERIES_RETURNED"))
                    self.assertIn(phrase, out.text)

    def test_explicit_device_requires_target_row_and_distinguishes_absence(self):
        for ask in (self.ask_old, self.ask_new):
            missing = ask("J14 第3脚接到 R78 吗？", ("pin", {"ref": "J14", "number": "3"}))
            self.assertEqual((missing.status, missing.reason), ("INSUFFICIENT_EVIDENCE", "NET_NOT_COVERED"))
            present = ask("J14 第3脚接到 R78 吗？", ("pin", {"ref": "J14", "number": "3"}),
                          ("net", {"name": "SYNC"}))
            self.assertEqual((present.status, present.reason), ("COMPLETED", "QUERIES_RETURNED"))
            absent = ask("J14 第3脚接到 TP9 吗？", ("pin", {"ref": "J14", "number": "3"}),
                         ("net", {"name": "SYNC"}))
            self.assertEqual((absent.status, absent.reason), ("INSUFFICIENT_EVIDENCE", "TARGET_NOT_CONNECTED"))
            self.assertIn('"R78" 脚 "3"', absent.text)

    def test_same_name_part_and_net_stops_for_role_clarification(self):
        data = _snapshot("same-name", "board", "schematic", "page", "pcb")
        _pair(data, "J14", "u-j", "s-j", "p-j", "header", [("3", "three", "D7", ["j"])] )
        _pair(data, "D7", "u-d", "s-d", "p-d", "led", [("1", "one", "D7", ["d"])] )
        self.selected = sample(self.root, data, 5)
        for ask in (self.ask_old, self.ask_new):
            out = ask("J14 第3脚接到 D7 吗？", ("pin", {"ref": "J14", "number": "3"}))
            self.assertEqual((out.status, out.reason), ("INSUFFICIENT_EVIDENCE", "TARGET_ROLE_AMBIGUOUS"))
            self.assert_desktop_contains(out, "同时可能是器件或网名", '网名为 "D7"')


if __name__ == "__main__":
    unittest.main()
