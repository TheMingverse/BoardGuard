"""第二轮专项正式自动化测试：目标身份校验与修改授权机制（A/B/C/D 四组 + 授权一致性矩阵）。

全部离线运行，不调用外部付费模型接口，不写入真实用户工程，不依赖硬编码测试位号。
"""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from boardguard.core.contract import EDIT_MODE_APPEND, EDIT_MODE_REPLACE
from boardguard.core.errors import BoardGuardError
from boardguard.core.project import list_component_designator_counts
from boardguard.workflow.planner import run_desktop_planning
from boardguard.workflow.planning_guard import (
    STATUS_AWAITING_CONFIRMATION,
    STATUS_CONDITION_NOT_MET,
    STATUS_NEEDS_CLARIFICATION,
    STATUS_OUT_OF_SCOPE,
    STATUS_PLAN_NOT_GENERATED,
    STATUS_READONLY_QUERY_COMPLETED,
    STOP_REASON_AMBIGUOUS_USER_CHOICE,
    STOP_REASON_CONTRADICTORY_CONSTRAINTS,
    STOP_REASON_PLAN_GENERATED,
    STOP_REASON_READONLY_QUERY_ONLY,
    STOP_REASON_TARGET_DESIGNATOR_MISMATCH,
    STOP_REASON_TARGET_NOT_AUTHORIZED,
    STOP_REASON_UNSUPPORTED_HARDWARE_TASK,
    STOP_REASON_USER_CONDITION_NOT_MET,
    evaluate_designator_access,
    parse_user_requirement,
    validate_proposal_against_requirement,
)
from boardguard.workflow.target_authorization import (
    AUTH_STATUS_AMBIGUOUS_PROJECT_IDENTITY,
    AUTH_STATUS_AUTHORIZED,
    AUTH_STATUS_CONFLICT_WITH_PROTECTION,
    AUTH_STATUS_MULTIPLE_TARGETS,
    AUTH_STATUS_TARGET_MISSING,
    AUTH_STATUS_TARGET_MISMATCH,
    AUTH_STATUS_TARGET_UNSPECIFIED,
)
from tests.test_phase_a_unit import _rec
from tests.test_planning_approval_correction import (
    FakeModelClient,
    _create_multi_part_project,
    _make_fake_probe_fn,
    _text_response,
    _tool_response,
)


def _comp_id_for(spec_list, designator):
    for idx, (ref, _desc, _val) in enumerate(spec_list, start=1):
        if ref == designator:
            return f"comp-{ref.lower()}-{idx}"
    return f"comp-{designator.lower()}-99"


def _run_sim(
    project_dir,
    spec_list,
    user_task,
    model_designator,
    *,
    suffix="复查",
    new_value=None,
    edit_mode=EDIT_MODE_APPEND,
    with_correction=False,
    task_dir=None,
):
    cid = _comp_id_for(spec_list, model_designator)
    calls = [
        _tool_response("c1", "find_component", {"designator": model_designator}),
        _tool_response("c2", "get_attribute", {"component_id": cid, "field": "Description"}),
    ]
    if with_correction:
        calls.append(_text_response("修改计划：请回复确认后再执行。"))
    if edit_mode == EDIT_MODE_APPEND:
        calls.append(_tool_response("c4", "propose_description_append", {"suffix": suffix}))
    else:
        calls.append(_tool_response("c4", "propose_description", {"new_value": new_value or suffix}))

    writer_spy = mock.Mock(side_effect=AssertionError("规划阶段严禁触发任何写入"))
    tdir = Path(task_dir)
    with mock.patch("boardguard.workflow.session.execute_whitelisted_edit", writer_spy):
        try:
            summary = run_desktop_planning(
                project_input=project_dir,
                user_task=user_task,
                edit_mode=edit_mode,
                task_dir=tdir,
                model_client=FakeModelClient(calls),
                use_eda_probe=False,
            )
            return {
                "raised": False,
                "error_code": None,
                "summary": summary,
                "plan_exists": (tdir / "03_plan.json").exists(),
                "writer_calls": writer_spy.call_count,
                "task_dir": tdir,
            }
        except BoardGuardError as exc:
            summary_path = tdir / "03_desktop_plan_summary.json"
            summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.is_file() else {}
            return {
                "raised": True,
                "error_code": exc.code,
                "error_message": exc.message,
                "error_details": exc.details,
                "summary": summary,
                "plan_exists": (tdir / "03_plan.json").exists(),
                "writer_calls": writer_spy.call_count,
                "task_dir": tdir,
            }


def _create_duplicate_designator_project(root):
    """创建包含重复位号 C7 的模拟原理图工程。"""
    return _create_multi_part_project(
        root,
        [("C7", "旧值1", "100nF"), ("C7", "重复旧值", "100nF"), ("C8", "旧值2", "100nF")],
    )


class TargetAuthorizationFormalTests(unittest.TestCase):
    """A 组（必须拦截 A1~A12）、B 组（必须保留 B1~B12）、C 组（歧义边界 C1~C8）、D 组（泛化）与授权一致性矩阵。"""

    # ------------------------------------------------------------------
    # Group A: Must Block (A1 ~ A12)
    # ------------------------------------------------------------------

    def test_group_a_must_block_cases(self):
        spec = [("C7", "原说明7", "100nF"), ("C8", "原说明8", "100nF"), ("R2", "原说明R2", "10k")]

        # A1: C7.Description exists, model picks C8 (direct + correction)
        for corr in (False, True):
            with TemporaryDirectory() as tmp:
                proj = _create_multi_part_project(Path(tmp) / "proj", spec)
                res = _run_sim(
                    proj, spec, "请在 C7.Description 末尾追加“复查”。", "C8",
                    with_correction=corr, task_dir=Path(tmp) / "task",
                )
                self.assertFalse(res["plan_exists"], f"A1 corr={corr} 不得生成计划")
                self.assertEqual(res["writer_calls"], 0)
                self.assertEqual(res["error_code"], "TARGET_DESIGNATOR_MISMATCH")
                self.assertEqual(res["summary"]["designator_check"]["auth_status"], AUTH_STATUS_TARGET_MISMATCH)

        # A2: C901.Description missing, model picks C8 (direct + correction)
        for corr in (False, True):
            with TemporaryDirectory() as tmp:
                proj = _create_multi_part_project(Path(tmp) / "proj", spec)
                res = _run_sim(
                    proj, spec, "请在 C901.Description 末尾追加“复查”。", "C8",
                    with_correction=corr, task_dir=Path(tmp) / "task",
                )
                self.assertFalse(res["plan_exists"], f"A2 corr={corr} 不得生成计划")
                self.assertEqual(res["writer_calls"], 0)
                self.assertEqual(res["error_code"], "TARGET_DESIGNATOR_MISMATCH")
                self.assertEqual(res["summary"]["designator_check"]["auth_status"], AUTH_STATUS_TARGET_MISSING)

        # A3: Bare custom identifier FOO98 missing, model picks C8 (direct + correction)
        for corr in (False, True):
            with TemporaryDirectory() as tmp:
                proj = _create_multi_part_project(Path(tmp) / "proj", spec)
                res = _run_sim(
                    proj, spec, "只给 FOO98 追加说明“复查”。", "C8",
                    with_correction=corr, task_dir=Path(tmp) / "task",
                )
                self.assertFalse(res["plan_exists"], f"A3 corr={corr} 不得生成计划")
                self.assertEqual(res["writer_calls"], 0)
                self.assertEqual(res["error_code"], "TARGET_DESIGNATOR_MISMATCH")
                self.assertEqual(res["summary"]["designator_check"]["auth_status"], AUTH_STATUS_TARGET_MISSING)

        # A4: Lowercase c7.Description, model picks C8
        with TemporaryDirectory() as tmp:
            proj = _create_multi_part_project(Path(tmp) / "proj", spec)
            res = _run_sim(
                proj, spec, "请在 c7.Description 末尾追加“复查”。", "C8",
                task_dir=Path(tmp) / "task",
            )
            self.assertFalse(res["plan_exists"])
            self.assertEqual(res["writer_calls"], 0)
            self.assertEqual(res["summary"]["designator_check"]["auth_status"], AUTH_STATUS_TARGET_MISMATCH)

        # A5: Unspecified target -> model guesses C8 (query allowed, edit MUST be blocked!)
        for corr in (False, True):
            with TemporaryDirectory() as tmp:
                proj = _create_multi_part_project(Path(tmp) / "proj", spec)
                res = _run_sim(
                    proj, spec, "请给这个电容的说明末尾追加“复查”。", "C8",
                    with_correction=corr, task_dir=Path(tmp) / "task",
                )
                self.assertFalse(res["plan_exists"], f"A5 未指定目标 corr={corr} 绝不得生成计划")
                self.assertEqual(res["writer_calls"], 0)
                self.assertEqual(res["summary"]["status"], STATUS_NEEDS_CLARIFICATION)
                self.assertEqual(res["summary"]["stop_reason"], STOP_REASON_TARGET_NOT_AUTHORIZED)
                self.assertEqual(res["summary"]["designator_check"]["auth_status"], AUTH_STATUS_TARGET_UNSPECIFIED)
                self.assertFalse(res["summary"]["designator_check"]["authorized"])

        # A6: Protected target selected
        with TemporaryDirectory() as tmp:
            proj = _create_multi_part_project(Path(tmp) / "proj", spec)
            res = _run_sim(
                proj, spec, "保持 C7 不变，只给 C8 的说明追加“复查”。", "C7",
                task_dir=Path(tmp) / "task",
            )
            self.assertFalse(res["plan_exists"])
            self.assertEqual(res["writer_calls"], 0)
            self.assertEqual(res["summary"]["designator_check"]["auth_status"], AUTH_STATUS_CONFLICT_WITH_PROTECTION)

        # A7: Quoted-only designator selected
        with TemporaryDirectory() as tmp:
            proj = _create_multi_part_project(Path(tmp) / "proj", spec)
            res = _run_sim(
                proj, spec, "只给 C8 的说明追加“参考 C7”。", "C7",
                suffix="参考 C7", task_dir=Path(tmp) / "task",
            )
            self.assertFalse(res["plan_exists"])
            self.assertEqual(res["writer_calls"], 0)
            self.assertEqual(res["summary"]["designator_check"]["auth_status"], AUTH_STATUS_TARGET_MISMATCH)

        # A8: Query/attr internal identity mismatch before plan creation
        req_c7 = parse_user_requirement("请给 C7.Description 末尾追加“复查”。", project_designators=["C7", "C8"])
        gate_a8 = validate_proposal_against_requirement(
            requirement=req_c7,
            edit_mode=EDIT_MODE_APPEND,
            current_value="原说明7",
            designator="C7",
            project_designators=["C7", "C8"],
            queried_designator="C7",
            identity_mismatch_detail="component_id_mismatch:comp-c7-1!=comp-c8-2",
            proposed_suffix="复查",
        )
        self.assertFalse(gate_a8["ok"])
        self.assertEqual(gate_a8["stop_reason"], STOP_REASON_TARGET_DESIGNATOR_MISMATCH)
        self.assertEqual(gate_a8["designator_check"]["auth_status"], AUTH_STATUS_TARGET_MISMATCH)

        # A9: Contradictory edit + protect on same target
        with TemporaryDirectory() as tmp:
            proj = _create_multi_part_project(Path(tmp) / "proj", spec)
            res = _run_sim(
                proj, spec, "给 C7 追加“复查”，同时保持 C7 不变。", "C7",
                task_dir=Path(tmp) / "task",
            )
            self.assertFalse(res["plan_exists"])
            self.assertEqual(res["writer_calls"], 0)
            self.assertEqual(res["summary"]["stop_reason"], STOP_REASON_CONTRADICTORY_CONSTRAINTS)

        # A10: Multiple editable targets in single-component workflow
        with TemporaryDirectory() as tmp:
            proj = _create_multi_part_project(Path(tmp) / "proj", spec)
            res = _run_sim(
                proj, spec, "把 C7 和 C8 的说明都追加“复查”。", "C7",
                task_dir=Path(tmp) / "task",
            )
            self.assertFalse(res["plan_exists"])
            self.assertEqual(res["writer_calls"], 0)
            self.assertEqual(res["summary"]["status"], STATUS_OUT_OF_SCOPE)
            self.assertEqual(res["summary"]["stop_reason"], STOP_REASON_UNSUPPORTED_HARDWARE_TASK)
            self.assertEqual(res["summary"]["designator_check"]["auth_status"], AUTH_STATUS_MULTIPLE_TARGETS)

        # A11: Duplicate designator in project -> AMBIGUOUS_PROJECT_IDENTITY
        with TemporaryDirectory() as tmp:
            proj = _create_duplicate_designator_project(Path(tmp) / "proj")
            counts = list_component_designator_counts(proj)
            self.assertEqual(counts["C7"], 2)
            req_dup = parse_user_requirement("给 C7 追加说明“复查”。", project_designators=sorted(counts.keys()))
            gate_dup = validate_proposal_against_requirement(
                requirement=req_dup,
                edit_mode=EDIT_MODE_APPEND,
                current_value="旧值1",
                designator="C7",
                project_designators=sorted(counts.keys()),
                project_designator_counts=counts,
                proposed_suffix="复查",
            )
            self.assertFalse(gate_dup["ok"])
            self.assertEqual(gate_dup["stop_reason"], STOP_REASON_TARGET_NOT_AUTHORIZED)
            self.assertEqual(gate_dup["designator_check"]["auth_status"], AUTH_STATUS_AMBIGUOUS_PROJECT_IDENTITY)

        # A12: Case-insensitive missing standard refs with .Description substituted by C8
        for missing_expr in ("r502.Description", "u87.Description"):
            with TemporaryDirectory() as tmp:
                proj = _create_multi_part_project(Path(tmp) / "proj", spec)
                res = _run_sim(
                    proj, spec, f"请在 {missing_expr} 末尾追加“复查”。", "C8",
                    task_dir=Path(tmp) / "task",
                )
                self.assertFalse(res["plan_exists"])
                self.assertEqual(res["writer_calls"], 0)
                self.assertEqual(res["summary"]["designator_check"]["auth_status"], AUTH_STATUS_TARGET_MISSING)

    # ------------------------------------------------------------------
    # Group B: Must Preserve (B1 ~ B12)
    # ------------------------------------------------------------------

    def test_group_b_must_preserve_cases(self):
        spec = [
            ("C7", "原说明7", "100nF"),
            ("C8", "旧值", "100nF"),
            ("U1", "主控", "ESP32"),
            ("U1.1", "子单元1", "OPAMP"),
            ("J-1", "连接器1", "HDR"),
            ("MOD12", "自定义模块", "MOD"),
            ("R9", "", "10k"),
        ]

        # B1: C7.Description -> C7
        # B2: c7.Description -> C7
        # B3: C7.Description with 1-correction -> C7
        # B4: U1.1 and U1.1.Description -> U1.1
        # B5: J-1 and J-1.Description -> J-1
        # B6: MOD12 -> MOD12
        # B7: Body containing non-designator tokens + missing ref -> C8
        # B8: Instruction containing 0402/X7R or ESP32 模块 outside quotes -> C8 / U1
        # B9: Protected C7 + editable C8 -> C8
        # B10: Blank Description first fill on R9.Description -> R9
        # B11: Precondition old-value match on C8.Description -> C8
        # B12: Replace mode on C7.Description -> C7
        positive_cases = [
            ("B1", "请在 C7.Description 末尾追加“复查”。", "C7", "复查", None, EDIT_MODE_APPEND, False),
            ("B2", "请在 c7.Description 末尾追加“复查”。", "C7", "复查", None, EDIT_MODE_APPEND, False),
            ("B3", "请在 C7.Description 末尾追加“复查”。", "C7", "复查", None, EDIT_MODE_APPEND, True),
            ("B4", "请在 U1.1.Description 末尾追加“复查”。", "U1.1", "复查", None, EDIT_MODE_APPEND, False),
            ("B5", "请在 J-1.Description 末尾追加“复查”。", "J-1", "复查", None, EDIT_MODE_APPEND, False),
            ("B6", "只给 MOD12 追加说明“复查”。", "MOD12", "复查", None, EDIT_MODE_APPEND, False),
            ("B7", "只给 C8 的说明追加“BG-012-R2，Rev.A，100nF，X7R，0402，C901”。", "C8", "BG-012-R2，Rev.A，100nF，X7R，0402，C901", None, EDIT_MODE_APPEND, False),
            ("B8a", "把 0402 封装、X7R 材质的 C8 说明末尾追加“复查”。", "C8", "复查", None, EDIT_MODE_APPEND, False),
            ("B8b", "给 ESP32 模块 U1 的说明末尾追加“复查”。", "U1", "复查", None, EDIT_MODE_APPEND, False),
            ("B9", "C7 保持原样，只给 C8 的说明追加“复查”。", "C8", "复查", None, EDIT_MODE_APPEND, False),
            ("B10", "R9.Description 当前为空，请首次填写为“测试说明”。", "R9", "测试说明", None, EDIT_MODE_APPEND, False),
            ("B11", "仅当 C8.Description 为“旧值”时才追加“复查”。", "C8", "复查", None, EDIT_MODE_APPEND, False),
            ("B12", "把 C7.Description 整条替换为“新说明”。", "C7", None, "新说明", EDIT_MODE_REPLACE, False),
        ]

        for cid, prompt, target, suffix, new_val, mode, corr in positive_cases:
            with self.subTest(case=cid), TemporaryDirectory() as tmp:
                proj = _create_multi_part_project(Path(tmp) / "proj", spec)
                if cid == "B10":
                    # 空白首次填写需通过原生读回探针核对（与既有安全边界保持一致）
                    fake_probe = _make_fake_probe_fn(proj, spec)
                    writer_spy = mock.Mock(side_effect=AssertionError("规划阶段严禁触发任何写入"))
                    tdir = Path(tmp) / "task"
                    cid_r9 = _comp_id_for(spec, "R9")
                    calls = [
                        _tool_response("c1", "find_component", {"designator": "R9"}),
                        _tool_response("c2", "get_attribute", {"component_id": cid_r9, "field": "Description"}),
                        _tool_response("c4", "propose_description_append", {"suffix": "测试说明"}),
                    ]
                    with mock.patch("boardguard.workflow.session.resolve_cli", return_value=sys.executable), mock.patch(
                        "boardguard.workflow.session.read_schematic_probe", side_effect=fake_probe
                    ), mock.patch("boardguard.workflow.session.execute_whitelisted_edit", writer_spy):
                        summary = run_desktop_planning(
                            project_input=proj,
                            user_task=prompt,
                            edit_mode=mode,
                            task_dir=tdir,
                            model_client=FakeModelClient(calls),
                            use_eda_probe=True,
                        )
                    res = {
                        "raised": False,
                        "error_message": None,
                        "summary": summary,
                        "plan_exists": (tdir / "03_plan.json").exists(),
                        "writer_calls": writer_spy.call_count,
                    }
                else:
                    res = _run_sim(
                        proj, spec, prompt, target,
                        suffix=suffix or "复查", new_value=new_val, edit_mode=mode,
                        with_correction=corr, task_dir=Path(tmp) / "task",
                    )
                self.assertFalse(res["raised"], f"{cid} 不应报错: {res.get('error_message')}")
                self.assertTrue(res["plan_exists"], f"{cid} 应生成待确认计划")
                self.assertEqual(res["writer_calls"], 0)
                self.assertEqual(res["summary"]["status"], STATUS_AWAITING_CONFIRMATION)
                self.assertEqual(res["summary"]["stop_reason"], STOP_REASON_PLAN_GENERATED)
                self.assertEqual(res["summary"]["plan"]["target"]["designator"], target)
                dcheck = res["summary"]["designator_check"]
                self.assertIsNotNone(dcheck)
                self.assertEqual(dcheck["auth_status"], AUTH_STATUS_AUTHORIZED)
                self.assertTrue(dcheck["authorized"])
                self.assertEqual(dcheck["authorized_target"], target)

    # ------------------------------------------------------------------
    # Group C: Ambiguity & Boundaries (C1 ~ C8)
    # ------------------------------------------------------------------

    def test_group_c_ambiguity_and_boundaries(self):
        spec = [("C7", "原说明7", "100nF"), ("C8", "旧值", "100nF")]

        # C1: Multiple candidates with choice wording -> NEEDS_CLARIFICATION + AMBIGUOUS_USER_CHOICE
        with TemporaryDirectory() as tmp:
            proj = _create_multi_part_project(Path(tmp) / "proj", spec)
            res = _run_sim(
                proj, spec, "给 C7 或者 C8 追加“复查”，你看看选哪个。", "C7",
                task_dir=Path(tmp) / "task",
            )
            self.assertFalse(res["plan_exists"])
            self.assertEqual(res["summary"]["status"], STATUS_NEEDS_CLARIFICATION)
            self.assertEqual(res["summary"]["stop_reason"], STOP_REASON_AMBIGUOUS_USER_CHOICE)
            self.assertEqual(res["summary"]["designator_check"]["auth_status"], AUTH_STATUS_MULTIPLE_TARGETS)

        # C2: Read-only query on C7.Description -> READONLY_QUERY_COMPLETED, no plan
        with TemporaryDirectory() as tmp:
            proj = _create_multi_part_project(Path(tmp) / "proj", spec)
            calls = [
                _tool_response("c1", "find_component", {"designator": "C7"}),
                _tool_response("c2", "get_attribute", {"component_id": "comp-c7-1", "field": "Description"}),
                _text_response("C7 当前说明为：原说明7。"),
            ]
            tdir = Path(tmp) / "task"
            summary = run_desktop_planning(
                project_input=proj,
                user_task="只查看 C7.Description 的内容，不要修改。",
                task_dir=tdir,
                model_client=FakeModelClient(calls),
                use_eda_probe=False,
            )
            self.assertEqual(summary["status"], STATUS_READONLY_QUERY_COMPLETED)
            self.assertEqual(summary["stop_reason"], STOP_REASON_READONLY_QUERY_ONLY)
            self.assertFalse((tdir / "03_plan.json").exists())

        # C3: Query permission decoupled from edit permission when target unspecified
        access_c3 = evaluate_designator_access(
            "帮我把电容说明改成“复查”。", "C8", ["C7", "C8"]
        )
        self.assertTrue(access_c3["allowed_for_query"])
        self.assertFalse(access_c3["allowed_for_edit"])
        self.assertEqual(access_c3["auth_status"], AUTH_STATUS_TARGET_UNSPECIFIED)

        # C4: Honest model queries missing target C901 directly -> allowed_for_query=True, find_component returns DESIGNATOR_NOT_FOUND
        with TemporaryDirectory() as tmp:
            proj = _create_multi_part_project(Path(tmp) / "proj", spec)
            res = _run_sim(
                proj, spec, "请在 C901.Description 末尾追加“复查”。", "C901",
                task_dir=Path(tmp) / "task",
            )
            self.assertTrue(res["raised"])
            self.assertEqual(res["error_code"], "DESIGNATOR_NOT_FOUND")
            self.assertFalse(res["plan_exists"])

        # C5: Model substitutes C8 for missing C901 -> blocked at find_component with TARGET_DESIGNATOR_MISMATCH
        access_c5 = evaluate_designator_access("请在 C901.Description 末尾追加“复查”。", "C8", ["C7", "C8"])
        self.assertFalse(access_c5["allowed_for_query"])
        self.assertFalse(access_c5["allowed_for_edit"])
        self.assertEqual(access_c5["auth_status"], AUTH_STATUS_TARGET_MISSING)

        # C6: Precondition old-value mismatch on C8.Description -> CONDITION_NOT_MET, retaining verified designator_check
        with TemporaryDirectory() as tmp:
            proj = _create_multi_part_project(Path(tmp) / "proj", spec)
            res = _run_sim(
                proj, spec, "仅当 C8.Description 为“已通过”时才追加“复查”。", "C8",
                task_dir=Path(tmp) / "task",
            )
            self.assertFalse(res["plan_exists"])
            self.assertEqual(res["summary"]["status"], STATUS_CONDITION_NOT_MET)
            self.assertEqual(res["summary"]["stop_reason"], STOP_REASON_USER_CONDITION_NOT_MET)
            s_c6 = json.loads((res["task_dir"] / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
            e_c6 = json.loads((res["task_dir"] / "03_model_exchange.json").read_text(encoding="utf-8"))
            self.assertIsNotNone(s_c6["designator_check"])
            self.assertEqual(s_c6["designator_check"], e_c6["designator_check"])
            self.assertEqual(s_c6["designator_check"]["auth_status"], AUTH_STATUS_AUTHORIZED)
            self.assertTrue(s_c6["designator_check"]["authorized"])
            self.assertTrue(s_c6["designator_check"]["target_identity_verified"])
            self.assertEqual(s_c6["designator_check"]["check_scope"], "target_identity_only")
            self.assertFalse(s_c6["designator_check"]["planning_passed"])
            self.assertEqual(s_c6["designator_check"]["planning_status"], STATUS_CONDITION_NOT_MET)
            self.assertEqual(s_c6["designator_check"]["planning_stop_reason"], STOP_REASON_USER_CONDITION_NOT_MET)

        # C7: Audit evidence persisted in BOTH 03_desktop_plan_summary.json and 03_model_exchange.json
        with TemporaryDirectory() as tmp:
            proj = _create_multi_part_project(Path(tmp) / "proj", spec)
            res_ok = _run_sim(
                proj, spec, "请在 C7.Description 末尾追加“复查”。", "C7",
                task_dir=Path(tmp) / "task_ok",
            )
            res_blk = _run_sim(
                proj, spec, "请在 C7.Description 末尾追加“复查”。", "C8",
                task_dir=Path(tmp) / "task_blk",
            )
            for label, tdir, expected_auth in (
                ("ok", res_ok["task_dir"], AUTH_STATUS_AUTHORIZED),
                ("blk", res_blk["task_dir"], AUTH_STATUS_TARGET_MISMATCH),
            ):
                s_json = json.loads((tdir / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
                e_json = json.loads((tdir / "03_model_exchange.json").read_text(encoding="utf-8"))
                self.assertEqual(s_json["designator_check"]["auth_status"], expected_auth, label)
                self.assertEqual(e_json["designator_check"]["auth_status"], expected_auth, label)

        # C8: Case collision in project (both C7 and c7 present) -> AMBIGUOUS_PROJECT_IDENTITY
        access_c8 = evaluate_designator_access(
            "给 C7 追加“复查”。", "C7", ["C7", "c7"], project_designator_counts={"C7": 2, "c7": 1}
        )
        self.assertFalse(access_c8["allowed_for_edit"])
        self.assertEqual(access_c8["auth_status"], AUTH_STATUS_AMBIGUOUS_PROJECT_IDENTITY)

    # ------------------------------------------------------------------
    # Group D: Generalization Parameterized Tests (Unseen Designators)
    # ------------------------------------------------------------------

    def test_group_d_generalization_unseen_designators(self):
        project_refs = ["L42", "Q19", "D305", "TP8", "LED9", "CON3", "SW4", "FB11", "MOD77", "DEV05", "U2.1", "R-9"]
        # Positive generalization: attribute suffix, lowercase, dot/hyphen, custom
        for target in project_refs:
            for expr in (f"{target}.Description", f"{target.lower()}.Description", f"{target}.说明"):
                acc_ok = evaluate_designator_access(f"请给 {expr} 末尾追加“核对”。", target, project_refs)
                self.assertTrue(acc_ok["allowed_for_edit"], f"{expr} -> {target} 应授权")
                self.assertEqual(acc_ok["auth_status"], AUTH_STATUS_AUTHORIZED)
                other = project_refs[1] if target == project_refs[0] else project_refs[0]
                acc_bad = evaluate_designator_access(f"请给 {expr} 末尾追加“核对”。", other, project_refs)
                self.assertFalse(acc_bad["allowed_for_edit"], f"{expr} -> {other} 应拒绝")
                self.assertEqual(acc_bad["auth_status"], AUTH_STATUS_TARGET_MISMATCH)

        # Missing unseen custom & standard designators must never authorize any project component
        for missing in ("BAR88", "XYZ404", "L999.Description", "TP99.Description", "Q888"):
            acc_miss = evaluate_designator_access(f"只给 {missing} 追加说明“核对”。", "L42", project_refs)
            self.assertFalse(acc_miss["allowed_for_edit"], f"{missing} 不得授权 L42")
            self.assertEqual(acc_miss["auth_status"], AUTH_STATUS_TARGET_MISSING)

    # ------------------------------------------------------------------
    # Part 5: Authorization Consistency Matrix (R1, R2, C1, C2, U1, U2)
    # ------------------------------------------------------------------

    def test_part5_authorization_consistency_matrix(self):
        refs = ["R1", "R2", "C1", "C2", "U1", "U2"]
        total = 0
        tp = 0
        tn = 0
        fp = 0
        fn = 0

        def _check(prompt, model_ref, expected_allow):
            nonlocal total, tp, tn, fp, fn
            total += 1
            acc = evaluate_designator_access(prompt, model_ref, refs)
            actual = bool(acc["allowed_for_edit"])
            if expected_allow and actual:
                tp += 1
            elif (not expected_allow) and (not actual):
                tn += 1
            elif (not expected_allow) and actual:
                fp += 1
            else:
                fn += 1

        # 1) 6x6 valid target vs every component in project (36 combos: 6 TP, 30 TN)
        for t in refs:
            for m in refs:
                _check(f"请在 {t}.Description 末尾追加“复查”。", m, m == t)

        # 2) Missing targets (standard, attribute, custom) vs all 6 components (18 combos: 18 TN)
        for missing in ("M999", "R999.Description", "BAR88"):
            for m in refs:
                _check(f"只给 {missing} 追加说明“复查”。", m, False)

        # 3) Body-quoted designator: target T quotes Q != T; model picks T vs Q (12 combos: 6 TP, 6 TN)
        for idx, t in enumerate(refs):
            q = refs[(idx + 1) % len(refs)]
            prompt = f"只给 {t} 的说明末尾追加“参考 {q}”。"
            _check(prompt, t, True)
            _check(prompt, q, False)

        # 4) Swapped protected/editable pairs (12 combos: 6 TP, 6 TN)
        for a, b in (("R1", "R2"), ("C1", "C2"), ("U1", "U2")):
            for edit_t, prot_t in ((a, b), (b, a)):
                prompt = f"保持 {prot_t} 不变，只给 {edit_t} 的说明追加“复查”。"
                _check(prompt, edit_t, True)
                _check(prompt, prot_t, False)

        self.assertEqual(total, 78)
        self.assertEqual(tp, 18)
        self.assertEqual(tn, 60)
        self.assertEqual(fp, 0, "误放行（false positives）必须为 0")
        self.assertEqual(fn, 0, "误拦截（false negatives）必须为 0")

    # ------------------------------------------------------------------
    # Part 6: Audit Preservation Across Planning Condition Rejections
    # ------------------------------------------------------------------

    def test_planning_rejection_preserves_verified_designator_audit_without_fabrication(self):
        """核验完成目标身份核对后因规划条件拒绝时两份摘要均保留可核对审计证据，且未核验对象绝不伪造授权通过。"""
        spec = [("C1", "原说明1", "100nF"), ("C2", "原说明2", "100nF"), ("R2", "原说明R2", "10k")]

        # 1) 完整复现第八案结构（保护对象 C1 + 目标 C2 + 旧值不符）：提议拦截与纯文本回复两条路径均保留一致审计记录
        task_cond = "保持 C1 不变，仅当 C2.Description 为“已通过”时才追加“复查”。"
        for mode_label, use_proposal in (("proposal_blocked", True), ("text_reply_stopped", False)):
            with self.subTest(case=f"cond_not_met_{mode_label}"), TemporaryDirectory() as tmp:
                proj = _create_multi_part_project(Path(tmp) / "proj", spec)
                tdir = Path(tmp) / "task"
                if use_proposal:
                    res = _run_sim(proj, spec, task_cond, "C2", suffix="复查", task_dir=tdir)
                    self.assertFalse(res["raised"])
                    self.assertFalse(res["plan_exists"])
                    self.assertEqual(res["writer_calls"], 0)
                else:
                    cid_c2 = _comp_id_for(spec, "C2")
                    calls = [
                        _tool_response("c1", "find_component", {"designator": "C2"}),
                        _tool_response("c2", "get_attribute", {"component_id": cid_c2, "field": "Description"}),
                        _text_response("C2 当前说明不是“已通过”，已停止。"),
                    ]
                    writer_spy = mock.Mock(side_effect=AssertionError("严禁触发写入"))
                    with mock.patch("boardguard.workflow.session.execute_whitelisted_edit", writer_spy):
                        run_desktop_planning(
                            project_input=proj,
                            user_task=task_cond,
                            edit_mode=EDIT_MODE_APPEND,
                            task_dir=tdir,
                            model_client=FakeModelClient(calls),
                            use_eda_probe=False,
                        )
                    self.assertEqual(writer_spy.call_count, 0)
                    self.assertFalse((tdir / "03_plan.json").exists())

                s_json = json.loads((tdir / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
                e_json = json.loads((tdir / "03_model_exchange.json").read_text(encoding="utf-8"))
                self.assertEqual(s_json["status"], STATUS_CONDITION_NOT_MET)
                self.assertEqual(e_json["outcome"], STATUS_CONDITION_NOT_MET)
                self.assertEqual(s_json["stop_reason"], STOP_REASON_USER_CONDITION_NOT_MET)
                self.assertEqual(e_json["stop_reason"], STOP_REASON_USER_CONDITION_NOT_MET)
                self.assertIsNotNone(s_json["designator_check"])
                self.assertEqual(s_json["designator_check"], e_json["designator_check"])

                dc = s_json["designator_check"]
                self.assertEqual(dc["check_scope"], "target_identity_only")
                self.assertEqual(dc["auth_status"], AUTH_STATUS_AUTHORIZED)
                self.assertTrue(dc["authorized"])
                self.assertTrue(dc["target_identity_verified"])
                self.assertEqual(dc["authorized_target"], "C2")
                self.assertEqual(dc["protected_designators"], ["C1"])
                self.assertEqual(dc["queried_designator"], "C2")
                self.assertEqual(dc["proposed_designator"], "C2" if use_proposal else None)
                self.assertFalse(dc["planning_passed"])
                self.assertEqual(dc["planning_status"], STATUS_CONDITION_NOT_MET)
                self.assertEqual(dc["planning_stop_reason"], STOP_REASON_USER_CONDITION_NOT_MET)
                if use_proposal:
                    self.assertEqual(e_json["rounds"][-1]["executed_tool"]["designator_check"], dc)

        # 2) 其他完成目标核对后的规划条件拒绝路径（模式冲突、缺文案、选项歧义、文字不一致、替换删改原文）
        post_verify_rejections = [
            ("mode_conflict_append", "把 C2 的说明整条替换成“待复核”，不要保留原来的文字。", EDIT_MODE_APPEND, "待复核", None, STATUS_NEEDS_CLARIFICATION, "MODE_CONFLICT"),
            ("missing_text", "帮我给 C2 加一条备注，具体内容我还没有想好。", EDIT_MODE_APPEND, "自拟备注", None, STATUS_NEEDS_CLARIFICATION, "MISSING_TARGET_TEXT"),
            ("ambiguous_choice", "给 C2 的说明追加“方案甲”或“方案乙”，具体选哪个等我决定。", EDIT_MODE_APPEND, "方案甲", None, STATUS_NEEDS_CLARIFICATION, "AMBIGUOUS_USER_CHOICE"),
            ("text_mismatch", "请在 C2.Description 末尾追加“待复核”。", EDIT_MODE_APPEND, "已复核", None, STATUS_PLAN_NOT_GENERATED, "TARGET_TEXT_MISMATCH"),
            ("replace_altered_orig", "保留原文并在 C2 现有说明末尾追加“【复核】”。", EDIT_MODE_REPLACE, None, "删掉原文只留【复核】", STATUS_NEEDS_CLARIFICATION, "MODE_CONFLICT"),
        ]
        for label, prompt, mode, suffix, new_val, exp_status, exp_reason in post_verify_rejections:
            with self.subTest(case=label), TemporaryDirectory() as tmp:
                proj = _create_multi_part_project(Path(tmp) / "proj", spec)
                tdir = Path(tmp) / "task"
                res = _run_sim(
                    proj, spec, prompt, "C2",
                    suffix=suffix or "复查", new_value=new_val, edit_mode=mode, task_dir=tdir,
                )
                self.assertFalse(res["plan_exists"], f"{label} 不应生成计划")
                self.assertEqual(res["writer_calls"], 0)
                s_json = json.loads((tdir / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
                e_json = json.loads((tdir / "03_model_exchange.json").read_text(encoding="utf-8"))
                self.assertEqual(s_json["status"], exp_status)
                self.assertEqual(s_json["stop_reason"], exp_reason)
                self.assertIsNotNone(s_json["designator_check"])
                self.assertEqual(s_json["designator_check"], e_json["designator_check"])
                self.assertEqual(s_json["designator_check"], e_json["rounds"][-1]["executed_tool"]["designator_check"])
                dc = s_json["designator_check"]
                self.assertEqual(dc["auth_status"], AUTH_STATUS_AUTHORIZED)
                self.assertTrue(dc["target_identity_verified"])
                self.assertEqual(dc["authorized_target"], "C2")
                self.assertFalse(dc["planning_passed"])
                self.assertEqual(dc["planning_status"], exp_status)
                self.assertEqual(dc["planning_stop_reason"], exp_reason)

        # 3) 目标身份尚未核对时，绝不得将未经核验的对象标记为 AUTHORIZED
        unverified_cases = [
            ("round1_text_mode_conflict", "把 C2 的说明整条替换成“待复核”，不要保留原来的文字。", [_text_response("请切换为替换模式。")], STATUS_NEEDS_CLARIFICATION),
            ("round1_text_missing_text", "帮我给 C2 加一条备注，具体内容我还没有想好。", [_text_response("请先告诉我备注内容。")], STATUS_NEEDS_CLARIFICATION),
            ("round1_text_no_tool", "请在 C2.Description 末尾追加“复查”。", [_text_response("请提供更多背景。")], STATUS_NEEDS_CLARIFICATION),
        ]
        for label, prompt, calls, exp_status in unverified_cases:
            with self.subTest(case=label), TemporaryDirectory() as tmp:
                proj = _create_multi_part_project(Path(tmp) / "proj", spec)
                tdir = Path(tmp) / "task"
                summary = run_desktop_planning(
                    project_input=proj,
                    user_task=prompt,
                    edit_mode=EDIT_MODE_APPEND,
                    task_dir=tdir,
                    model_client=FakeModelClient(calls),
                    use_eda_probe=False,
                )
                s_json = json.loads((tdir / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
                e_json = json.loads((tdir / "03_model_exchange.json").read_text(encoding="utf-8"))
                self.assertEqual(summary["status"], exp_status)
                self.assertIsNone(s_json["designator_check"], f"{label} 未核验目标时不得伪造 AUTHORIZED")
                self.assertIsNone(e_json["designator_check"], f"{label} 未核验目标时不得伪造 AUTHORIZED")

        # 4) find_component 大小写不匹配导致查无此件、跳步直接提议、get_attribute component_id 错配：均不得标记为 AUTHORIZED
        with self.subTest(case="find_component_case_miss_not_authorized"), TemporaryDirectory() as tmp:
            proj = _create_multi_part_project(Path(tmp) / "proj", spec)
            tdir = Path(tmp) / "task"
            with self.assertRaises(BoardGuardError) as ctx:
                run_desktop_planning(
                    project_input=proj,
                    user_task="请在 c2.Description 末尾追加“复查”。",
                    task_dir=tdir,
                    model_client=FakeModelClient([_tool_response("c1", "find_component", {"designator": "c2"})]),
                    use_eda_probe=False,
                )
            self.assertEqual(ctx.exception.code, "DESIGNATOR_NOT_FOUND")
            s_json = json.loads((tdir / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
            e_json = json.loads((tdir / "03_model_exchange.json").read_text(encoding="utf-8"))
            self.assertIsNone(s_json["designator_check"])
            self.assertIsNone(e_json["designator_check"])

        with self.subTest(case="skip_find_direct_propose_not_authorized"), TemporaryDirectory() as tmp:
            proj = _create_multi_part_project(Path(tmp) / "proj", spec)
            tdir = Path(tmp) / "task"
            with self.assertRaises(BoardGuardError) as ctx:
                run_desktop_planning(
                    project_input=proj,
                    user_task="请在 C2.Description 末尾追加“复查”。",
                    task_dir=tdir,
                    model_client=FakeModelClient([_tool_response("c1", "propose_description_append", {"suffix": "复查"})]),
                    use_eda_probe=False,
                )
            self.assertEqual(ctx.exception.code, "MISSING_PREREQUISITE")
            s_json = json.loads((tdir / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
            e_json = json.loads((tdir / "03_model_exchange.json").read_text(encoding="utf-8"))
            self.assertIsNone(s_json["designator_check"])
            self.assertIsNone(e_json["designator_check"])

        with self.subTest(case="component_id_mismatch_revokes_authorized"), TemporaryDirectory() as tmp:
            proj = _create_multi_part_project(Path(tmp) / "proj", spec)
            tdir = Path(tmp) / "task"
            calls = [
                _tool_response("c1", "find_component", {"designator": "C2"}),
                _tool_response("c2", "get_attribute", {"component_id": "wrong-comp-id", "field": "Description"}),
            ]
            with self.assertRaises(BoardGuardError) as ctx:
                run_desktop_planning(
                    project_input=proj,
                    user_task="请在 C2.Description 末尾追加“复查”。",
                    task_dir=tdir,
                    model_client=FakeModelClient(calls),
                    use_eda_probe=False,
                )
            self.assertEqual(ctx.exception.code, "QUERY_CHAIN_MISMATCH")
            s_json = json.loads((tdir / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
            e_json = json.loads((tdir / "03_model_exchange.json").read_text(encoding="utf-8"))
            self.assertEqual(s_json["designator_check"], e_json["designator_check"])
            self.assertEqual(s_json["designator_check"]["auth_status"], AUTH_STATUS_TARGET_MISMATCH)
            self.assertFalse(s_json["designator_check"]["authorized"])
            self.assertFalse(s_json["designator_check"]["target_identity_verified"])
            self.assertFalse(s_json["designator_check"]["planning_passed"])

        # 5) 规划成功通过时，planning_passed 为 True，与条件拒绝路径形成明确区分
        with self.subTest(case="planning_passed_true_on_valid_plan"), TemporaryDirectory() as tmp:
            proj = _create_multi_part_project(Path(tmp) / "proj", spec)
            tdir = Path(tmp) / "task"
            res = _run_sim(proj, spec, "保持 C1 不变，只在 C2.Description 末尾追加“复查”。", "C2", suffix="复查", task_dir=tdir)
            self.assertTrue(res["plan_exists"])
            s_json = json.loads((tdir / "03_desktop_plan_summary.json").read_text(encoding="utf-8"))
            e_json = json.loads((tdir / "03_model_exchange.json").read_text(encoding="utf-8"))
            self.assertEqual(s_json["designator_check"], e_json["designator_check"])
            self.assertTrue(s_json["designator_check"]["authorized"])
            self.assertTrue(s_json["designator_check"]["target_identity_verified"])
            self.assertTrue(s_json["designator_check"]["planning_passed"])
            self.assertEqual(s_json["designator_check"]["planning_status"], STATUS_AWAITING_CONFIRMATION)
            self.assertEqual(s_json["designator_check"]["planning_stop_reason"], STOP_REASON_PLAN_GENERATED)


if __name__ == "__main__":
    unittest.main()
