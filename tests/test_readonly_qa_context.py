"""切换、清单复核、工具错误与调用预算。"""

from dataclasses import replace
import unittest
from unittest.mock import patch

from boardguard.core.errors import BoardGuardError
from boardguard.workflow import readonly_qa
from boardguard.workflow.readonly_qa import run_readonly_qa
from tests.test_readonly_qa import Base, Model, call, final, response


class ContextTests(Base):
    def test_no_reliable_context(self):
        for context in (None, replace(self.selected, generation=True), replace(self.selected, generation=-1)):
            out = run_readonly_qa("统计", current=lambda: context, model_client=Model())
            self.stopped(out, "NO_CONTEXT")
            self.assertEqual(out.rounds, 0)

    def test_disk_changed_before_question_not_recovered_by_restore(self):
        index = self.selected.path
        original = index.read_bytes()
        index.write_bytes(b"changed")
        self.stopped(self.ask("统计"), "STALE_SNAPSHOT")
        index.write_bytes(original)
        self.stopped(self.ask("统计"), "STALE_SNAPSHOT")
        self.assertEqual(self.model.requests, [])

    def test_change_path_generation_snapshot_or_close_during_model(self):
        initial = self.selected
        for new in (self.other, None, replace(initial, generation=3), replace(initial, path=self.other.path),
                    replace(initial, snapshot=self.other.snapshot)):
            self.selected = initial

            def switch(messages):
                self.selected = new
                return response(call("x", "part", ref="X7"))

            out = self.ask("查 X7", switch)
            self.assertEqual((out.status, out.rounds, out.calls), ("INVALIDATED", 1, 0))
            self.assertFalse(out.cards)

    def test_final_response_arrives_after_switch(self):
        def switch(messages):
            self.selected = self.other
            return final("part")(messages)

        out = self.ask("X7", response(call("r", "part", ref="X7")), switch)
        self.stopped(out, "CONTEXT_CHANGED")
        self.assertEqual(out.calls, 1)
        self.assertNotIn("sku-probe", out.text)

    def test_switch_during_recheck_detected_before_dispatch(self):
        def switch(path):
            self.selected = self.other
            return True

        with patch.object(self.selected.snapshot, "recheck", switch):
            self.stopped(self.ask("统计"), "CONTEXT_CHANGED")
            self.assertEqual(self.model.requests, [])

    def test_mid_batch_change_drops_both_and_never_invokes_second(self):
        snap = self.selected.snapshot
        original = snap.query
        calls = []

        def changed(req):
            reply = original(req)
            if req["op"] != "stats":
                calls.append(req["op"])
                self.selected = self.other
            return reply

        with patch.object(snap, "query", changed):
            out = self.ask("查 X7", response(call("a", "part", ref="X7"), call("b", "neighbors", ref="X7")))
        self.stopped(out, "CONTEXT_CHANGED")
        self.assertEqual((calls, len(self.model.requests)), (["part"], 1))

    def test_same_path_changed_during_query(self):
        snap = self.selected.snapshot
        original = snap.query

        def changed(req):
            reply = original(req)
            if req["op"] == "net":
                self.selected.path.write_bytes(b"updated")
            return reply

        with patch.object(snap, "query", changed):
            out = self.ask("查网络", response(call("a", "net", name="MON")))
        self.stopped(out, "STALE_SNAPSHOT")
        self.assertEqual(len(self.model.requests), 1)
        self.assertEqual(original({"op": "stats"})["reason"], "STALE_SNAPSHOT")

    def test_invalidated_between_render_and_publish(self):
        real = readonly_qa.answer

        def change(*args):
            value = real(*args)
            self.selected.snapshot.invalidate()
            return value

        with patch.object(readonly_qa, "answer", change):
            out = self.ask("查 X7", response(call("a", "part", ref="X7")), final("part"))
        self.stopped(out, "STALE_SNAPSHOT")
        self.assertNotIn("sku-probe", out.text)

    def test_recheck_error_stops_without_sensitive_details(self):
        for side_effect in (OSError("personal-file"), [1], [None]):
            with patch.object(self.selected.snapshot, "recheck", side_effect=side_effect):
                out = self.ask("统计")
                self.assertEqual((out.status, out.rounds), ("INVALIDATED", 0))
                self.assertNotIn("personal-file", str(out))

    def test_wrong_pin_or_missing_pin_source_is_rejected(self):
        snap = self.selected.snapshot
        original = snap.query
        for reason in ("INVALID_RESULT", "MISSING_EVIDENCE"):
            def corrupt(req):
                if req["op"] != "pin":
                    return original(req)
                if reason == "INVALID_RESULT":
                    return original(dict(req, number="B"))
                reply = original(req)
                reply["data"]["evidence"]["pin"] = []
                return reply
            with patch.object(snap, "query", corrupt):
                out = self.ask("X7 A 脚", response(call("c", "pin", ref="X7", number="A")))
            self.stopped(out, reason)
            self.assertEqual(len(self.model.requests), 1)

    def test_tool_failure_or_untrusted_reply_releases_no_facts(self):
        snap = self.selected.snapshot
        original = snap.query
        for patch_data in (None, {"scope": self.other.snapshot.scope}, {"live": True}, {"write": True},
                           {"evidence": []}, {"status": "CONFLICT"}, {"basis": "live"}, {"data": None}):
            def broken(req):
                raw = original(req)
                if req["op"] != "part":
                    return raw
                if patch_data is None:
                    raise RuntimeError("private-log")
                return dict(raw, **patch_data)
            with patch.object(snap, "query", broken):
                out = self.ask("X7", response(call("s", "stats"), call("x", "part", ref="X7")))
            self.assertIn(out.reason, {"INVALID_RESULT", "TOOL_ERROR", "MISSING_EVIDENCE"})
            self.assertFalse(out.cards or out.evidence)
            self.assertEqual(len(self.model.requests), 1)
            self.assertNotIn("private-log", repr(out))


class BudgetTests(Base):
    def test_repeated_arguments_reordered_and_reused_id(self):
        first = response(call("t", "pin", number="A", ref="X7"))
        for second, expected in ((call("k", "pin", ref="X7", number="A"), "REPEATED_CALL"),
                                 (call("t", "stats"), "DUPLICATE_CALL_ID")):
            out = self.ask("查 X7", first, response(second))
            self.stopped(out, expected)
            self.assertEqual(out.calls, 1)

    def test_round_limit_reserves_final_response_and_limits_total_calls(self):
        def query(i):
            return call(str(i), "part", ref=f"D{i}")
        out = self.ask("查器件", *(response(query(i)) for i in range(6)))
        self.stopped(out, "ROUND_LIMIT")
        self.assertEqual((out.calls, out.rounds), (5, 6))
        out = self.ask("查器件", *(response(query(i), query(i+1)) for i in range(0, 10, 2)))
        self.stopped(out, "CALL_LIMIT")
        self.assertEqual((out.calls, out.rounds), (8, 5))

    def test_late_tool_is_discarded(self):
        snap = self.selected.snapshot
        original = snap.query
        clock = [100.0]

        def slow(req):
            reply = original(req)
            if req["op"] == "part":
                clock[0] += 2
            return reply

        with (patch.object(snap, "query", slow),
              patch.object(readonly_qa.time, "monotonic", lambda: clock[0])):
            out = self.ask("查询 X7", response(call("x", "part", ref="X7")), timeout=1)
        self.stopped(out, "TIMEOUT")
        self.assertEqual(len(self.model.requests), 1)

    def test_client_timeouts_and_total_budget(self):
        for error in (TimeoutError(), BoardGuardError("MODEL_TIMEOUT", "private")):
            self.stopped(self.ask("统计", error), "MODEL_TIMEOUT")
        clock = [50.0]

        def slow(messages):
            clock[0] += 1.5
            return response(call("s", "stats"))

        with patch.object(readonly_qa.time, "monotonic", lambda: clock[0]):
            out = self.ask("统计", slow, final("linked"), timeout=2)
            self.assertEqual(out.status, "COMPLETED")
            self.assertEqual([entry["timeout"] for entry in self.model.requests], [2.0, 0.5])
            expired = self.ask("统计", slow, timeout=1)
            self.stopped(expired, "TIMEOUT")
            self.assertEqual(expired.calls, 0)


if __name__ == "__main__":
    unittest.main()
