"""BoardGuard A 阶段离线单元测试：覆盖两步查询、错误分流、计划冻结与白名单门禁。"""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from boardguard.adapters.easyeda import execute_whitelisted_edit
from boardguard.core.errors import BoardGuardError
from boardguard.core.project import find_component, get_component_attribute
from boardguard.workflow.session import (
    confirm_plan_step,
    create_plan_step,
    execute_and_verify_step,
    find_component_step,
    get_attribute_step,
    init_task,
)


def _rec(meta, body):
    return json.dumps(meta, ensure_ascii=False) + "||" + json.dumps(body, ensure_ascii=False) + "|\n"


def _create_synthetic_project(root: Path, *, duplicate_r1=False, omit_description=False, multi_sheet=False):
    root.mkdir(parents=True, exist_ok=True)
    sheet1 = "sheet-uuid-0001"
    sheets = {sheet1: {"version": "1", "updateTime": 1}}
    if multi_sheet:
        sheets["sheet-uuid-0002"] = {"version": "1", "updateTime": 1}
    index = {
        "profile": {
            "boards": {"board-1": {}},
            "sheets": sheets,
            "schematics": {"sch-1": {"version": "1", "updateTime": 1}},
            "pcbs": {"pcb-1": {}},
        }
    }
    (root / "demo.eprj3").write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")

    sch_dir = root / "sch" / "Schematic1"
    sch_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "SCH_PAGE", "uuid": sheet1, "updateTime": 1, "version": "1"}),
        _rec({"type": "COMPONENT", "ticket": 2, "id": "comp-r1-a"}, {"x": 100, "y": 100}),
        _rec({"type": "ATTR", "ticket": 3, "id": "attr-r1-ref-a"}, {"parentId": "comp-r1-a", "key": "Designator", "value": "R1"}),
        _rec({"type": "ATTR", "ticket": 4, "id": "attr-r1-val-a"}, {"parentId": "comp-r1-a", "key": "Value", "value": "10kΩ"}),
    ]
    if not omit_description:
        lines.append(
            _rec(
                {"type": "ATTR", "ticket": 5, "id": "attr-r1-desc-a"},
                {
                    "parentId": "comp-r1-a",
                    "key": "Description",
                    "value": "原始电阻说明",
                    "x": None,
                    "y": None,
                    "rotation": None,
                    "keyVisible": None,
                    "valueVisible": None,
                    "zIndex": 12,
                },
            )
        )
    if duplicate_r1:
        lines.extend(
            [
                _rec({"type": "COMPONENT", "ticket": 6, "id": "comp-r1-b"}, {"x": 200, "y": 100}),
                _rec({"type": "ATTR", "ticket": 7, "id": "attr-r1-ref-b"}, {"parentId": "comp-r1-b", "key": "Designator", "value": "R1"}),
            ]
        )
    (sch_dir / "P1.esch2").write_text("".join(lines), encoding="utf-8")

    pcb_dir = root / "pcb"
    pcb_dir.mkdir(parents=True, exist_ok=True)
    (pcb_dir / "PCB1.epcb2").write_text("pcb-placeholder\n", encoding="utf-8")
    return root


class PhaseAUnitTests(unittest.TestCase):
    def test_two_step_query_and_not_leaking_description_value(self):
        with TemporaryDirectory(prefix="BoardGuard-单测中文路径-") as tmp:
            project = _create_synthetic_project(Path(tmp) / "sample-proj")
            q1 = find_component(project, "R1")
            self.assertEqual(q1["designator"], "R1")
            self.assertEqual(q1["component_id"], "comp-r1-a")
            self.assertIn("Description", q1["available_fields"])
            # 第一步查找不应泄露目标属性值或属性 ID，促使模型发起第二步查询。
            self.assertNotIn("current_value", q1)
            self.assertNotIn("attribute_id", q1)

            q2 = get_component_attribute(project, q1["component_id"], "Description", probe=None)
            self.assertEqual(q2["attribute_id"], "attr-r1-desc-a")
            self.assertEqual(q2["current_value"], "原始电阻说明")
            self.assertTrue(q2["writable_by_whitelist"])
            self.assertEqual(q2["allowed_write_operation"], "update_schematic_description")

    def test_find_component_not_found_and_case_suggestion(self):
        with TemporaryDirectory(prefix="BoardGuard-单测-") as tmp:
            project = _create_synthetic_project(Path(tmp) / "sample-proj")
            with self.assertRaises(BoardGuardError) as ctx:
                find_component(project, "r1")
            self.assertEqual(ctx.exception.code, "DESIGNATOR_NOT_FOUND")
            self.assertEqual(ctx.exception.details.get("case_insensitive_suggestions"), ["R1"])

            with self.assertRaises(BoardGuardError) as ctx2:
                find_component(project, "U999")
            self.assertEqual(ctx2.exception.code, "DESIGNATOR_NOT_FOUND")

    def test_find_component_ambiguous_designator(self):
        with TemporaryDirectory(prefix="BoardGuard-单测-") as tmp:
            project = _create_synthetic_project(Path(tmp) / "dup-proj", duplicate_r1=True)
            with self.assertRaises(BoardGuardError) as ctx:
                find_component(project, "R1")
            self.assertEqual(ctx.exception.code, "AMBIGUOUS_DESIGNATOR")
            self.assertEqual(len(ctx.exception.details["matches"]), 2)

    def test_get_attribute_missing_field_and_invalid_component(self):
        with TemporaryDirectory(prefix="BoardGuard-单测-") as tmp:
            project = _create_synthetic_project(Path(tmp) / "no-desc", omit_description=True)
            q1 = find_component(project, "R1")
            with self.assertRaises(BoardGuardError) as ctx:
                get_component_attribute(project, q1["component_id"], "Description", probe=None)
            self.assertEqual(ctx.exception.code, "FIELD_MISSING")
            self.assertIn("Value", ctx.exception.details["available_fields"])

            with self.assertRaises(BoardGuardError) as ctx2:
                get_component_attribute(project, "comp-nonexistent", "Description", probe=None)
            self.assertEqual(ctx2.exception.code, "COMPONENT_NOT_FOUND")

    def test_multi_sheet_project_rejected(self):
        with TemporaryDirectory(prefix="BoardGuard-单测-") as tmp:
            project = _create_synthetic_project(Path(tmp) / "multi", multi_sheet=True)
            with self.assertRaises(BoardGuardError) as ctx:
                find_component(project, "R1")
            self.assertEqual(ctx.exception.code, "UNSUPPORTED_PROJECT")

    def test_whitelist_and_confirmation_and_baseline_gates(self):
        with TemporaryDirectory(prefix="BoardGuard-门禁测试-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            task_dir = tmp_dir / "task"
            init_task(project, "只修改 R1 的说明字段", model_id="unit-test-model", task_dir=task_dir)

            # 未先完成两步查询时禁止生成计划。
            with self.assertRaises(BoardGuardError) as ctx:
                create_plan_step(task_dir, "新的说明")
            self.assertEqual(ctx.exception.code, "MISSING_PREREQUISITE")

            q1 = find_component_step(task_dir, "R1")["result"]

            # 读取 Value 允许只读查询，但禁止生成写入计划（首版仅开放 Description）。
            q2_val = get_attribute_step(task_dir, q1["component_id"], "Value", use_eda_probe=False)["result"]
            self.assertFalse(q2_val["writable_by_whitelist"])
            with self.assertRaises(BoardGuardError) as ctx_field:
                create_plan_step(task_dir, "20kΩ")
            self.assertEqual(ctx_field.exception.code, "UNSUPPORTED_WRITE_FIELD")

            # 查询 Description 后可生成计划。
            get_attribute_step(task_dir, q1["component_id"], "Description", use_eda_probe=False)
            with self.assertRaises(BoardGuardError) as ctx_op:
                create_plan_step(task_dir, "新的说明", operation="run_custom_script")
            self.assertEqual(ctx_op.exception.code, "UNSUPPORTED_OPERATION")

            plan = create_plan_step(task_dir, "原始电阻说明 [已更新]")["plan"]
            self.assertEqual(plan["status"], "PENDING_CONFIRMATION")

            # 探针 CLI：未确认前调用 execute-and-verify 必须在调用 CLI 之前直接拦截。
            flag = tmp_dir / "cli-called.flag"
            sentinel = tmp_dir / "sentinel.cmd"
            sentinel.write_bytes(b'@echo called > "%~dp0cli-called.flag"\r\n@exit /b 99\r\n')
            with self.assertRaises(BoardGuardError) as ctx_unconfirmed:
                execute_and_verify_step(task_dir, cli=str(sentinel))
            self.assertEqual(ctx_unconfirmed.exception.code, "PLAN_NOT_CONFIRMED")
            self.assertFalse(flag.exists())

            # 错误的 plan_sha256 不允许确认。
            with self.assertRaises(BoardGuardError) as ctx_bad_sha:
                confirm_plan_step(task_dir, confirmed_by="user", expected_plan_sha256="0" * 64)
            self.assertEqual(ctx_bad_sha.exception.code, "PLAN_HASH_MISMATCH")

            # 正确确认并冻结契约。
            frozen = confirm_plan_step(task_dir, confirmed_by="user", expected_plan_sha256=plan["plan_sha256"])
            self.assertEqual(frozen["contract"]["field"], "Description")
            self.assertEqual(frozen["contract"]["before"], "原始电阻说明")
            self.assertEqual(frozen["contract"]["after"], "原始电阻说明 [已更新]")

            # 确认后如果原工程变化，执行前必须拦截且不得调用 CLI。
            (project / "pcb" / "PCB1.epcb2").write_text("pcb-mutated\n", encoding="utf-8")
            with self.assertRaises(BoardGuardError) as ctx_changed:
                execute_and_verify_step(task_dir, cli=str(sentinel))
            self.assertEqual(ctx_changed.exception.code, "BASELINE_CHANGED")
            self.assertFalse(flag.exists())

    def test_executor_rejects_non_whitelist_operation_directly(self):
        with TemporaryDirectory(prefix="BoardGuard-白名单-") as tmp:
            project = _create_synthetic_project(Path(tmp) / "proj")
            with self.assertRaises(BoardGuardError) as ctx:
                execute_whitelisted_edit(
                    cli="nonexistent-cli",
                    candidate_copy=project,
                    operation="arbitrary_js_eval",
                    target={"designator": "R1", "field": "Description"},
                    evidence_dir=Path(tmp) / "ev",
                )
            self.assertEqual(ctx.exception.code, "UNSUPPORTED_OPERATION")

    def test_cli_json_error_reporting(self):
        with TemporaryDirectory(prefix="BoardGuard-CLI单测-") as tmp:
            project = _create_synthetic_project(Path(tmp) / "proj")
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    "-m",
                    "boardguard",
                    "find-component",
                    "--project",
                    str(project),
                    "--designator",
                    "NOT_EXIST",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error_code"], "DESIGNATOR_NOT_FOUND")

    def test_cli_works_from_external_cwd_via_pythonpath(self):
        import os

        with TemporaryDirectory(prefix="BoardGuard-外部目录-") as tmp:
            project = _create_synthetic_project(Path(tmp) / "proj")
            env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    "-m",
                    "boardguard",
                    "find-component",
                    "--project",
                    str(project),
                    "--designator",
                    "R1",
                ],
                cwd=tmp,
                env=env,
                capture_output=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["result"]["component_id"], "comp-r1-a")


if __name__ == "__main__":
    unittest.main()
