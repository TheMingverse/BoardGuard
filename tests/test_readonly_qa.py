"""G-3.2b 离线问答。替换模型，不替换 EngineeringSnapshot、磁盘复核或图查询。"""

from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from boardguard.adapters.engineering_snapshot import EngineeringSnapshot, _session
from boardguard.adapters.openai_compatible import parse_chat_completion_response
from boardguard.core.engineering_graph import EngineeringGraph
from boardguard.workflow.overview import read_overview
from boardguard.workflow.readonly_qa import Selection, run_readonly_qa, tool_definitions
from tests.test_engineering_graph import _heater, _pair, _sensor
from tests.test_engineering_snapshot import make_fixture
from tests.test_readonly_qa_fixture import sample


def call(cid, tool, raw=None, **args):
    return dict(id=cid, type="function", function=dict(
        name=tool, arguments=json.dumps(args, ensure_ascii=False) if raw is None else raw))


def response(*calls, content=None):
    return dict(finish_reason="tool_calls" if calls else "stop",
                message=dict(role="assistant", tool_calls=list(calls), content=content))


def result(messages, index=-1):
    return json.loads([m["content"] for m in messages if m["role"] == "tool"][index])


def point(card, name, **changes):
    item = dict(id=card["id"], tool=card["tool"], field=name,
                value=card["facts"][name], explanation=card["notes"][0])
    item.update(changes)
    return item


def final(*names):
    def reply(messages):
        items = [point(result(messages, i), name) for i, name in enumerate(names)]
        return response(content=json.dumps(dict(points=items), ensure_ascii=False))
    return reply


class Model:
    """记录全部有效载荷。动态步骤只能看到 chat_completions 收到的消息。"""

    def __init__(self, *steps):
        self.steps = iter(steps)
        self.requests = []

    def chat_completions(self, messages, tools, *, timeout):
        self.requests.append(deepcopy(dict(messages=messages, tools=tools, timeout=timeout)))
        step = next(self.steps)
        if isinstance(step, Exception):
            raise step
        return step(messages) if callable(step) else step


class Base(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.selected = sample(self.root, _sensor())
        self.other = sample(self.root, _heater(), 2)
        self.assertIsInstance(self.selected.snapshot.graph, EngineeringGraph)

    def ask(self, question, *steps, **kw):
        self.model = Model(*steps)
        return run_readonly_qa(question, current=lambda: self.selected, model_client=self.model, **kw)

    def stopped(self, out, reason):
        self.assertEqual(out.reason, reason, out)
        self.assertNotIn(out.status, ("COMPLETED", "PARTIAL"))
        self.assertEqual((out.cards, out.evidence, out.points), ((), {}, ()))
        self.assertIs(out.write, False)


def trace_example(test):
    """先查脚，再从结果取网名查端点，再从端点选另一器件查相邻关系。"""
    def network(messages):
        name = result(messages)["facts"]["net"]
        return response(call("get_net", "net", name=name))

    def adjacent(messages):
        ref = next(row["ref"] for row in result(messages)["rows"] if row["ref"] != "X7")
        return response(call("get_neighbors", "neighbors", ref=ref))

    return test.ask("X7 的 A 脚连到哪个网，另一端器件还和谁共网？",
                    response(call("get_pin", "pin", ref="X7", number="A")),
                    network, adjacent, final("net", "pinCount", "peerCount"))


class WorkflowTests(Base):
    def test_normalized_client_response_and_catalog(self):
        def normalized(message):
            body = json.dumps(dict(choices=[message]))
            return parse_chat_completion_response(body, "offline", None)

        model_reply = normalized(response(call("c", "part", ref="X7")))
        out = self.ask("X7 的标注值和采购料号？", model_reply, lambda m: normalized(final("value")(m)))
        self.assertEqual((out.status, out.rounds, out.calls), ("COMPLETED", 2, 1))
        self.assertIn("sku-probe", out.text)
        self.assertEqual(out.points[0].value, "25 mV")
        self.assertNotIn(out.points[0].explanation, out.text)
        self.assertIn("已保存", out.notice)
        self.assertIn("导通", out.notice)
        self.assertFalse(out.live or out.write)
        self.assertEqual(self.model.requests[0]["messages"][1], dict(role="user", content="X7 的标注值和采购料号？"))
        functions = [tool["function"] for tool in self.model.requests[0]["tools"]]
        self.assertEqual({f["name"] for f in functions},
                         {"stats", "part", "connections", "pin", "net", "neighbors", "unbound", "reverse"})
        self.assertTrue(all(f["parameters"]["additionalProperties"] is False for f in functions))
        functions.clear()
        self.assertEqual(len(tool_definitions()), 8)

    def test_three_dependent_queries_and_replay(self):
        out = trace_example(self)
        self.assertEqual(out.status, "COMPLETED")
        self.assertEqual([c.tool for c in out.cards], ["pin", "net", "neighbors"])
        self.assertEqual([p.value for p in out.points], ["DATA", 2, 2])
        self.assertIn("TP90", out.text)
        self.assertIn("MON", out.text)
        self.assertEqual(out.cards[1].facts["padCount"], 3)
        self.assertEqual(out.cards[2].query["ref"], "AMP8")
        self.assertEqual(len(self.model.requests), 4)
        for i, card in enumerate(out.cards, 1):
            entry = out.evidence[card.id]
            self.assertEqual((entry.generation, entry.scope), (1, self.selected.snapshot.scope))
            self.assertEqual((entry.round, entry.request["op"]), (i, card.tool))
            reply = self.selected.snapshot.graph.query(entry.request, current_scope=entry.scope)
            self.assertEqual(tuple(reply["evidence"]), entry.sources)
            self.assertEqual(reply["status"], "OK")
            self.assertEqual(entry.call_id, self.model.requests[i]["messages"][-1]["tool_call_id"])
        entry = out.evidence[out.cards[0].id]
        self.assertEqual(entry.request, dict(op="pin", ref="X7", number="A"))
        # 复核正式采集的网表指针、文件行号、实际原生焊盘及相邻双方的独立端点。
        self.assertIn("raw.json#schematic/netlist/components/u-0/pinInfoMap/A", entry.locations["facts.pin"])
        self.assertTrue(any(".esch2#L" in s for s in entry.locations["facts.pin"]))
        pad = entry.locations["facts.pads.1"]
        self.assertIn("raw.json#pcb/0/pads/1", pad)
        self.assertTrue(any(".epcb2#L" in s for s in pad))
        raw = json.loads((self.selected.snapshot.archive / "raw.json").read_bytes())
        self.assertEqual(raw["pcb"][0]["pads"][1]["id"], "chip-aright")
        peer = out.evidence[out.cards[2].id].locations
        self.assertIn("raw.json#schematic/netlist/components/u-1/pinInfoMap/out",
                      peer["rows.0.sharedNets.0.source"])
        self.assertIn("raw.json#schematic/netlist/components/u-2/pinInfoMap/x",
                      peer["rows.0.sharedNets.0.peer"])

    def test_formal_overview_to_qa_with_mocked_capture_only(self):
        path, mock_cli = make_fixture(self.root / "多文档工程")
        with (patch.object(_session, "resolve_cli", return_value="mock"),
              patch.object(_session, "_execute", mock_cli),
              patch("boardguard.adapters.engineering_snapshot._files.get_default_archive_root",
                    return_value=self.root / "采集归档")):
            view = read_overview(path)
            self.selected = Selection(path, view.snapshot, 3)
            self.assertEqual(mock_cli.owner["status"], "closed")
            count = len(mock_cli.calls)
            out = self.ask("X7 的 A 脚网名和焊盘数", response(call("i", "pin", ref="X7", number="A")),
                           final("net"))
            self.assertEqual(out.status, "COMPLETED")
            self.assertEqual(out.cards[0].facts["padCount"], 2)
            self.assertEqual(out.points[0].value, "信号")
            self.assertEqual(len(mock_cli.calls), count)
            trace = out.evidence[out.points[0].id]
            self.assertTrue(any("raw.json#schematic/netlist" in x for x in trace.locations["facts.pin"]))
            self.assertTrue(any(".epcb2#L" in x for x in trace.locations["facts.pads.1"]))
            for hidden in ("raw.json", "calls.json", ".epcb2", ".esch2", "p0pad0", str(path)):
                self.assertNotIn(hidden, str(self.model.requests))

    def test_two_valid_orders_and_batch_call_ids(self):
        for order in (("connections", "neighbors"), ("neighbors", "connections")):
            fields = {"connections": "pinCount", "neighbors": "peerCount"}
            out = self.ask("X7 有哪些引脚和相邻器件？",
                           response(*(call(k, k, ref="X7") for k in order)), final(*(fields[k] for k in order)))
            self.assertEqual((out.status, out.rounds, out.calls), ("COMPLETED", 2, 2))
            self.assertEqual([c.tool for c in out.cards], list(order))
            self.assertIn("AMP8", out.text)
            self.assertIn("V-", out.text)
            history = self.model.requests[1]["messages"]
            self.assertEqual([m["tool_call_id"] for m in history[-2:]], list(order))
            self.assertEqual([v["id"] for v in history[-3]["tool_calls"]], list(order))
            self.assertEqual([r["net"] for c in out.cards if c.tool == "connections" for r in c.rows],
                             ["DATA", "V-", ""])

    def test_second_project_reuses_ids_but_different_answers(self):
        self.selected = self.other
        out = self.ask("热区/一网络的端点和 X7 的采购料号？",
                       response(call("t", "net", name="热区/一")),
                       response(call("x", "part", ref="X7")), final("pinCount", "part"))
        self.assertEqual(out.status, "COMPLETED")
        self.assertIn("加热片-东", out.text)
        self.assertIn("sku-jumper", out.text)
        self.assertNotIn("sku-probe", out.text)
        self.assertEqual(out.cards[0].rows[0]["number"], "11")

    def test_stats_and_unbound_no_implicit_pairing(self):
        out = self.ask("板上对象的统计和未关联项？", response(call("s", "stats"), call("u", "unbound")),
                       final("linked", "unboundCount"))
        self.assertEqual(out.status, "COMPLETED")
        self.assertEqual(out.cards[0].facts, dict(schRaw=4, pcbCount=4, linked=3, pins=9, pads=10,
                                                 namedNets=3, emptyNetPads=2, schUnbound=1, pcbUnbound=1))
        self.assertEqual(out.cards[1].rows, [dict(side="schematic", ref=None), dict(side="pcb", ref="LOGO")])
        self.assertNotIn("mark", out.text)

    def test_distinct_missing_unbound_and_empty_net(self):
        for tool, args, reason in (("part", {"ref": "Q404"}, "NO_SUCH_COMPONENT"),
                                   ("part", {"ref": "x7"}, "NO_SUCH_COMPONENT"),
                                   ("pin", dict(ref="X7", number="01"), "NO_SUCH_PIN"),
                                   ("net", dict(name="data"), "NO_SUCH_LINKED_NET"),
                                   ("part", dict(ref="LOGO"), "NO_UID")):
            with self.subTest(reason=reason):
                out = self.ask("请核对对象", response(call("c", tool, **args)),
                               final("bound" if reason == "NO_UID" else "found"))
                self.assertEqual(out.status, "INSUFFICIENT_EVIDENCE")
                self.assertEqual(out.cards[0].reason, reason)
                self.assertIn("未绑定" if reason == "NO_UID" else "未找到", out.text)
        out = self.ask("X7 的 C 脚接到什么网络？", response(call("c", "pin", ref="X7", number="C")), final("net"))
        self.assertEqual(out.cards[0].reason, "NET_NAME_EMPTY")
        self.assertEqual(out.points[0].value, "")
        self.assertIn("无法据此判定", out.points[0].explanation)

    def test_wrong_premise_show_only_actual_net(self):
        out = self.ask("X7 的 A 脚在 MON 上对吗？", response(call("a", "pin", ref="X7", number="A")), final("net"))
        self.assertEqual(out.status, "COMPLETED")
        self.assertIn("DATA", out.text)
        self.assertNotIn("MON", out.text)

    def test_reverse_component_and_second_pad(self):
        def reverse(messages):
            component, pad = [result(messages, i)["handles"][-1] for i in (0, 1)]
            return response(call("r1", "reverse", handle=component), call("r2", "reverse", handle=pad))

        out = self.ask("反查 X7 和 A 脚的第二个焊盘", response(call("x", "part", ref="X7"),
                       call("a", "pin", ref="X7", number="A")), reverse, final("part", "padCount", "ref", "net"))
        self.assertEqual((out.status, out.calls), ("COMPLETED", 4))
        for i, pcb_id in enumerate(("chip-a", "chip-aright")):
            back = out.evidence[out.cards[i + 2].id]
            self.assertEqual(back.derived_from, out.cards[i].id)
            self.assertEqual(back.request, {"op": "reverse", "pcbId": pcb_id})
        self.assertEqual(out.cards[1].facts, out.cards[3].facts)
        self.assertNotIn("right", json.dumps(self.model.requests))
        old_handle = out.cards[1].handles[-1]
        for target in (self.selected, self.other):
            self.selected = target
            out = self.ask("反查", response(call("r", "reverse", handle=old_handle)))
            self.stopped(out, "UNKNOWN_HANDLE")
            self.assertEqual(out.calls, 0)

    def test_large_network_and_nested_lists(self):
        data = _heater()
        _pair(data, "U1", "u11", "sch11", "pcb11", "matrix",
              [(str(i), "IN", "BUS", [f"pad{i}"]) for i in range(1001)])
        for i in range(12):
            _pair(data, f"D{i}", f"a{i}", f"b{i}", f"c{i}", "d", [("1", "IO", "BUS", [f"d{i}"])])
        self.selected = sample(self.root, data, 3)
        out = self.ask("列出 BUS 端点、U1 引脚与相邻器件", response(call("b", "net", name="BUS")),
                       response(call("u", "connections", ref="U1"), call("v", "neighbors", ref="U1")),
                       final("pinCount", "pinCount", "peerCount"))
        self.assertEqual(out.status, "PARTIAL")
        self.assertEqual([c.total for c in out.cards], [1013, 1001, 12])
        for card in out.cards:
            self.assertTrue(card.truncated)
            self.assertEqual(card.shown, len(card.rows))
            self.assertLessEqual(card.shown, 10)
            self.assertLessEqual(len(card.payload().encode("utf8")), 4096)
        self.assertIn("10/1013", out.text)
        self.assertIn("部分数据已省略", out.text)

    def test_nested_pad_and_shared_network_limits(self):
        data = _heater()
        _pair(data, "K2", "new-a", "sch-k2", "pcb-k2", "single",
              [("0", "io", "SHARED", [f"c-{i}" for i in range(9)])] +
              [(str(i), "io", f"N{i}", [f"d-{i}"]) for i in range(1, 10)])
        _pair(data, "K3", "new-b", "sch-k3", "pcb-k3", "multi",
              [(str(i), "io", f"N{i}", [f"e-{i}"]) for i in range(1, 10)])
        self.selected = sample(self.root, data, 3)
        out = self.ask("K2 的 0 脚有几个焊盘，和 K3 共用多少网络？",
                       response(call("n", "neighbors", ref="K2"), call("p", "pin", ref="K2", number="0")),
                       final("peerCount", "padCount"))
        self.assertEqual(out.status, "PARTIAL")
        peers, pin = out.cards
        self.assertTrue(peers.truncated and pin.truncated)
        self.assertEqual((len(pin.handles), pin.facts["padCount"]), (4, 9))
        self.assertEqual((len(peers.rows[0]["sharedNets"]), peers.rows[0]["sharedNetCount"]), (5, 9))

    def test_long_fields_and_multibyte_limit(self):
        data = _sensor()
        for side, key in (("schematic", "pins"), ("pcb", "pads")):
            for row in data[side]:
                for end in row[key] or []:
                    if end["net"] == "DATA":
                        end["net"] = "过长" * 2000
        _pair(data, "V1", "big", "long", "longer", "multi",
              [(str(i) + "字" * 120, "IO", "网" * 120, [f"node-{i}"]) for i in range(20)])
        self.selected = sample(self.root, data, 3)
        out = self.ask("列出引脚", response(call("u", "connections", ref="V1"),
                       call("x", "pin", ref="X7", number="A")), final("pinCount", "padCount"))
        self.assertEqual(out.status, "PARTIAL")
        self.assertLess(out.cards[0].shown, 10)
        self.assertGreater(out.cards[0].shown, 0)
        self.assertIsNone(out.cards[1].facts["net"])
        self.assertEqual(out.cards[1].facts["netState"], "NAMED")
        self.assertNotIn("过长", str(self.model.requests))
        self.assertIn('"X7" 的脚 "A" 网名为 未知或已隐藏', out.text)
        self.assertNotIn('"X7" 的脚 "A" 网名为空', out.text)


if __name__ == "__main__":
    unittest.main()
