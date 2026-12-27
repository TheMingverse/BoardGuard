"""只用合成工程和假模型核查同一文档内的版本冲突及规划边界。"""

from contextlib import ExitStack
from itertools import permutations
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from boardguard.core.errors import BoardGuardError
from boardguard.core.project import compute_manifest, list_component_designators, project_state
from boardguard.workflow import planner, session
from tests.test_phase_a_unit import _create_synthetic_project, _rec
from tests.test_phase_b_plan import FakeModelClient, _tool_response


REF_ID = "attr-r1-ref-a"


def _ref(ticket, ref):
    meta = {"type": "ATTR", "ticket": ticket, "id": REF_ID}
    if ref is None:
        return json.dumps(meta) + "|||\n"
    return _rec(meta, {"parentId": "comp-r1-a", "key": "Designator", "value": ref})


class ProjectRecordOrderTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = _create_synthetic_project(self.root / "project")
        self.path = next(self.project.rglob("*.esch2"))
        self.source = self.path.read_text(encoding="utf-8")

    def _check_plans(self, versions, *, conflict):
        original = _ref(3, "R1")
        self.assertEqual(self.source.count(original), 1)
        for order in permutations("ABC"):
            with self.subTest(order="".join(order)), ExitStack() as stack:
                rows = "".join(versions[k] for k in order)
                self.path.write_text(self.source.replace(original, rows), encoding="utf-8")
                before = compute_manifest(self.project)
                task = self.root / "".join(order)
                fake = FakeModelClient([
                    _tool_response("f", "find_component", {"designator": "R1"}),
                    _tool_response("a", "get_attribute", {"component_id": "comp-r1-a", "field": "Description"}),
                    _tool_response("p", "propose_description_append", {"suffix": "核对"}),
                ])
                forbidden = [
                    stack.enter_context(patch.object(session, name, side_effect=AssertionError(name)))
                    for name in ("resolve_cli", "read_schematic_probe", "confirm_plan_step", "freeze_contract",
                                 "execute_and_verify_step", "execute_whitelisted_edit")
                ]

                def plan():
                    return planner.run_desktop_planning(
                        self.project, "请给 R1 的说明追加“核对”。", model_client=fake, task_dir=task,
                        use_eda_probe=False,
                    )

                if conflict:
                    with self.assertRaises(BoardGuardError) as error:
                        plan()
                    self.assertEqual(error.exception.code, "SCHEMATIC_PARSE_ERROR")
                    self.assertIn("Conflicting equal tickets", str(error.exception.__cause__))
                    self.assertEqual(fake.seen_requests, [])
                    self.assertEqual({p.name for p in task.iterdir()}, {"00_task.json", "tool_calls.json"})
                else:
                    self.assertEqual(list_component_designators(self.project), ["R1", "R2"])
                    self.assertEqual(plan()["status"], "AWAITING_CONFIRMATION")
                    saved = json.loads((task / "03_plan.json").read_bytes())
                    self.assertEqual(saved["target"]["designator"], "R1")
                    self.assertEqual(saved["target"]["new_value"], "原始电阻说明核对")
                    self.assertEqual(len(fake.seen_requests), 3)
                for guard in forbidden:
                    guard.assert_not_called()
                self.assertFalse(any(p.name.startswith(("04_", "05_")) for p in task.iterdir()))
                self.assertEqual(compute_manifest(self.project), before)

    def test_conflicting_history_stops_before_planning(self):
        self._check_plans(dict(A=_ref(1, "R98"), B=_ref(1, "R99"), C=_ref(3, "R1")), conflict=True)

    def test_delete_and_live_at_same_ticket_conflict(self):
        self._check_plans(dict(A=_ref(1, None), B=_ref(1, "R99"), C=_ref(3, "R1")), conflict=True)

    def test_distinct_versions_plan_for_latest_designator(self):
        self._check_plans(dict(A=_ref(1, "R98"), B=_ref(2, "R99"), C=_ref(3, "R1")), conflict=False)

    def test_create_delete_restore_can_plan(self):
        self._check_plans(dict(A=_ref(1, "R98"), B=_ref(2, None), C=_ref(3, "R1")), conflict=False)

    def test_conflict_on_another_component_with_similar_typed_values(self):
        meta = {"type": "ATTR", "id": "attr-r2-desc-a", "ticket": 0}
        # R2 的较高版本已在原文件中。嵌套布尔值和数值在 Python 中可能相等。
        for a, b in ((True, 1), (False, 0), (1, 1.0), (1, "1")):
            with self.subTest(a=a, b=b):
                extra = "".join(_rec(meta, {"value": [{"flag": x}]}) for x in (a, b))
                self.path.write_text(self.source + extra, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "Conflicting equal tickets"):
                    project_state(self.project, "schematic")

    def test_identical_ticket_and_content_allow_reordered_keys_and_escaped_text(self):
        repeated = _rec({"type": "ATTR", "ticket": 3, "id": REF_ID},
                        {"value": "R1", "key": "Designator", "parentId": "comp-r1-a"})
        repeated = repeated.replace("R1", r"R\u0031")
        self.path.write_text(self.source + _ref(3, "R1") + repeated, encoding="utf-8")
        self.assertEqual(list_component_designators(self.project), ["R1", "R2"])

    def test_distinct_ids_types_and_unrelated_documents_are_separate(self):
        other_id = _rec({"type": "ATTR", "ticket": 3, "id": "attr-r2-ref-a"},
                        {"parentId": "comp-r2-a", "key": "Designator", "value": "R20"})
        other_type = _rec({"type": "COMPONENT", "ticket": 3, "id": REF_ID}, {"x": 3})
        other_doc = _rec({"type": "DOCHEAD", "ticket": 88}, {"docType": "SYMBOL", "uuid": "other"})
        self.path.write_text(self.source + other_id + other_type + other_doc + _ref(3, "R77"), encoding="utf-8")
        _, _, _, latest, live = project_state(self.project, "schematic")
        self.assertEqual(latest, 10)
        self.assertEqual(live["COMPONENT", REF_ID][1], {"x": 3})
        self.assertEqual(list_component_designators(self.project), ["R1", "R2"])

    def test_latest_deletion_wins_even_when_repeated_and_older_record_follows(self):
        self.path.write_text(self.source + _ref(12, None) * 2 + _ref(11, "R98"), encoding="utf-8")
        self.assertEqual(list_component_designators(self.project), ["R2"])

    def test_unterminated_last_record_and_crlf_preserved(self):
        text = (self.source + _ref(11, "R23")).removesuffix("|\n").replace("\n", "\r\n")
        original = text.encode("utf-8")
        self.path.write_bytes(original)
        _, lines, end, latest, live = project_state(self.project, "schematic")
        self.assertEqual((end, latest), (len(lines) - 1, 11))
        self.assertEqual(live["ATTR", REF_ID][1]["value"], "R23")
        self.assertEqual("".join(lines).encode("utf-8"), original)
        self.assertEqual(self.path.read_bytes(), original)
