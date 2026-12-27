"""从正式采集到最终回答逐级核对限制，不给声明快照补签身份。"""

from dataclasses import asdict, replace
import json
from unittest.mock import patch

from boardguard.adapters.engineering_snapshot import EngineeringSnapshot
from boardguard.workflow import readonly_qa
from tests.test_readonly_qa import Base, call, final, response, result
from tests.test_readonly_qa_fixture import local_sample


class SourceTests(Base):
    def setUp(self):
        super().setUp()
        self.strict = self.selected
        self.local = local_sample(self.root)

    def verify(self, out, mode, status="COMPLETED"):
        self.assertEqual(out.status, status, out)
        self.assertFalse(out.write or out.live)
        self.assertTrue(out.cards)
        self.assertEqual(out.limitations["mode"], mode)
        self.assertIn("未核实实际采购物料", out.text)
        self.assertIn("BOM", out.notice)
        self.assertIn("库存", out.notice)
        self.assertIn("工程写入", out.text)
        if mode == "LOCAL_ONLY":
            self.assertIn("外部器件库来源未知", out.text)
            self.assertIn("仅限本地", out.notice)
        messages = self.model.requests[-1]["messages"]
        self.assertIn(mode, messages[0]["content"])
        self.assertEqual(len([m for m in messages if m["role"] == "tool"]), len(out.cards))
        for i, card in enumerate(out.cards):
            trace = out.evidence[card.id]
            core = self.selected.snapshot.query(trace.request)
            expected = core["limitations"]
            self.assertEqual(expected["mode"], mode)
            self.assertEqual(expected["localIdentity"], "VERIFIED_LINKS" if card.status == "OK" else "UNKNOWN")
            external = "MATCHED_DECLARATION" if mode == "STRICT" and card.status == "OK" else "UNKNOWN"
            self.assertEqual(expected["externalSource"], external)
            self.assertEqual(expected["procurementIdentity"], "UNKNOWN")
            for key in ("write", "replace", "purchase", "bom", "pcbSync", "electrical"):
                self.assertIs(expected[key], False)
            self.assertEqual(trace.basis, core["basis"])
            self.assertEqual(trace.limitations, expected)
            self.assertEqual(card.limitations, expected)
            self.assertEqual(result(messages, i)["limitations"], expected)
            self.assertEqual(out.limitations, expected)
            self.assertLessEqual(len(card.payload().encode("utf-8")), 4096)
            self.assertIsNot(card.limitations, trace.limitations)
            self.assertIsNot(card.limitations, out.limitations)

    def test_direct_construction_even_with_the_same_captured_files_is_untrusted(self):
        for origin in (self.strict, self.local):
            s = origin.snapshot
            data = json.loads((s.archive / "snapshot.json").read_bytes())
            declared = EngineeringSnapshot(s.index, s.archive, s.manifest, data)
            self.assertTrue(declared.recheck(origin.path))
            self.assertEqual(declared.scope, s.scope)
            self.assertEqual(declared.query({"op": "stats"})["basis"], "CALLER_DECLARED_SNAPSHOT")
            self.selected = replace(origin, snapshot=declared)
            out = self.ask("统计", response(call("a", "stats")), final("linked"))
            self.stopped(out, "UNVERIFIED_SNAPSHOT")
            self.assertEqual(self.model.requests, [])
            self.assertIsNone(out.limitations)
            self.selected = origin
            ok = self.ask("统计", response(call("a", "stats")), final("linked"))
            self.verify(ok, data["sourceMode"])

    def test_declaration_without_mode_rejected_even_when_disk_matches(self):
        s = self.strict.snapshot
        data = json.loads((s.archive / "snapshot.json").read_bytes())
        del data["sourceMode"]
        declared = EngineeringSnapshot(s.index, s.archive, s.manifest, data)
        self.assertEqual(declared.query({"op": "stats"})["limitations"]["mode"], "DECLARED")
        self.assertTrue(declared.recheck(s.index))
        self.selected = replace(self.strict, snapshot=declared)
        out = self.ask("X7 的料号", response(call("q", "part", ref="X7")), final("part"))
        self.stopped(out, "UNVERIFIED_SNAPSHOT")
        self.assertFalse(self.model.requests)

    def test_skipped_miss_does_not_change_cited_record(self):
        def choose_second(messages):
            return final("part")([messages[-1]])

        out = self.ask("X7 的采购料号", response(call("a", "part", ref="Q99"),
                       call("b", "part", ref="X7")), choose_second)
        self.assertEqual(out.status, "COMPLETED")
        self.assertEqual(out.limitations, out.cards[1].limitations)
        self.assertEqual(out.cards[0].limitations["localIdentity"], "UNKNOWN")
        self.assertEqual(out.limitations["externalSource"], "MATCHED_DECLARATION")
        self.assertEqual(out.points[0].id, out.cards[1].id)
        self.assertIn("仅核对库来源声明", out.text)

    def test_all_link_queries_and_reverse_in_both_modes(self):
        for origin, mode, ref, net in ((self.local, "LOCAL_ONLY", "X1", "BUS"),
                                       (self.strict, "STRICT", "X7", "DATA")):
            self.selected = origin

            def reverse(messages):
                return response(call("r1", "reverse", handle=result(messages, 0)["handles"][0]),
                                call("r2", "reverse", handle=result(messages, 1)["handles"][0]))

            out = self.ask(f"反查 {ref} 和 A 脚的第一个焊盘",
                           response(call("a", "part", ref=ref), call("b", "pin", ref=ref, number="A")),
                           reverse, final("ref", "net", "ref", "net"))
            self.verify(out, mode)
            self.assertEqual(out.cards[3].facts["net"], net)
            self.assertEqual(out.evidence[out.cards[2].id].derived_from, out.cards[0].id)
            self.assertEqual(out.evidence[out.cards[3].id].derived_from, out.cards[1].id)
            out = self.ask(f"{ref} 的引脚和相邻器件？",
                           response(call("s", "connections", ref=ref), call("n", "neighbors", ref=ref)),
                           response(call("e", "net", name=net)), final("pinCount", "peerCount", "pinCount"))
            self.verify(out, mode)
            out = self.ask("统计和未绑定对象", response(call("s", "stats"), call("u", "unbound")),
                           final("linked", "unboundCount"))
            self.verify(out, mode)
            self.assertTrue(out.cards[1].rows)

    def test_local_value_hidden_material_and_privacy(self):
        self.selected = self.local
        for question, field, status in (("X1 的标注值", "value", "COMPLETED"),
                                         ("X1 的采购料号", "part", "INSUFFICIENT_EVIDENCE"),
                                         ("X1 的型号", "ref", "INSUFFICIENT_EVIDENCE")):
            out = self.ask(question, response(call("p", "part", ref="X1")), final(field))
            self.verify(out, "LOCAL_ONLY", status)
            self.assertEqual(out.cards[0].facts["value"], "33nF")
            self.assertIsNone(out.cards[0].facts["part"])
            self.assertNotIn("manufacturerPart", out.cards[0].facts)
            public = str(self.model.requests) + out.text + str(out.cards)
            for marker in ("fixture-stock", "hidden-", "22nF", "observations", "deviceSource",
                           "libraryUuid", "raw.json", "source.json", "calls.json", str(self.root)):
                self.assertNotIn(marker, public)
            self.assertNotIn("hidden-", str(asdict(out)))

    def test_strict_part_is_record_only(self):
        out = self.ask("X7 的采购料号", response(call("a", "part", ref="X7")), final("part"))
        self.verify(out, "STRICT")
        self.assertIn('工程记录料号 "sku-probe"', out.text)
        self.assertIn("仅核对库来源声明", out.notice)
        self.assertIn("替代兼容性", out.notice)
        out = self.ask("X7 的实际库存", response(call("a", "part", ref="X7")), final("part"))
        self.verify(out, "STRICT", "INSUFFICIENT_EVIDENCE")

    def test_misses_never_upgrade_unknown_identity(self):
        for origin, mode in ((self.strict, "STRICT"), (self.local, "LOCAL_ONLY")):
            self.selected = origin
            out = self.ask("Q99 的型号", response(call("m", "part", ref="Q99")), final("found"))
            self.verify(out, mode, "INSUFFICIENT_EVIDENCE")
            self.assertEqual(out.limitations["localIdentity"], "UNKNOWN")
            self.assertEqual(out.limitations["externalSource"], "UNKNOWN")
        self.selected = self.strict
        out = self.ask("LOGO", response(call("m", "part", ref="LOGO")), final("bound"))
        self.verify(out, "STRICT", "INSUFFICIENT_EVIDENCE")

    def test_local_truncation_and_corrupt_hidden_endpoint(self):
        self.selected = local_sample(self.root, 6, count=14)
        out = self.ask("BUS网络接了哪些器件？", response(call("e", "net", name="BUS"),
                       call("n", "neighbors", ref="X1")), final("pinCount", "peerCount"))
        self.verify(out, "LOCAL_ONLY", "PARTIAL")
        self.assertEqual([c.total for c in out.cards], [14, 13])
        self.assertTrue(all(c.truncated and c.shown == 10 for c in out.cards))
        self.assertIn("部分数据已省略", out.text)
        self.corrupt("net", {"name": "BUS"}, lambda r: r["data"]["endpoints"][-1].pop("identity"))
        self.corrupt("neighbors", {"ref": "X1"},
                     lambda r: r["data"]["peers"][-1]["identity"].update(externalSource="KNOWN"))

    def corrupt(self, op, args, change):
        snap = self.selected.snapshot
        original = snap.query

        def altered(request):
            reply = original(request)
            if request["op"] == op:
                change(reply)
            return reply
        with patch.object(snap, "query", altered):
            out = self.ask("查看", response(call("q", op, **args)))
        self.stopped(out, "SOURCE_LIMITS")
        self.assertEqual(len(self.model.requests), 0 if op == "stats" else 1)
        self.assertIsNone(out.limitations)

    def test_incomplete_conflicting_and_expanded_limits(self):
        self.selected = self.local
        for key in ("mode", "externalSource", "localIdentity", "purchase", "bom", "electrical",
                    "replace", "write", "pcbSync", "procurementIdentity"):
            with self.subTest(key=key):
                self.corrupt("part", {"ref": "X1"}, lambda r: r["limitations"].pop(key))
                self.corrupt("part", {"ref": "X1"}, lambda r: r["limitations"].update({key: True}))
        self.corrupt("stats", {}, lambda r: r.pop("limitations"))
        self.corrupt("part", {"ref": "X1"}, lambda r: r["limitations"].update(write=0))
        self.corrupt("part", {"ref": "X1"}, lambda r: r["limitations"].update(extra="raw-private"))
        self.corrupt("part", {"ref": "X1"}, lambda r: r["data"].update(part="invented-stock"))
        self.corrupt("part", {"ref": "X1"}, lambda r: r["data"]["details"].update(manufacturerPart="hidden"))
        self.corrupt("part", {"ref": "X1"}, lambda r: r["data"]["identity"].update(local="UNBOUND"))
        self.corrupt("unbound", {}, lambda r: r["data"][0]["object"].pop("identity"))
        self.corrupt("connections", {"ref": "X1"}, lambda r: r["data"][0].pop("identity"))

    def test_valid_limits_from_another_mode_fail_before_transmission(self):
        for origin, other, ref in ((self.local, self.strict, "X1"), (self.strict, self.local, "X7")):
            self.selected = origin
            different = other.snapshot.query({"op": "stats"})["limitations"]
            for op, args in (("stats", {}), ("part", {"ref": ref})):
                self.corrupt(op, args, lambda r: r.update(limitations=different.copy()))

    def test_reverse_rejects_conflicting_nested_identity(self):
        self.selected = self.local
        snap = self.local.snapshot
        original = snap.query

        def tamper(req):
            reply = original(req)
            if req["op"] == "reverse":
                reply["data"]["endpoint"]["identity"]["procurementIdentity"] = "VERIFIED"
            return reply

        def reverse(messages):
            return response(call("b", "reverse", handle=result(messages)["handles"][0]))

        with patch.object(snap, "query", tamper):
            out = self.ask("X1 A 脚", response(call("a", "pin", ref="X1", number="A")), reverse)
        self.stopped(out, "SOURCE_LIMITS")
        self.assertEqual((len(self.model.requests), out.calls), (2, 2))

    def test_cross_mode_switch_during_answer_discards_results(self):
        self.selected = self.local

        def switch(messages):
            self.selected = self.strict
            return final("value")(messages)
        out = self.ask("X1 标注值", response(call("a", "part", ref="X1")), switch)
        self.stopped(out, "CONTEXT_CHANGED")
        self.assertNotIn("33nF", str(out))
        self.assertIsNone(out.limitations)

    def test_limits_changed_after_render_and_stale_capture(self):
        self.selected = self.local
        snap = self.local.snapshot
        original, render = snap.query, readonly_qa.answer
        changed = False

        def corrupt_after_render(*args):
            nonlocal changed
            output = render(*args)
            changed = True
            return output

        def query(request):
            reply = original(request)
            if changed:
                reply["limitations"]["purchase"] = True
            return reply

        with (patch.object(readonly_qa, "answer", corrupt_after_render), patch.object(snap, "query", query)):
            out = self.ask("X1 标注值", response(call("a", "part", ref="X1")), final("value"))
        self.stopped(out, "SOURCE_LIMITS")
        snap.invalidate()
        self.stopped(self.ask("统计"), "STALE_SNAPSHOT")
        self.assertFalse(self.model.requests)
