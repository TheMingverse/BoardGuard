"""内存响应经过正式客户端、规划器和合成工程，核对实际业务调用、日志和待确认边界。"""

from contextlib import ExitStack
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import traceback
import unittest
from unittest.mock import patch

from boardguard.core.errors import BoardGuardError
from boardguard.core.project import compute_manifest
from boardguard.workflow import planner, session
from tests.test_exact_append_text import PREMATURE_CONFIRM_REPLY
from tests.test_model_response_integrity import DUMMY, ECHO, INVALID, body, call, custom
from tests.test_phase_a_unit import _create_synthetic_project


FIND = "find_component"
READ = "get_attribute"
APPEND = "propose_description_append"
REPLACE = "propose_description"
BAD = "INVALID_TOOL_ARGUMENTS"
TEXT = " 复核\\A\r\n\tΩ🔍　"


class PlanningTests(unittest.TestCase):
    def _check(self, tool, raw, *, error=BAD, reminder=False, retry=False):
        mode = "replace" if tool == REPLACE else "append"
        task_text = f"请把 R2 的整条说明替换为“{TEXT}”。" if mode == "replace" else f"只给 R2 的说明追加“{TEXT}”。"
        requests = []
        find_count = int(tool != FIND)
        read_count = int(tool in (APPEND, REPLACE))
        corrections = int(reminder or retry)
        expected_rounds = find_count + read_count + corrections + 1

        def send(request, timeout):
            messages = json.loads(request.data)["messages"]
            requests.append(messages)
            n = len(requests)
            self.assertLessEqual(n, expected_rounds)
            if n == 1 and find_count:
                reply = body(call(FIND, r' {"design\u0061tor":"R\u0032"} ', "find"))
            elif n == 2 and read_count:
                cid = json.loads(messages[-1]["content"])["component_id"]
                reply = body(call(READ, json.dumps({"component_id": cid, "field": "Description"}), "read"))
            elif n == 3 and reminder:
                reply = body(content=PREMATURE_CONFIRM_REPLY)
            elif n == 3 and retry:
                reply = body(call(APPEND, json.dumps({"suffix": " " + TEXT}), "first"))
            else:
                reply = body(call(tool, raw, "last"))
            return BytesIO(json.dumps(reply).encode())

        with TemporaryDirectory() as tmp, ExitStack() as stack:
            project = _create_synthetic_project(Path(tmp) / "demo")
            baseline = compute_manifest(project)
            task = Path(tmp) / "task"
            for name in ("confirm_plan_step", "freeze_contract", "execute_and_verify_step",
                         "execute_whitelisted_edit", "resolve_cli", "read_schematic_probe"):
                stack.enter_context(patch.object(session, name, side_effect=AssertionError(name)))
            spies = [stack.enter_context(patch.object(planner, name, wraps=getattr(planner, name)))
                     for name in ("find_component_step", "get_attribute_step", "create_plan_step")]
            validate = stack.enter_context(patch.object(
                planner, "validate_proposal_against_requirement", wraps=planner.validate_proposal_against_requirement,
            ))
            try:
                planner.run_desktop_planning(project, task_text, model_client=custom(send), task_dir=task,
                                             edit_mode=mode, use_eda_probe=False)
            except BoardGuardError as exc:
                self.assertEqual(exc.code, error)
                diagnostic = repr(exc.to_dict()) + "".join(traceback.format_exception(exc))
                for marker in ("private-marker", DUMMY):
                    self.assertNotIn(marker, diagnostic)
            else:
                self.assertIsNone(error, "未拒绝错误调用")

            self.assertEqual(len(requests), expected_rounds)
            self.assertEqual([s.call_count for s in spies], [find_count, read_count, int(error is None)])
            self.assertEqual(validate.call_count, int(retry) + int(error is None))
            self.assertEqual(compute_manifest(project), baseline)
            self.assertFalse(any(path.name.startswith(("04_", "05_")) for path in task.iterdir()))
            for path in task.rglob("*.json"):
                data = path.read_text(encoding="utf-8")
                self.assertNotIn("private-marker", data)
                self.assertNotIn(DUMMY, data)
            summary = json.loads((task / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
            exchange = json.loads((task / "03_model_exchange.json").read_text(encoding="utf-8"))
            self.assertTrue(summary["original_preserved"])
            self.assertEqual(summary["original_hashes_after"], baseline)
            self.assertEqual(summary["planning_correction"], exchange["planning_correction"])
            correction = summary["planning_correction"]
            self.assertEqual((exchange["max_rounds"], correction["max_corrections"]), (6, 1))
            self.assertEqual(correction["count"], corrections)
            if corrections:
                self.assertEqual((correction["correction_round"], correction["followup_round"]), (3, 4))
                self.assertEqual(requests[-1][-1]["role"], "user" if reminder else "tool")
                self.assertFalse(correction["is_real_user_input"])
                self.assertEqual(correction["followup_outcome"], "ERROR:" + error if error else "PLAN_GENERATED")
            steps = ["init-task", "find-component", "get-attribute"][:1 + find_count + read_count]
            plan_path = task / "03_plan.json"
            if error not in (ECHO, INVALID):
                last = exchange["rounds"][-1]
                requested = last["requested_tool_calls"][0]
                self.assertEqual(requested["id"], "last")
                self.assertEqual(requested["arguments_raw_sha256"], sha256(raw.encode()).hexdigest())
                self.assertEqual(requested["arguments_raw"], None if error else raw)
            if error:
                self.assertEqual((summary["status"], summary["stop_reason"]), ("FAILED", error))
                self.assertIsNone(summary["plan"])
                self.assertFalse(plan_path.exists())
                if error not in (ECHO, INVALID):
                    self.assertNotIn("arguments", requested)
                    self.assertFalse(last["executed_tool"]["ok"])
                    self.assertEqual(last["executed_tool"]["error"]["error_code"], error)
            else:
                steps.append("create-plan")
                self.assertEqual(summary["status"], "AWAITING_CONFIRMATION")
                self.assertEqual(summary["plan"], json.loads(plan_path.read_text(encoding="utf-8")))
                target = summary["plan"]["target"]
                self.assertEqual((target["designator"], target["component_id"]), ("R2", "comp-r2-a"))
                self.assertEqual(target["new_value"], "第二个电阻说明" + TEXT if tool == APPEND else TEXT)
                self.assertEqual(summary["append_text"], TEXT if tool == APPEND else None)
                self.assertEqual(requests[1][-2]["tool_calls"][0]["function"]["arguments"],
                                 r' {"design\u0061tor":"R\u0032"} ')
            self.assertEqual([item["step"] for item in summary["tool_calls"]], steps)

    def test_invalid_lookups_stop_before_corresponding_step(self):
        for tool, raw in (
            (FIND, '{"designator":"private-marker","designator":"R2"}'),
            (FIND, r'{"design\u0061tor":"R2","designator":"R2"}'),
            (FIND, '{"designator":"R2","private-marker":1e999}'),
            (FIND, '{"designator":{"private-marker":true}}'),
            (FIND, '{"designator":" R2"}'),
            (FIND, r'{"designator":"\udfff"}'),
            (READ, '{"component_id":"private-marker","component_id":"comp-r2-a","field":"Description"}'),
            (READ, r'{"component_id":"comp-r2-a","field":"Value","f\u0069eld":"Description"}'),
            (READ, '{"component_id":"comp-r2-a","field":"Description","private-marker":NaN}'),
            (READ, '{"component_id":null,"field":"Description"}'),
            (READ, '{"component_id":"comp-r2-a ","field":"Description"}'),
            (READ, '{"component_id":"comp-r2-a"}'),
        ):
            with self.subTest(tool=tool, raw=raw):
                self._check(tool, raw)
        self._check(READ, '{"component_id":"comp-r2-a","field":"private-marker"}', error="UNSUPPORTED_QUERY_FIELD")

    def _proposals(self, reminder):
        for tool, key in ((APPEND, "suffix"), (REPLACE, "new_value")):
            escaped = r"\u%04x" % ord(key[0]) + key[1:]
            valid = " \t" + json.dumps({key: TEXT}).replace(key, escaped) + "\n"
            with self.subTest(tool=tool, valid=True):
                self._check(tool, valid, error=None, reminder=reminder)
            for raw in (
                '{"%s":"private-marker",%s' % (key, valid.split("{", 1)[1]),
                '{"%s":%s,%s' % (key, json.dumps(TEXT), valid.split("{", 1)[1]),
                '{"%s":-Infinity}' % key,
                '{"%s":1e9999}' % key,
                '{"%s":"\\ud800"}' % key,
                '{"%s":false}' % key,
                '{"%s":["private-marker"]}' % key,
                '{"%s":"private-marker","extra":{"x":"a","x":"b"}}' % key,
                '{"%s":"private-marker","extra":true}' % key,
                '["private-marker"]',
                '{"private-marker":',
            ):
                with self.subTest(tool=tool, raw=raw):
                    self._check(tool, raw, reminder=reminder)

    def test_direct_proposals(self):
        self._proposals(reminder=False)

    def test_proposals_after_early_confirmation_reminder(self):
        self._proposals(reminder=True)

    def test_append_resubmission_after_space_feedback(self):
        self._check(APPEND, json.dumps({"suffix": TEXT}), retry=True, error=None)
        self._check(APPEND, '{"suffix":"private-marker","suffix":%s}' % json.dumps(TEXT), retry=True)

    def test_client_stops_invalid_outer_type_and_escaped_credential_echo(self):
        self._check(FIND, {"designator": "private-marker"}, error=INVALID)
        escaped = "".join(r"\u%04x" % ord(c) for c in DUMMY)
        self._check(REPLACE, '{"new_value":"%s","new_value":"ok"}' % escaped, error=ECHO, reminder=True)
