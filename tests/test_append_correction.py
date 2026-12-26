"""E4-3 离线规划。仅使用合成工程和模拟消息，核对实际请求、审计和待确认边界。"""

from contextlib import ExitStack
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from boardguard.core.errors import BoardGuardError
from boardguard.core.project import compute_manifest
from boardguard.workflow import planner, session
from tests.test_exact_append_text import (
    FakeModelClient, PREMATURE_CONFIRM_REPLY, _build_project_spec, _comp_id_for,
    _create_multi_part_project, _load_fixture, _text_response, _tool_response,
)


def _append(suffix, call_id="first-append", **extra):
    return _tool_response(call_id, "propose_description_append", {"suffix": suffix, **extra})


class AppendCorrectionTests(unittest.TestCase):
    def _run(self, task, replies, *, ref="C2", original="原说明;", error=None, on_request=None, **options):
        spec = _build_project_spec(ref, original)
        calls = [
            _tool_response("find", "find_component", {"designator": ref}),
            _tool_response("read", "get_attribute", {"component_id": _comp_id_for(spec, ref), "field": "Description"}),
            *replies,
        ]
        client = FakeModelClient(calls)
        client._api_key = "offline-redaction-marker"
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp) / "task"
            project = _create_multi_part_project(Path(tmp) / "project", spec)
            before = compute_manifest(project)
            for name in ("confirm_plan_step", "freeze_contract", "execute_and_verify_step", "execute_whitelisted_edit"):
                stack.enter_context(patch.object(session, name, side_effect=AssertionError(name)))

            def progress(stage, _message):
                if stage == "connecting_model":
                    self.assertFalse((root / "03_plan.json").exists())
                    if on_request:
                        on_request(len(client.seen_requests) + 1, root)

            def run():
                return planner.run_desktop_planning(
                    project, task, model_client=client, use_eda_probe=False,
                    task_dir=root, on_progress=progress, **options,
                )

            if error:
                with self.assertRaises(BoardGuardError) as caught:
                    run()
                self.assertEqual(caught.exception.code, error)
            else:
                run()
            summary = json.loads((root / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
            exchange = json.loads((root / "03_model_exchange.json").read_text(encoding="utf-8"))
            for artifact in root.glob("*.json"):
                self.assertNotIn(client._api_key, artifact.read_text(encoding="utf-8"))
            self.assertEqual(before, compute_manifest(project))
            self.assertEqual(before, summary["original_hashes_before"])
            self.assertEqual(before, summary["original_hashes_after"])
            self.assertTrue(summary["original_preserved"])
            self.assertEqual(exchange["planning_correction"], summary["planning_correction"])
            self.assertEqual(exchange["stop_reason"], summary["stop_reason"])
            self.assertEqual(summary["round_count"], len(exchange["rounds"]))
            self.assertEqual(len(client.seen_requests), len(calls))
            self.assertEqual(len(exchange["rounds"]), len(calls) - int(isinstance(calls[-1], Exception)))
            for req in client.seen_requests:
                users = [m["content"] for m in req["messages"] if m["role"] == "user"]
                self.assertEqual(users[0], task)
                self.assertNotIn(str(project), str(req))
            for name in ("04_confirmation.json", "04_contract.json", "05_execution.json"):
                self.assertFalse((root / name).exists())
            self.assertFalse(any(p.is_dir() and "candidate" in p.name.lower() for p in root.iterdir()))
            plan_path = root / "03_plan.json"
            if summary["stop_reason"] == "PLAN_GENERATED":
                self.assertEqual(summary["status"], "AWAITING_CONFIRMATION")
                self.assertEqual(json.loads(plan_path.read_text(encoding="utf-8")), summary["plan"])
                target = summary["plan"]["target"]
                self.assertEqual(target["designator"], ref)
                self.assertEqual(target["edit_mode"], "append")
                self.assertEqual(target["field"], "Description")
                self.assertEqual(target["new_value"], original + target["append_text"])
            else:
                self.assertIsNone(summary["plan"])
                self.assertFalse(plan_path.exists())
            if error:
                self.assertEqual(summary["status"], "FAILED")
                self.assertEqual(summary["stop_reason"], error)
            return summary, exchange, client.seen_requests

    def test_e4_and_other_refs_only_model_resubmission_can_generate_plan(self):
        e4 = _load_fixture()["e4_reference"]
        for ref, task, body, wrong, diff in (
            ("C2", e4["user_task"], e4["expected_suffix"], e4["deepseek_actual_suffix"], "多"),
            ("R73", "只在 R73 的说明末尾追加‘ 备用 C117 / 2kΩ / B-9’。", " 备用 C117 / 2kΩ / B-9", "备用 C117 / 2kΩ / B-9", "少"),
            ("U32", '请给 U32 的说明追加"  A，B\r\nRev.B "。', "  A，B\r\nRev.B ", " A，B\r\nRev.B ", "少"),
        ):
            with self.subTest(ref=ref):
                direct, _, requests = self._run(task, [_append(body)], ref=ref)
                self.assertEqual(direct["append_text"], body)
                self.assertEqual(direct["planning_correction"]["count"], 0)
                self.assertEqual(len(requests), 3)
                first = _append(wrong, "id-003-opaque")
                second = _append(body, "id-004-new")
                result, exchange, requests = self._run(task, [first, second], ref=ref, timeout=15)
                self.assertEqual(result["append_text"], body)
                self.assertEqual(exchange["max_rounds"], 6)
                self.assertEqual(exchange["requested_timeout_seconds"], 15)
                correction = exchange["planning_correction"]
                self.assertEqual(correction["count"], 1)
                self.assertEqual(correction["trigger_reason"], "TARGET_TEXT_MISMATCH")
                self.assertEqual((correction["correction_round"], correction["followup_round"]), (3, 4))
                self.assertEqual(correction["followup_outcome"], "PLAN_GENERATED")
                self.assertFalse(correction["is_real_user_input"])
                self.assertFalse(correction["is_model_tool_call"])
                original, resubmitted = exchange["rounds"][2:]
                rejected = original["executed_tool"]
                self.assertFalse(rejected["ok"])
                self.assertEqual(rejected["blocked_by_guard"], "TARGET_TEXT_MISMATCH")
                self.assertEqual((rejected["expected_text"], rejected["actual_text"]), (body, wrong))
                self.assertTrue(rejected["designator_check"]["target_identity_verified"])
                self.assertFalse(rejected["designator_check"]["planning_passed"])
                self.assertEqual(resubmitted["executed_tool"]["arguments"], {"suffix": body})
                self.assertTrue(resubmitted["executed_tool"]["ok"])

                messages = requests[3]["messages"]
                self.assertEqual([m["role"] for m in messages], ["system", "user"] + ["assistant", "tool"] * 3)
                self.assertEqual(messages[:-2], requests[2]["messages"])
                self.assertEqual(messages[-2], first["message"])
                self.assertEqual(messages[-1]["tool_call_id"], "id-003-opaque")
                self.assertEqual(requests[3]["tools"], requests[2]["tools"])
                for text in (messages[0]["content"], requests[0]["tools"][-1]["function"]["parameters"]["properties"]["suffix"]["description"]):
                    for word in ("逐字", "空格", "标点", "换行"):
                        self.assertIn(word, text)
                feedback = messages[-1]["content"]
                self.assertEqual(correction["correction_prompt"], feedback)
                self.assertEqual(json.loads(feedback), rejected["result_sent_to_model"])
                self.assertEqual(original["planning_correction_action"]["wire_role"], "tool")
                self.assertIn(diff + "了一个半角空格", feedback)
                for forbidden in (body, wrong, task, ref, "expected_text", "actual_text"):
                    self.assertNotIn(forbidden, feedback)

    def test_only_one_ascii_space_at_start_is_eligible(self):
        for wrong in ("  ABC", "　ABC", "\tABC", "\nABC", "ABC ", "A BC", "AB.C", "AB1", " AB1", "aBC", "A\nBC"):
            with self.subTest(wrong=wrong):
                result, _, _ = self._run("只给 C2 的说明追加“ABC”。", [_append(wrong)])
                self.assertEqual(result["stop_reason"], "TARGET_TEXT_MISMATCH")
                self.assertFalse(result["planning_correction"]["triggered"])

    def test_no_correction_for_other_forms_separators_or_blocked_requests(self):
        mismatch = "TARGET_TEXT_MISMATCH"
        for task, wrong, reason in (
            ("给 C2 的说明追加ABC。", " ABC", mismatch),
            ("给 C2 的说明追加[ABC]。", " [ABC]", mismatch),
            ("给 C2 的说明追加以下内容：\n```\nABC\n```", " ABC", mismatch),
            ("给 C2 的说明追加“ABC”，中间补个逗号。", " ABC", mismatch),
            ("C2 说明非空时，追加“ABC”。", " ABC", mismatch),
            ("给 C2 的说明追加“ABC”，不要添加前导空格。", " ABC", mismatch),
            ("给 C2 的说明前导总共 0 个空格，再追加“ABC”。", " ABC", mismatch),
            ("给 C2 的说明先加一个空格，再追加“ABC”。", "ABC", mismatch),
            ("给 C2 的说明先换行，再追加“ABC”。", " \nABC", mismatch),
            ("给 C2 的说明追加“ABC”或“XYZ”。", " ABC", "AMBIGUOUS_USER_CHOICE"),
            ("C2 当前说明是“旧文”，追加“ABC”。", " ABC", "USER_CONDITION_NOT_MET"),
            ("只给 C2 的说明追加“ABC”，禁止修改 C2 的说明。", " ABC", "CONTRADICTORY_CONSTRAINTS"),
            ("只给 C2 的说明追加“ABC”，请先不要出方案。", " ABC", "USER_PAUSED_OR_CANCELLED"),
            ("请给 C2 和 R2 的说明追加“ABC”。", " ABC", "UNSUPPORTED_HARDWARE_TASK"),
        ):
            with self.subTest(task=task):
                result, _, _ = self._run(task, [_append(wrong)])
                self.assertEqual(result["stop_reason"], reason)
                self.assertEqual(result["planning_correction"]["count"], 0)
                if "和 R2" in task:
                    self.assertEqual(result["designator_check"]["auth_status"], "MULTIPLE_TARGETS")
        result, _, _ = self._run("把 C2 的说明替换为“ABC”。", [
            _tool_response("replace", "propose_description", {"new_value": " ABC"}),
        ], edit_mode="replace")
        self.assertEqual(result["stop_reason"], mismatch)
        self.assertFalse(result["planning_correction"]["triggered"])

    def test_valid_precondition_and_repeat_failure_recheck_both_proposals(self):
        task = "如果 C2 的说明非空，则给 C2 的说明追加“ABC”。"
        for second, reason in (("ABC", "PLAN_GENERATED"), (" ABC", "TARGET_TEXT_MISMATCH"), ("AB1", "TARGET_TEXT_MISMATCH")):
            with self.subTest(second=second), patch.object(
                planner, "validate_proposal_against_requirement", wraps=planner.validate_proposal_against_requirement,
            ) as validate:
                result, ex, _ = self._run(task, [_append(" ABC"), _append(second, "again")])
                self.assertEqual([call.kwargs["proposed_suffix"] for call in validate.call_args_list], [" ABC", second])
                first, retry = validate.call_args_list
                self.assertEqual(retry.kwargs, {**first.kwargs, "proposed_suffix": second})
                self.assertEqual(result["stop_reason"], reason)
                self.assertEqual(ex["planning_correction"]["count"], 1)
                if reason == "TARGET_TEXT_MISMATCH":
                    self.assertEqual(ex["planning_correction"]["followup_outcome"], "BLOCKED:TARGET_TEXT_MISMATCH")
                    self.assertEqual(ex["rounds"][-1]["executed_tool"]["actual_text"], second)

    def test_shared_budget_in_both_orders_and_round_limit(self):
        task = "只给 C2 的说明追加“ABC”。"
        prompt = _text_response(PREMATURE_CONFIRM_REPLY)
        wrong = _append(" ABC")
        for replies, reason in (
            ([prompt, wrong], "TARGET_TEXT_MISMATCH"),
            ([wrong, prompt], "MODEL_NO_PROPOSAL_AFTER_CORRECTION"),
        ):
            with self.subTest(reason=reason):
                result, ex, _ = self._run(task, replies)
                self.assertEqual(result["stop_reason"], reason)
                self.assertEqual(ex["planning_correction"]["count"], 1)
                self.assertEqual(sum("planning_correction_action" in r for r in ex["rounds"]), 1)
        disabled, _, _ = self._run(task, [wrong], max_corrections=0)
        self.assertEqual(disabled["stop_reason"], "TARGET_TEXT_MISMATCH")
        self.assertEqual(disabled["planning_correction"]["count"], 0)
        limited, _, _ = self._run(task, [wrong], max_rounds=3, error="MAX_ROUNDS_EXCEEDED")
        self.assertTrue(limited["planning_correction"]["reached_max_rounds"])
        self.assertEqual(limited["planning_correction"]["count"], 0)
        with self.assertRaises(BoardGuardError) as caught:
            planner.run_desktop_planning("unused", task, max_rounds=7, model_client=FakeModelClient([]))
        self.assertEqual(caught.exception.code, "INVALID_MAX_ROUNDS")

    def test_switch_target_tool_invalid_arguments_and_timeout_stop(self):
        task = "只给 C2 的说明追加“ABC”。"
        multiple = _append("ABC", "again")
        multiple["message"]["tool_calls"].extend(_append("ABC", "extra")["message"]["tool_calls"])
        mixed = _append("ABC", "again")
        mixed["message"]["content"] = "实际改成 R2。"
        for reply, reason in (
            (_tool_response("switched", "find_component", {"designator": "R2"}), "TOOL_ORDER_VIOLATION"),
            (_tool_response("read-again", "get_attribute", {"component_id": "comp-r2-3", "field": "Description"}), "TOOL_ORDER_VIOLATION"),
            (_tool_response("replace", "propose_description", {"new_value": "ABC"}), "UNEXPECTED_TOOL_NAME"),
            (_append("ABC", "again", designator="R2"), "INVALID_TOOL_ARGUMENTS"),
            (_append("ABC", "again", new_value="ABC"), "INVALID_TOOL_ARGUMENTS"),
            (multiple, "MULTIPLE_TOOL_CALLS"),
            (mixed, "MODEL_RESPONSE_INVALID"),
            (BoardGuardError("MODEL_TIMEOUT", "模拟超时 offline-redaction-marker"), "MODEL_TIMEOUT"),
        ):
            with self.subTest(reason=reason, reply=reply):
                _, ex, _ = self._run(task, [_append(" ABC"), reply], error=reason)
                correction = ex["planning_correction"]
                self.assertEqual(correction["count"], 1)
                self.assertEqual(correction["followup_round"], 4)
                self.assertEqual(correction["followup_outcome"], "ERROR:" + reason)
                self.assertEqual(ex["rounds"][2]["executed_tool"]["blocked_by_guard"], "TARGET_TEXT_MISMATCH")

    def test_ambiguous_parameters_never_count_as_a_single_proposal(self):
        task = "只给 C2 的说明追加“ABC”。"
        for retry in (False, True):
            with self.subTest(retry=retry):
                duplicate = _append("unused", "duplicate")
                function = duplicate["message"]["tool_calls"][0]["function"]
                function["arguments"] = '{"suffix":"XYZ","suffix":"ABC"}' if retry else '{"suffix":"XYZ","suffix":" ABC"}'
                replies = [_append(" ABC"), duplicate] if retry else [duplicate]
                _, ex, _ = self._run(task, replies, error="INVALID_TOOL_ARGUMENTS")
                self.assertEqual(ex["planning_correction"]["count"], int(retry))

    def test_query_evidence_changed_before_or_during_retry(self):
        for when in (3, 4):
            def change_target(round_index, root):
                if round_index == when:
                    path = root / "02_get_attribute.json"
                    record = json.loads(path.read_text(encoding="utf-8"))
                    record["designator"] = "R2"
                    path.write_text(json.dumps(record), encoding="utf-8")

            with self.subTest(when=when):
                replies = [_append(" ABC"), _append("ABC", "again")][:when - 2]
                _, ex, _ = self._run(
                    "只给 C2 的说明追加“ABC”。", replies, error="INVALID_QUERY_EVIDENCE", on_request=change_target,
                )
                self.assertEqual(ex["planning_correction"]["count"], when - 3)
