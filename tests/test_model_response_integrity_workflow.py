"""用内存传输经过真实适配器和工作流，在业务工具入口计数，禁止工程写入。"""

from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from boardguard.adapters.deepseek import DeepSeekClient
from boardguard.core.errors import BoardGuardError
from boardguard.core.project import compute_manifest
from boardguard.workflow import planner, readonly_qa
from tests.test_engineering_graph import _sensor
from tests.test_model_response_integrity import DUMMY, ECHO, INNER, INVALID, LEGACY, OUTER, body, call, custom
from tests.test_phase_a_unit import _create_synthetic_project
from tests.test_readonly_qa import final
from tests.test_readonly_qa_fixture import sample


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_bad_batch_never_reaches_qa_tools_even_if_first_call_is_valid(self):
        selected = sample(self.root, _sensor())
        first = call("part", '{"ref":"X7"}', "a")
        second = call("neighbors", '{"ref":"X7"}', "b")
        ok = json.dumps(body(first, second))
        bad = [
            OUTER, LEGACY, ok.replace('"name": "neighbors"', '"name":"other","name":"neighbors"'),
            json.dumps(body(first, dict(second, type="script"))),
            json.dumps(body(first, dict(second, id="a"))),
            json.dumps(body(first, dict(second, extra=True))),
            json.dumps(body(first, content="另一条指令")),
            json.dumps(dict(body(first), error={"message": "failed"})),
            json.dumps(dict(body(first), usage={"more": float("nan")})),
            json.dumps(dict(body(first), model=DUMMY)),
        ]
        for raw, reason in [(s, "MODEL_ERROR") for s in bad] + [(INNER, "DUPLICATE_KEY")]:
            with self.subTest(case=bad.index(raw) if raw in bad else "inner"):
                send = Mock(return_value=BytesIO(raw.encode()))
                # 快照核验也会自动读取 stats，单独监视模型选择的整个业务调用入口。
                with patch.object(readonly_qa._Task, "_query", autospec=True) as execute:
                    out = readonly_qa.run_readonly_qa("查看 X7", current=lambda: selected, model_client=custom(send))
                execute.assert_not_called()
                send.assert_called_once()
                self.assertEqual((out.status, out.reason, out.calls, out.write), ("STOPPED", reason, 0, False))
                self.assertFalse(out.cards or out.points or out.evidence)
                self.assertNotIn(DUMMY, repr(out))

    def test_valid_deepseek_batch_publishes_both_answers(self):
        selected = sample(self.root, _sensor())
        history = []

        def send(request, timeout):
            messages = json.loads(request.data)["messages"]
            history.append(messages)
            if len(history) == 1:
                obj = body(call("connections", '{"ref":"X7"}', "a"), call("neighbors", '{"ref":"X7"}', "b"))
            else:
                obj = {"choices": [final("pinCount", "peerCount")(messages)]}
            return BytesIO(json.dumps(obj).encode())

        with patch("boardguard.adapters.deepseek.urlopen", send):
            out = readonly_qa.run_readonly_qa("X7 有哪些引脚和相邻器件？", current=lambda: selected,
                                             model_client=DeepSeekClient(DUMMY))
        self.assertEqual((out.status, out.rounds, out.calls, out.write), ("COMPLETED", 2, 2, False))
        self.assertEqual([m["tool_call_id"] for m in history[1][-2:]], ["a", "b"])
        self.assertEqual([c.tool for c in out.cards], ["connections", "neighbors"])

    def test_planner_rejects_before_lookup_and_persists_no_private_data(self):
        project = _create_synthetic_project(self.root / "demo")
        baseline = compute_manifest(project)
        first = call("find_component", '{"designator":"R2"}')
        valid = json.dumps(body(first))
        ambiguous = valid.replace('"name":', '"name":"private-marker","name":')
        mixed = valid.replace('"tool_calls":', '"function_call":{"name":"private-marker"},"tool_calls":')
        for i, (raw, code) in enumerate((
            (ambiguous, INVALID), (mixed, INVALID), (valid.replace('"tool_calls"', '"stop"', 1), INVALID),
            (json.dumps(body(dict(first, type="custom"))), INVALID),
            (json.dumps(body(first, content=DUMMY)), ECHO),
        )):
            with self.subTest(i=i):
                task = self.root / f"task{i}"
                with (patch("boardguard.adapters.deepseek.urlopen", return_value=BytesIO(raw.encode())) as send,
                      patch.object(planner, "find_component_step", wraps=planner.find_component_step) as find,
                      patch.object(planner, "get_attribute_step") as read,
                      patch.object(planner, "create_plan_step") as propose,
                      self.assertRaises(BoardGuardError) as caught):
                    planner.run_desktop_planning(project, "只在 R2 说明末尾追加 [备注]", task_dir=task,
                                                 model_client=DeepSeekClient(DUMMY), use_eda_probe=False)
                send.assert_called_once()
                for step in (find, read, propose):
                    step.assert_not_called()
                self.assertEqual(caught.exception.code, code)
                self.assertTrue((task / "03_model_exchange.json").is_file())
                for name in ("03_plan.json", "04_confirmation.json", "05_execution.json"):
                    self.assertFalse((task / name).exists())
                for path in task.rglob("*"):
                    if path.is_file():
                        data = path.read_bytes()
                        self.assertNotIn(DUMMY.encode(), data)
                        self.assertNotIn(b"private-marker", data)
                self.assertEqual(compute_manifest(project), baseline)

    def test_valid_custom_three_round_plan_stops_for_confirmation(self):
        project = _create_synthetic_project(self.root / "demo")
        baseline = compute_manifest(project)
        task = self.root / "plan"
        requests = []

        def send(request, timeout):
            messages = json.loads(request.data)["messages"]
            requests.append(messages)
            if len(requests) == 1:
                item = call("find_component", '{"designator":"R2"}', "one")
            elif len(requests) == 2:
                component = json.loads(messages[-1]["content"])["component_id"]
                item = call("get_attribute", json.dumps(dict(component_id=component, field="Description")), "two")
            else:
                item = call("propose_description_append", '{"suffix":" [备注]"}', "three")
            return BytesIO(json.dumps(body(item)).encode())

        result = planner.run_desktop_planning(project, "只在 R2 原说明末尾追加以下内容（逐字保留首尾空格与换行）：\n```\n [备注]\n```",
                                              model_client=custom(send), task_dir=task, use_eda_probe=False)
        self.assertEqual((result["status"], result["round_count"]), ("AWAITING_CONFIRMATION", 3))
        self.assertEqual(result["plan"]["target"]["new_value"], "第二个电阻说明 [备注]")
        self.assertEqual(compute_manifest(project), baseline)
        self.assertFalse((task / "05_execution.json").exists())
