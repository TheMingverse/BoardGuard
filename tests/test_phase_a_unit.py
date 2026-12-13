"""BoardGuard A 阶段离线单元测试：覆盖两步查询、错误分流、计划冻结与白名单门禁。"""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from boardguard.adapters.easyeda import execute_whitelisted_edit
from boardguard.core.contract import (
    EDIT_MODE_APPEND,
    canonical_sha256,
    compute_plan_sha256,
    verify_frozen_contract,
)
from boardguard.core.errors import BoardGuardError
from boardguard.core.project import compute_manifest, find_component, get_component_attribute
from boardguard.workflow.session import (
    confirm_plan_step,
    create_plan_step,
    execute_and_verify_step,
    find_component_step,
    get_attribute_step,
    init_task,
)
from 独立验收 import target_presentation_change


def _rec(meta, body):
    return json.dumps(meta, ensure_ascii=False) + "||" + json.dumps(body, ensure_ascii=False) + "|\n"


def _make_verified_cli_sentinel(tmp_dir: Path):
    flag = tmp_dir / "cli-called.flag"
    sentinel = tmp_dir / "cli-sentinel.cmd"
    sentinel.write_bytes(b'@echo called > "%~dp0cli-called.flag"\r\n@exit /b 99\r\n')
    control = subprocess.run([str(sentinel)], capture_output=True, timeout=10)
    assert control.returncode == 99 and flag.is_file(), "CLI 探针正例校验失败"
    flag.unlink()
    return sentinel, flag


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
    # 第二个有效器件 R2，用于验证跨器件查询链路拦截和独立查询。
    lines.extend(
        [
            _rec({"type": "COMPONENT", "ticket": 8, "id": "comp-r2-a"}, {"x": 300, "y": 100}),
            _rec({"type": "ATTR", "ticket": 9, "id": "attr-r2-ref-a"}, {"parentId": "comp-r2-a", "key": "Designator", "value": "R2"}),
            _rec(
                {"type": "ATTR", "ticket": 10, "id": "attr-r2-desc-a"},
                {
                    "parentId": "comp-r2-a",
                    "key": "Description",
                    "value": "第二个电阻说明",
                    "x": None,
                    "y": None,
                    "rotation": None,
                    "keyVisible": None,
                    "valueVisible": None,
                    "zIndex": 15,
                },
            ),
        ]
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
    def test_native_save_can_normalize_the_legacy_hidden_description_only(self):
        original = {
            "key": "Description", "x": None, "y": None, "rotation": 0,
            "keyVisible": False, "valueVisible": False, "version": "2.0",
            "groupId": "", "zIndex": 472,
        }
        saved = {key: value for key, value in original.items() if key not in {"version", "groupId"}}
        saved["zIndex"] = 36
        self.assertEqual(
            target_presentation_change(original, saved),
            {"version": ["2.0", None], "groupId": ["", None], "zIndex": [472, 36]},
        )
        self.assertEqual(target_presentation_change(original | {"groupId": "existing"}, saved), {})
        self.assertEqual(target_presentation_change(original | {"version": "3.0"}, saved), {})
        self.assertEqual(target_presentation_change(original, saved | {"valueVisible": True}), {})
        self.assertEqual(target_presentation_change(original, saved | {"x": 12}), {})
        self.assertEqual(target_presentation_change(original, saved | {"groupId": None}), {})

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

    def _prepare_confirmed_task(self, tmp_dir: Path):
        project = _create_synthetic_project(tmp_dir / "proj")
        task_dir = tmp_dir / "task"
        init_task(project, "只修改 R1 的说明字段", model_id="unit-test-model", task_dir=task_dir)
        q1 = find_component_step(task_dir, "R1")["result"]
        get_attribute_step(task_dir, q1["component_id"], "Description", use_eda_probe=False)
        plan = create_plan_step(task_dir, "原始电阻说明 [已批准]")["plan"]
        confirm_plan_step(task_dir, confirmed_by="user", expected_plan_sha256=plan["plan_sha256"])
        return project, task_dir

    def test_tampered_confirmation_rejected_before_copy_or_cli(self):
        with TemporaryDirectory(prefix="BoardGuard-确认篡改-") as tmp:
            tmp_dir = Path(tmp)
            _, task_dir = self._prepare_confirmed_task(tmp_dir)
            sentinel, flag = _make_verified_cli_sentinel(tmp_dir)

            confirm_path = task_dir / "04_confirmation.json"
            original_confirmation = json.loads(confirm_path.read_text(encoding="utf-8"))

            # 1. 改动确认记录里的目标新值，保留原计划和契约不变。
            tampered_target = json.loads(json.dumps(original_confirmation))
            tampered_target["frozen_target"]["new_value"] = "被篡改的说明"
            confirm_path.write_text(json.dumps(tampered_target, ensure_ascii=False, indent=2), encoding="utf-8")

            with mock.patch("boardguard.workflow.session.execute_whitelisted_edit") as mock_edit:
                with self.assertRaises(BoardGuardError) as ctx:
                    execute_and_verify_step(task_dir, cli=str(sentinel))
            self.assertEqual(ctx.exception.code, "CONFIRMATION_MISMATCH")
            self.assertIn("frozen_target", ctx.exception.details.get("mismatched_fields", []))
            mock_edit.assert_not_called()
            self.assertFalse(flag.exists())
            self.assertFalse((task_dir / "05_candidate_copy").exists())
            self.assertFalse((task_dir / "05_baseline_snapshot").exists())

            calls = json.loads((task_dir / "tool_calls.json").read_text(encoding="utf-8"))
            self.assertEqual(calls[-1]["step"], "execute-and-verify")
            self.assertFalse(calls[-1]["ok"])
            self.assertEqual(calls[-1]["error"]["error_code"], "CONFIRMATION_MISMATCH")

            # 2. 确认记录里其余四项重复保存字段不一致时同样返回 CONFIRMATION_MISMATCH。
            for field_name, mutated in (
                ("frozen_operation", "other_op"),
                ("project_path", str(tmp_dir / "other-proj")),
                ("baseline_files", {"demo.eprj3": "0" * 64}),
                ("allowed_scope", {"allowed_operations": ["other"]}),
            ):
                candidate_conf = json.loads(json.dumps(original_confirmation))
                candidate_conf[field_name] = mutated
                confirm_path.write_text(json.dumps(candidate_conf, ensure_ascii=False, indent=2), encoding="utf-8")
                with mock.patch("boardguard.workflow.session.execute_whitelisted_edit") as mock_edit:
                    with self.assertRaises(BoardGuardError) as ctx_field:
                        execute_and_verify_step(task_dir, cli=str(sentinel))
                self.assertEqual(ctx_field.exception.code, "CONFIRMATION_MISMATCH")
                self.assertIn(field_name, ctx_field.exception.details.get("mismatched_fields", []))
                mock_edit.assert_not_called()
                self.assertFalse(flag.exists())
                self.assertFalse((task_dir / "05_candidate_copy").exists())

    def test_tampered_contract_with_resigned_sha256_rejected_before_copy_or_cli(self):
        with TemporaryDirectory(prefix="BoardGuard-契约重签篡改-") as tmp:
            tmp_dir = Path(tmp)
            _, task_dir = self._prepare_confirmed_task(tmp_dir)
            sentinel, flag = _make_verified_cli_sentinel(tmp_dir)

            contract_path = task_dir / "04_contract.json"
            confirm_path = task_dir / "04_confirmation.json"

            # 改动契约目标值，并同步更新确认记录中的 contract_sha256。
            contract = json.loads(contract_path.read_text(encoding="utf-8"))
            contract["after"] = "被同步重签篡改的目标值"
            contract_path.write_text(json.dumps(contract, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")

            confirmation = json.loads(confirm_path.read_text(encoding="utf-8"))
            confirmation["contract_sha256"] = canonical_sha256(contract)
            confirm_path.write_text(json.dumps(confirmation, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")

            with mock.patch("boardguard.workflow.session.execute_whitelisted_edit") as mock_edit:
                with self.assertRaises(BoardGuardError) as ctx:
                    execute_and_verify_step(task_dir, cli=str(sentinel))
            self.assertEqual(ctx.exception.code, "CONTRACT_TAMPERED")
            mock_edit.assert_not_called()
            self.assertFalse(flag.exists())
            self.assertFalse((task_dir / "05_candidate_copy").exists())
            self.assertFalse((task_dir / "05_baseline_snapshot").exists())

            calls = json.loads((task_dir / "tool_calls.json").read_text(encoding="utf-8"))
            self.assertEqual(calls[-1]["step"], "execute-and-verify")
            self.assertFalse(calls[-1]["ok"])
            self.assertEqual(calls[-1]["error"]["error_code"], "CONTRACT_TAMPERED")

    def test_tampered_plan_body_rejected_before_copy_or_cli(self):
        with TemporaryDirectory(prefix="BoardGuard-计划篡改-") as tmp:
            tmp_dir = Path(tmp)
            _, task_dir = self._prepare_confirmed_task(tmp_dir)
            sentinel, flag = _make_verified_cli_sentinel(tmp_dir)

            plan_path = task_dir / "03_plan.json"
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            plan["target"]["new_value"] = "被改动但指纹未改"
            plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")

            with mock.patch("boardguard.workflow.session.execute_whitelisted_edit") as mock_edit:
                with self.assertRaises(BoardGuardError) as ctx:
                    execute_and_verify_step(task_dir, cli=str(sentinel))
            self.assertEqual(ctx.exception.code, "PLAN_TAMPERED")
            mock_edit.assert_not_called()
            self.assertFalse(flag.exists())
            self.assertFalse((task_dir / "05_candidate_copy").exists())

    def test_task_get_attribute_enforces_query_order_before_read_or_cli(self):
        with TemporaryDirectory(prefix="BoardGuard-查询顺序-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            task_dir = tmp_dir / "task"
            sentinel, flag = _make_verified_cli_sentinel(tmp_dir)
            init_task(project, "修改 R1 的说明字段", model_id="unit-test-model", task_dir=task_dir)

            # 1. 新任务未执行 find-component 直接查属性 -> MISSING_PREREQUISITE，未读属性且未调用嘉立创。
            with mock.patch("boardguard.workflow.session.get_component_attribute") as mock_get_attr:
                with self.assertRaises(BoardGuardError) as ctx_missing:
                    get_attribute_step(task_dir, "comp-r1-a", "Description", cli=str(sentinel), use_eda_probe=True)
            self.assertEqual(ctx_missing.exception.code, "MISSING_PREREQUISITE")
            mock_get_attr.assert_not_called()
            self.assertFalse(flag.exists())
            self.assertFalse((task_dir / "02_get_attribute.json").exists())

            # 2. 先查找 R1（comp-r1-a），再拿第二个有效器件 R2 的 ID（comp-r2-a）查属性 -> QUERY_CHAIN_MISMATCH，未读属性且未调用嘉立创。
            q1 = find_component_step(task_dir, "R1")["result"]
            self.assertEqual(q1["component_id"], "comp-r1-a")
            with mock.patch("boardguard.workflow.session.get_component_attribute") as mock_get_attr:
                with self.assertRaises(BoardGuardError) as ctx_mismatch:
                    get_attribute_step(task_dir, "comp-r2-a", "Description", cli=str(sentinel), use_eda_probe=True)
            self.assertEqual(ctx_mismatch.exception.code, "QUERY_CHAIN_MISMATCH")
            mock_get_attr.assert_not_called()
            self.assertFalse(flag.exists())
            self.assertFalse((task_dir / "02_get_attribute.json").exists())

            calls = json.loads((task_dir / "tool_calls.json").read_text(encoding="utf-8"))
            self.assertEqual(calls[1]["step"], "get-attribute")
            self.assertEqual(calls[1]["error"]["error_code"], "MISSING_PREREQUISITE")
            self.assertEqual(calls[3]["step"], "get-attribute")
            self.assertEqual(calls[3]["error"]["error_code"], "QUERY_CHAIN_MISMATCH")

            # 3. 切换查找目标后，不能用上一个器件的属性结果生成计划。
            get_attribute_step(task_dir, "comp-r1-a", "Description", use_eda_probe=False)
            q1_r2 = find_component_step(task_dir, "R2")["result"]
            self.assertEqual(q1_r2["component_id"], "comp-r2-a")
            with self.assertRaises(BoardGuardError) as ctx_stale:
                create_plan_step(task_dir, "用旧属性结果生成计划")
            self.assertEqual(ctx_stale.exception.code, "QUERY_CHAIN_MISMATCH")

    def test_standalone_get_attribute_with_project_preserved(self):
        with TemporaryDirectory(prefix="BoardGuard-独立只读-") as tmp:
            project = _create_synthetic_project(Path(tmp) / "proj")
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    "-m",
                    "boardguard",
                    "get-attribute",
                    "--project",
                    str(project),
                    "--component-id",
                    "comp-r2-a",
                    "--field",
                    "Description",
                    "--no-eda-probe",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["result"]["designator"], "R2")
            self.assertEqual(payload["result"]["current_value"], "第二个电阻说明")

    def test_create_plan_step_append_text_keyword_only_preserves_whitespace_and_validates(self):
        with TemporaryDirectory(prefix="BoardGuard-追加拼接单测-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            # 给 R1 原说明加入尾随空格和换行，验证原文和后缀的空格与换行都按原样保留。
            sch_path = project / "sch" / "Schematic1" / "P1.esch2"
            sch_text = sch_path.read_text(encoding="utf-8").replace(
                '"value": "原始电阻说明"',
                '"value": "第一行说明 \\n第二行说明 "',
            )
            sch_path.write_text(sch_text, encoding="utf-8")

            task_dir = tmp_dir / "task"
            init_task(project, "在 R1 说明末尾追加备注", model_id="unit-test-model", task_dir=task_dir)
            q1 = find_component_step(task_dir, "R1")["result"]
            q2 = get_attribute_step(task_dir, q1["component_id"], "Description", use_eda_probe=False)["result"]
            self.assertEqual(q2["current_value"], "第一行说明 \n第二行说明 ")

            # 1. append_text 必须为仅限关键字参数，按位置传入应抛 TypeError。
            with self.assertRaises(TypeError):
                create_plan_step(task_dir, None, "update_schematic_description", " [追加]")

            # 2. 同时传入 new_value 和 append_text -> CONFLICTING_PLAN_VALUE。
            with self.assertRaises(BoardGuardError) as ctx_both:
                create_plan_step(task_dir, "整段替换", append_text=" [追加]")
            self.assertEqual(ctx_both.exception.code, "CONFLICTING_PLAN_VALUE")
            self.assertFalse((task_dir / "03_plan.json").exists())

            # 3. 空白 append_text（空串、空格、换行）-> INVALID_APPEND_TEXT。
            for bad_suffix in ("", "   ", " \n\t "):
                with self.assertRaises(BoardGuardError) as ctx_blank:
                    create_plan_step(task_dir, append_text=bad_suffix)
                self.assertEqual(ctx_blank.exception.code, "INVALID_APPEND_TEXT")
            self.assertFalse((task_dir / "03_plan.json").exists())

            # 4. 正常追加：原样拼接 current_value + append_text，保留前导空格、尾随空格与换行。
            suffix = " \n[BoardGuard 追加测试] "
            plan = create_plan_step(task_dir, append_text=suffix)["plan"]
            self.assertEqual(plan["target"]["edit_mode"], EDIT_MODE_APPEND)
            self.assertEqual(plan["target"]["append_text"], suffix)
            self.assertEqual(plan["target"]["current_value"], "第一行说明 \n第二行说明 ")
            self.assertEqual(plan["target"]["new_value"], "第一行说明 \n第二行说明  \n[BoardGuard 追加测试] ")

            # 5. 追加计划可正常确认冻结并通过 verify_frozen_contract，契约仍为标准 V1 结构。
            frozen = confirm_plan_step(task_dir, confirmed_by="user", expected_plan_sha256=plan["plan_sha256"])
            self.assertEqual(
                frozen["contract"],
                {
                    "version": 1,
                    "designator": "R1",
                    "field": "Description",
                    "before": "第一行说明 \n第二行说明 ",
                    "after": "第一行说明 \n第二行说明  \n[BoardGuard 追加测试] ",
                },
            )
            verify_frozen_contract(plan, frozen["confirmation"], frozen["contract"], compute_manifest(project))

            # 6. 若有人篡改追加计划中的 new_value 使其删掉旧文字（即使重算 plan_sha256），仍须拦截 PLAN_TAMPERED。
            tampered_plan = json.loads(json.dumps(plan, ensure_ascii=False))
            tampered_plan["target"]["new_value"] = "删掉原文后的内容"
            tampered_plan["plan_sha256"] = compute_plan_sha256(tampered_plan)
            with self.assertRaises(BoardGuardError) as ctx_tamper:
                confirm_plan_step(task_dir, confirmed_by="user", expected_plan_sha256=tampered_plan["plan_sha256"])
            self.assertEqual(ctx_tamper.exception.code, "PLAN_HASH_MISMATCH")
            (task_dir / "03_plan.json").write_text(
                json.dumps(tampered_plan, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            with self.assertRaises(BoardGuardError) as ctx_tamper2:
                confirm_plan_step(task_dir, confirmed_by="user", expected_plan_sha256=tampered_plan["plan_sha256"])
            self.assertEqual(ctx_tamper2.exception.code, "PLAN_TAMPERED")

    def test_legacy_replace_plan_without_edit_mode_remains_readable_and_confirmable(self):
        with TemporaryDirectory(prefix="BoardGuard-旧计划兼容-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_synthetic_project(tmp_dir / "proj")
            task_dir = tmp_dir / "task"
            init_task(project, "把 R1 说明替换为新说明", model_id="legacy-model", task_dir=task_dir)
            q1 = find_component_step(task_dir, "R1")["result"]
            q2 = get_attribute_step(task_dir, q1["component_id"], "Description", use_eda_probe=False)["result"]
            baseline_manifest = compute_manifest(project)

            # 模拟升级前落盘的旧整段计划（target 中不含 edit_mode 和 append_text）。
            legacy_body = {
                "plan_version": 1,
                "operation": "update_schematic_description",
                "user_task": "把 R1 说明替换为新说明",
                "project_path": str(project.resolve()),
                "baseline_files": baseline_manifest,
                "target": {
                    "designator": q2["designator"],
                    "component_id": q2["component_id"],
                    "sheet_uuid": q2["sheet_uuid"],
                    "schematic_path": q2["schematic_path"],
                    "field": "Description",
                    "attribute_key": q2["attribute_key"],
                    "attribute_id": q2["attribute_id"],
                    "current_value": q2["current_value"],
                    "new_value": "旧版本完整替换说明",
                    "value_source": q2["value_source"],
                },
                "allowed_scope": {
                    "allowed_operations": ["update_schematic_description"],
                    "allowed_files": sorted({q2["schematic_path"], q2["index_path"]}),
                    "allowed_change": "仅修改 R1 的 Description",
                    "protected_scope": "其余内容禁止改动",
                },
            }
            legacy_plan = {
                **legacy_body,
                "status": "PENDING_CONFIRMATION",
                "plan_sha256": canonical_sha256(legacy_body),
                "created_at": "2026-12-08T00:00:00+00:00",
            }
            (task_dir / "03_plan.json").write_text(
                json.dumps(legacy_plan, ensure_ascii=False, indent=2), encoding="utf-8"
            )

            frozen = confirm_plan_step(task_dir, confirmed_by="user", expected_plan_sha256=legacy_plan["plan_sha256"])
            contract, _ = verify_frozen_contract(
                legacy_plan, frozen["confirmation"], frozen["contract"], baseline_manifest
            )
            self.assertEqual(contract["before"], "原始电阻说明")
            self.assertEqual(contract["after"], "旧版本完整替换说明")


if __name__ == "__main__":
    unittest.main()
