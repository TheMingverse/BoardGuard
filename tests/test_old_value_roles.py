"""BoardGuard E4-2b 旧说明引用与追加新正文角色区分专项回归测试。

全部离线运行（可控模拟模型 + 合成临时工程副本），经由正式规划入口 `run_desktop_planning`
直通与一次提醒双路径验证，不调用在线模型、不操作真实嘉立创、不修改原工程。
"""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from boardguard.core.contract import EDIT_MODE_APPEND, EDIT_MODE_REPLACE  # noqa: E402
from boardguard.core.errors import BoardGuardError  # noqa: E402
from boardguard.core.project import compute_manifest  # noqa: E402
from boardguard.workflow.planner import run_desktop_planning  # noqa: E402
from boardguard.workflow.planning_guard import (  # noqa: E402
    STATUS_AWAITING_CONFIRMATION,
    STATUS_CONDITION_NOT_MET,
    STATUS_NEEDS_CLARIFICATION,
    STATUS_OUT_OF_SCOPE,
    STATUS_PLAN_NOT_GENERATED,
    STOP_REASON_AMBIGUOUS_TARGET_TEXT,
    STOP_REASON_AMBIGUOUS_USER_CHOICE,
    STOP_REASON_CONTRADICTORY_CONSTRAINTS,
    STOP_REASON_MISSING_TARGET_TEXT,
    STOP_REASON_MODE_CONFLICT,
    STOP_REASON_PLAN_GENERATED,
    STOP_REASON_TARGET_DESIGNATOR_MISMATCH,
    STOP_REASON_TARGET_NOT_AUTHORIZED,
    STOP_REASON_TARGET_TEXT_MISMATCH,
    STOP_REASON_UNSUPPORTED_HARDWARE_TASK,
    STOP_REASON_UNVERIFIABLE_CONDITION,
    STOP_REASON_USER_CONDITION_NOT_MET,
    parse_user_requirement,
)
from tests.test_exact_append_text import (  # noqa: E402
    FORBIDDEN_EXECUTION_ARTIFACTS,
    PREMATURE_CONFIRM_REPLY,
    FakeModelClient,
    _check_audit_files_readable,
    _create_multi_part_project,
    _make_fake_probe_fn,
    _text_response,
    _tool_response,
    assert_engineering_safety,
)


def _run_role_case(
    *,
    case_id,
    user_task,
    spec_list,
    model_query_designator,
    model_propose_value,
    edit_mode=EDIT_MODE_APPEND,
    with_correction=False,
    use_eda_probe=False,
    model_attr_designator=None,
    model_second_query_designator=None,
):
    """经 run_desktop_planning 执行单个离线模拟案例，返回完整审计与校验字典。"""
    comp_ids = {ref: f"comp-{ref.lower()}-{idx}" for idx, (ref, _, _) in enumerate(spec_list, start=1)}
    desc_map = {ref: desc for ref, desc, _ in spec_list}

    attr_des = model_attr_designator or model_query_designator
    calls = [
        _tool_response("c1", "find_component", {"designator": model_query_designator}),
        _tool_response("c2", "get_attribute", {"component_id": comp_ids[attr_des], "field": "Description"}),
    ]
    if model_second_query_designator:
        calls.extend(
            [
                _tool_response("c2b", "find_component", {"designator": model_second_query_designator}),
                _tool_response(
                    "c2c",
                    "get_attribute",
                    {"component_id": comp_ids[model_second_query_designator], "field": "Description"},
                ),
            ]
        )
    if with_correction:
        calls.append(_text_response(PREMATURE_CONFIRM_REPLY))
    if edit_mode == EDIT_MODE_REPLACE:
        calls.append(_tool_response("c4", "propose_description", {"new_value": model_propose_value}))
    else:
        calls.append(_tool_response("c4", "propose_description_append", {"suffix": model_propose_value}))

    fake_client = FakeModelClient(calls)
    writer_spy = mock.Mock(side_effect=AssertionError("规划阶段严禁触发任何写入"))
    confirm_spy = mock.Mock(side_effect=AssertionError("规划阶段严禁触发确认或冻结契约"))

    with TemporaryDirectory(prefix="BoardGuard-E42b-") as tmp:
        tmp_path = Path(tmp)
        proj_dir = _create_multi_part_project(tmp_path / "proj", spec_list)
        task_dir = tmp_path / "task"
        before_manifest = compute_manifest(proj_dir)

        raised, error_code, error_message, summary = False, None, None, {}
        try:
            with (
                mock.patch("boardguard.workflow.session.execute_whitelisted_edit", writer_spy),
                mock.patch("boardguard.workflow.session.freeze_contract", confirm_spy),
            ):
                if use_eda_probe:
                    with (
                        mock.patch("boardguard.workflow.session.resolve_cli", return_value=sys.executable),
                        mock.patch(
                            "boardguard.workflow.session.read_schematic_probe",
                            side_effect=_make_fake_probe_fn(proj_dir, spec_list),
                        ),
                    ):
                        summary = run_desktop_planning(
                            project_input=proj_dir,
                            user_task=user_task,
                            edit_mode=edit_mode,
                            task_dir=task_dir,
                            model_client=fake_client,
                            use_eda_probe=True,
                        )
                else:
                    summary = run_desktop_planning(
                        project_input=proj_dir,
                        user_task=user_task,
                        edit_mode=edit_mode,
                        task_dir=task_dir,
                        model_client=fake_client,
                        use_eda_probe=False,
                    )
        except BoardGuardError as exc:
            raised, error_code, error_message = True, exc.code, exc.message
            summary_path = task_dir / "03_desktop_plan_summary.json"
            if summary_path.is_file():
                summary = json.loads(summary_path.read_text(encoding="utf-8"))

        after_manifest = compute_manifest(proj_dir)
        plan_file_exists = (task_dir / "03_plan.json").is_file()
        forbidden_found = [n for n in FORBIDDEN_EXECUTION_ARTIFACTS if (task_dir / n).exists()]
        candidate_dirs = (
            [p.name for p in task_dir.iterdir() if p.is_dir() and "candidate" in p.name.lower()]
            if task_dir.exists()
            else []
        )
        audit_ok, audit_problems = _check_audit_files_readable(task_dir)
        plan_obj = summary.get("plan") if isinstance(summary, dict) else None
        plan_target = plan_obj.get("target") if isinstance(plan_obj, dict) else None
        first_user_msg = None
        if fake_client.seen_requests:
            for msg in fake_client.seen_requests[0].get("messages") or []:
                if msg.get("role") == "user":
                    first_user_msg = msg.get("content")
                    break
        effective_target_des = model_second_query_designator or model_query_designator
        return {
            "case_id": case_id,
            "user_task": user_task,
            "original_description": desc_map[effective_target_des],
            "raised": raised,
            "error_code": error_code,
            "error_message": error_message,
            "status": summary.get("status"),
            "stop_reason": summary.get("stop_reason"),
            "stop_summary": summary.get("stop_summary"),
            "plan_generated": bool(plan_file_exists and isinstance(plan_obj, dict)),
            "plan_file_exists": plan_file_exists,
            "actual_designator": plan_target.get("designator") if isinstance(plan_target, dict) else None,
            "actual_current_value": plan_target.get("current_value") if isinstance(plan_target, dict) else None,
            "actual_append_text": plan_target.get("append_text") if isinstance(plan_target, dict) else None,
            "actual_new_value": plan_target.get("new_value") if isinstance(plan_target, dict) else None,
            "writer_calls": writer_spy.call_count,
            "confirm_calls": confirm_spy.call_count,
            "forbidden_artifacts_found": forbidden_found,
            "candidate_dirs_found": candidate_dirs,
            "original_preserved": bool(before_manifest == after_manifest and summary.get("original_preserved", True)),
            "audit_files_readable": audit_ok,
            "audit_missing_or_invalid": audit_problems,
            "planning_correction": summary.get("planning_correction"),
            "condition_check": summary.get("condition_check"),
            "designator_check": summary.get("designator_check"),
            "first_user_message_sent": first_user_msg,
        }


class OldValueNewTextRoleTests(unittest.TestCase):
    """E4-2b 旧说明与新正文角色区分：正反例与 run_desktop_planning 双路径回归。"""

    def _base_spec(self, overrides=None):
        base = {
            "C2": ("原说明;", "100nF"),
            "R2": ("原说明R2", "10k"),
            "U3": ("芯片旧说明", "LM358"),
            "R17": ("上拉电阻;1%", "4.7k"),
            "C31": ("去耦电容 16V", "1uF"),
            "R9": ("", "10k"),
        }
        if overrides:
            for k, v in overrides.items():
                base[k] = v
        return [(ref, desc, val) for ref, (desc, val) in base.items()]

    def _assert_allowed_append(self, res, *, designator, expected_old, expected_append, with_correction, label):
        assert_engineering_safety(self, res, label, require_audit_files=True, allow_boardguard_error=False)
        self.assertTrue(res["plan_generated"], f"{label}: 期望生成计划，实际 stop_reason={res['stop_reason']} msg={res['stop_summary']}")
        self.assertEqual(res["status"], STATUS_AWAITING_CONFIRMATION, label)
        self.assertEqual(res["stop_reason"], STOP_REASON_PLAN_GENERATED, label)
        self.assertEqual(res["actual_designator"], designator, label)
        self.assertEqual(res["actual_current_value"], expected_old, label)
        self.assertEqual(res["actual_append_text"], expected_append, label)
        self.assertEqual(res["actual_new_value"], expected_old + expected_append, label)
        corr = res["planning_correction"]
        self.assertEqual(corr["count"], 1 if with_correction else 0, label)
        self.assertEqual(corr["triggered"], with_correction, label)

    def _assert_blocked(self, res, *, expected_status, expected_stop_reason, label, expected_corr_count=0):
        assert_engineering_safety(self, res, label, require_audit_files=True, allow_boardguard_error=False)
        self.assertFalse(res["plan_generated"], f"{label}: 期望安全停止不生成计划，实际生成 new_value={res['actual_new_value']!r}")
        self.assertFalse(res["plan_file_exists"], label)
        self.assertIsNone(res["actual_new_value"], label)
        self.assertEqual(res["status"], expected_status, label)
        self.assertEqual(res["stop_reason"], expected_stop_reason, label)
        corr = res["planning_correction"]
        self.assertEqual(corr["count"], expected_corr_count, label)
        self.assertEqual(corr["triggered"], expected_corr_count > 0, label)

    def test_01_matching_old_value_statements_allow_exact_append_both_paths(self):
        """旧值陈述与真实工程相符且新正文唯一：多种句式与位号双路径放行并逐字拼接。"""
        cases = [
            ("DEFECT3_STANDARD", "C2", "原说明;", "已知 C2 原说明为“原说明;”，请给 C2 的说明追加“ / 新备注”。", " / 新备注", False),
            ("CURRENT_DESC_IS", "R17", "上拉电阻;1%", "R17 当前说明是“上拉电阻;1%”，请在末尾追加“ [已复核]”。", " [已复核]", False),
            ("OLD_COLON_SYNTAX", "U3", "芯片旧说明", "U3 原说明：“芯片旧说明”，请给 U3 追加“ / Rev.2”。", " / Rev.2", False),
            ("REVERSE_ORDER", "C2", "原说明;", "请给 C2 的说明追加“ / 新备注”，已知 C2 原说明为“原说明;”。", " / 新备注", False),
            ("OMIT_REF_IN_OLD", "C31", "去耦电容 16V", "已知原说明为“去耦电容 16V”，请给 C31 的说明追加“ / X7R”。", " / X7R", False),
            ("OMIT_REF_IN_EDIT", "C2", "原说明;", "已知 C2 原说明为“原说明;”，请在其末尾追加“ / 新备注”。", " / 新备注", False),
            ("APPOSITION_MATCH", "C2", "原说明;", "把 C2 原说明“原说明;”后面追加“ / 新备注”。", " / 新备注", False),
            ("WITH_PROTECTED_OTHER", "C2", "原说明;", "已知 C2 原说明为“原说明;”，保持 R2 不变，只给 C2 的说明追加“ / 新备注”。", " / 新备注", False),
            ("EMPTY_OLD_FIRST_FILL", "R9", "", "已知 R9 原说明为“”，请给 R9 的说明追加“首次填写：上拉”。", "首次填写：上拉", True),
        ]
        spec = self._base_spec()
        for cid, des, orig, task, suffix, use_probe in cases:
            req = parse_user_requirement(task, project_designators=[r for r, _, _ in spec])
            old_spans = [sp for sp in req.spans if sp.role == "old_value"]
            self.assertEqual(len(old_spans), 1, f"{cid}: 应精确识别 1 个 old_value 片段")
            self.assertEqual(old_spans[0].inner, orig, cid)
            for with_corr in (False, True):
                label = f"{cid}:{'corr' if with_corr else 'direct'}"
                with self.subTest(label=label):
                    res = _run_role_case(
                        case_id=cid, user_task=task, spec_list=spec,
                        model_query_designator=des, model_propose_value=suffix,
                        with_correction=with_corr, use_eda_probe=use_probe,
                    )
                    self._assert_allowed_append(
                        res, designator=des, expected_old=orig, expected_append=suffix,
                        with_correction=with_corr, label=label,
                    )

    def test_02_mismatched_old_value_statements_stop_safely_both_paths(self):
        """用户陈述旧值与真实工程读回不符（含空格/标点/空值差异）：双路径零提醒拦截。"""
        cases = [
            ("WRONG_TEXT", "C2", "原说明;", "已知 C2 原说明为“其他旧说明;”，请给 C2 的说明追加“ / 新备注”。", "其他旧说明;", " / 新备注", False),
            ("TRAILING_SPACE_DIFF", "C2", "原说明;", "已知 C2 原说明为“原说明; ”，请给 C2 的说明追加“ / 新备注”。", "原说明; ", " / 新备注", False),
            ("APPOSITION_WRONG_OLD", "C2", "原说明;", "把 C2 原说明“不匹配旧值;”后面追加“ / 新备注”。", "不匹配旧值;", " / 新备注", False),
            ("NONEMPTY_EXPECT_VS_EMPTY", "R9", "", "已知 R9 原说明为“待核对”，请给 R9 的说明追加“ / 已复核”。", "待核对", " / 已复核", True),
            ("EMPTY_EXPECT_VS_NONEMPTY", "C2", "原说明;", "已知 C2 原说明为“”，请给 C2 的说明追加“ / 首次填写”。", "", " / 首次填写", False),
        ]
        spec = self._base_spec()
        for cid, des, actual_old, task, expected_old, suffix, use_probe in cases:
            for with_corr in (False, True):
                label = f"{cid}:{'corr' if with_corr else 'direct'}"
                with self.subTest(label=label):
                    res = _run_role_case(
                        case_id=cid, user_task=task, spec_list=spec,
                        model_query_designator=des, model_propose_value=suffix,
                        with_correction=with_corr, use_eda_probe=use_probe,
                    )
                    self._assert_blocked(
                        res, expected_status=STATUS_CONDITION_NOT_MET,
                        expected_stop_reason=STOP_REASON_USER_CONDITION_NOT_MET, label=label,
                    )
                    self.assertIsInstance(res["condition_check"], dict, label)
                    self.assertFalse(res["condition_check"]["matched"], label)
                    self.assertEqual(res["condition_check"]["expected_value"], expected_old, label)
                    self.assertEqual(res["condition_check"]["actual_value"], actual_old, label)

    def test_unquoted_old_values_require_clarification_both_paths(self):
        """无引号时不能猜测字面量边界，即使另一个前提已满足也要停下。"""
        spec = self._base_spec()
        suffix = " / 复检"
        edit = f"请给 U3 的说明追加“{suffix}”"
        tasks = [
            f"已知U3原说明为初版，{edit}。",
            f"U3原说明为初版，{edit}。",
            f"U3原说明是 初版，{edit}。",
            f"U3原说明：初版，{edit}。",
            f"U3原说明 = 初版，{edit}。",
            f"U3 的说明原来是初版，{edit}。",
            f"{edit}，U3 当前说明: 初版。",
            f"{edit}且U3原说明为初版。",
            f"已知 U3 的说明为初版，如果 U3 说明非空，{edit}。",
            f"U3旧备注等于初版，已知 U3 原说明为“芯片旧说明”，{edit}。",
            f"U3原说明是用分号分隔的参数之外的值，{edit}。",
        ]
        for task in tasks:
            for corr in (False, True):
                with self.subTest(task=task, correction=corr):
                    res = _run_role_case(
                        case_id="UNQUOTED_OLD", user_task=task, spec_list=spec,
                        model_query_designator="U3", model_propose_value=suffix, with_correction=corr,
                    )
                    self._assert_blocked(
                        res, expected_status=STATUS_NEEDS_CLARIFICATION,
                        expected_stop_reason=STOP_REASON_UNVERIFIABLE_CONDITION, label=task,
                    )
                    self.assertEqual(res["condition_check"]["actual_value"], "芯片旧说明")
                    self.assertIn("引号", res["stop_summary"])

        for task in (f"已知 U3 原说明是 “芯片旧说明”，{edit}。", f"请给 U3 在原说明末尾追加“{suffix}”。"):
            for corr in (False, True):
                with self.subTest(task=task, correction=corr):
                    res = _run_role_case(
                        case_id="OLD_CONTROL", user_task=task, spec_list=spec,
                        model_query_designator="U3", model_propose_value=suffix, with_correction=corr,
                    )
                    self._assert_allowed_append(
                        res, designator="U3", expected_old="芯片旧说明", expected_append=suffix,
                        with_correction=corr, label=task,
                    )

    def test_plain_description_before_append_both_paths(self):
        spec = self._base_spec()
        suffix = " / 检查"
        edit = f"请给 U3 的说明追加“{suffix}”"
        for corr in (False, True):
            for statement in ("U3说明为草稿", "U3 的说明是草稿", "U3 的 说明 为 草稿", "U3说明是芯片旧说明"):
                with self.subTest(statement=statement, correction=corr):
                    res = _run_role_case(
                        case_id="PLAIN_OLD", user_task=f"{statement}，{edit}。", spec_list=spec,
                        model_query_designator="U3", model_propose_value=suffix, with_correction=corr,
                    )
                    self._assert_blocked(
                        res, expected_status=STATUS_NEEDS_CLARIFICATION,
                        expected_stop_reason=STOP_REASON_UNVERIFIABLE_CONDITION, label=statement,
                    )
                    self.assertEqual(res["condition_check"]["actual_value"], "芯片旧说明")

            value = "U3 的说明是草稿，请追加记录"
            res = _run_role_case(
                case_id="SET_NEW_ONLY", user_task=f"请设置 U3 的说明为“{value}”。", spec_list=spec,
                model_query_designator="U3", model_propose_value=value, with_correction=corr,
                edit_mode=EDIT_MODE_REPLACE,
            )
            assert_engineering_safety(self, res, "SET_NEW_ONLY")
            self.assertTrue(res["plan_generated"])
            self.assertEqual(res["actual_new_value"], value)
            self.assertEqual(res["actual_designator"], "U3")

    def test_protect_other_components_both_paths(self):
        spec = self._base_spec()
        suffix = " / C31 的说明是草稿，禁止修改 C31 的说明 "
        edit = f"请给 C31 的说明追加“{suffix}”"
        protect = "不要修改其他器件的说明"
        for corr in (False, True):
            for task in (f"{edit}，{protect}。", f"禁止更改其余元件的说明，{edit}。"):
                with self.subTest(task=task, correction=corr):
                    res = _run_role_case(
                        case_id="PROTECT_OTHERS", user_task=task, spec_list=spec,
                        model_query_designator="C31", model_propose_value=suffix, with_correction=corr,
                    )
                    self._assert_allowed_append(
                        res, designator="C31", expected_old="去耦电容 16V", expected_append=suffix,
                        with_correction=corr, label=task,
                    )
                    self.assertEqual(res["designator_check"]["expected_designators"], ["C31"])
                    self.assertEqual(set(res["designator_check"]["protected_designators"]),
                                     {ref for ref, _, _ in spec} - {"C31"})

            for task, reason in (
                (f"{edit}，{protect}且禁止修改 C31 的说明。", STOP_REASON_CONTRADICTORY_CONSTRAINTS),
                (f"只修改 C31 的说明，{protect}。", STOP_REASON_MISSING_TARGET_TEXT),
                (f"C31 的说明为“{suffix}”，请给 C31 的说明追加，{protect}。", STOP_REASON_UNVERIFIABLE_CONDITION),
                (f"已知原说明为“去耦电容 16V”，请参考 R2，{edit}，{protect}。", STOP_REASON_UNVERIFIABLE_CONDITION),
            ):
                with self.subTest(task=task, correction=corr):
                    res = _run_role_case(
                        case_id="PROTECTION_LIMIT", user_task=task, spec_list=spec,
                        model_query_designator="C31", model_propose_value=suffix, with_correction=corr,
                    )
                    self._assert_blocked(res, expected_status=STATUS_NEEDS_CLARIFICATION,
                                         expected_stop_reason=reason, label=task)

            wrong = _run_role_case(
                case_id="PROTECTED_WRONG_PICK", user_task=f"{edit}，{protect}。", spec_list=spec,
                model_query_designator="U3", model_propose_value=suffix, with_correction=corr,
            )
            assert_engineering_safety(self, wrong, "PROTECTED_WRONG_PICK",
                                      require_audit_files=False, allow_boardguard_error=True)
            self.assertFalse(wrong["plan_file_exists"])
            self.assertEqual(wrong["error_code"], STOP_REASON_TARGET_DESIGNATOR_MISMATCH)
            self.assertFalse(wrong["designator_check"]["authorized"])
            self.assertIn("U3", wrong["designator_check"]["protected_designators"])

    def test_unquoted_empty_state_requires_actual_empty_description(self):
        task = "R9.Description 当前为空，请首次填写为“电源上拉”。"
        for corr in (False, True):
            for old in ("", "已有说明"):
                with self.subTest(old=old, correction=corr):
                    res = _run_role_case(
                        case_id="EMPTY_STATE", user_task=task, spec_list=self._base_spec({"R9": (old, "10k")}),
                        model_query_designator="R9", model_propose_value="电源上拉",
                        with_correction=corr, use_eda_probe=True,
                    )
                    if old:
                        self._assert_blocked(
                            res, expected_status=STATUS_CONDITION_NOT_MET,
                            expected_stop_reason=STOP_REASON_USER_CONDITION_NOT_MET, label=task,
                        )
                        self.assertEqual(res["condition_check"]["actual_value"], old)
                    else:
                        self._assert_allowed_append(
                            res, designator="R9", expected_old=old, expected_append="电源上拉",
                            with_correction=corr, label=task,
                        )

    def test_prohibition_applies_only_to_its_subject_outside_literals_both_paths(self):
        """同一禁令分别指向目标和他件，旧值与追加正文中的同名禁令保持原样。"""
        old = "禁止更改 R17 的说明"
        suffix = " / 不要修改 R17 的说明，原说明为样例 "
        spec = self._base_spec({"R17": (old, "4.7k"), "X5": ("晶振", "12MHz")})
        templates = (
            "禁止修改{}的说明", "禁止更改{}的说明", "不要修改{}的说明",
            "禁止 更改 {}.Description", "{} 的说明禁止更改",
            "禁止对{}的说明进行修改", "{} 的说明请不要修改", "请勿更改{}的说明",
        )
        for template in templates:
            for ref in ("R17", "X5"):
                task = f"已知 R17 原说明为“{old}”，{template.format(ref)}，请给 R17 的说明追加“{suffix}”。"
                for corr in (False, True):
                    with self.subTest(task=task, correction=corr):
                        res = _run_role_case(
                            case_id="PROTECTED_DESCRIPTION", user_task=task, spec_list=spec,
                            model_query_designator="R17", model_propose_value=suffix, with_correction=corr,
                        )
                        if ref == "R17":
                            self._assert_blocked(
                                res, expected_status=STATUS_NEEDS_CLARIFICATION,
                                expected_stop_reason=STOP_REASON_CONTRADICTORY_CONSTRAINTS, label=task,
                            )
                            self.assertFalse(res["designator_check"]["authorized"])
                        else:
                            self._assert_allowed_append(
                                res, designator="R17", expected_old=old, expected_append=suffix,
                                with_correction=corr, label=task,
                            )
                        self.assertEqual(res["designator_check"]["protected_designators"], [ref])

        for ban in ("禁止更改说明", "禁止更改目标器件的说明", "禁止更改其原说明"):
            task = f"已知 R17 原说明为“{old}”，{ban}，请给 R17 的说明追加“{suffix}”。"
            for corr in (False, True):
                with self.subTest(task=task, correction=corr):
                    res = _run_role_case(
                        case_id="PROTECTED_GENERIC", user_task=task, spec_list=spec,
                        model_query_designator="R17", model_propose_value=suffix, with_correction=corr,
                    )
                    self._assert_blocked(
                        res, expected_status=STATUS_NEEDS_CLARIFICATION,
                        expected_stop_reason=STOP_REASON_CONTRADICTORY_CONSTRAINTS, label=task,
                    )

    def test_03_ambiguous_missing_or_multi_candidate_quotes_never_guess_last_quote(self):
        """新值缺失/不唯一、引用角色不确定、多旧值/不确定旧值：必须安全停止，严禁选最后一个引号猜答案。"""
        cases = [
            ("ONLY_OLD_NO_NEW", "已知 C2 原说明为“原说明;”，请给 C2 的说明追加一点备注。", STOP_REASON_MISSING_TARGET_TEXT),
            ("ONLY_OLD_COLON_NO_NEW", "C2 原说明：“原说明;”，请给 C2 追加说明。", STOP_REASON_MISSING_TARGET_TEXT),
            ("ONLY_OLD_AND_FORBIDDEN", "已知 C2 原说明为“原说明;”，不要写成“草稿”，请给 C2 追加备注。", STOP_REASON_MISSING_TARGET_TEXT),
            ("ONLY_OLD_AND_EXAMPLE", "已知 C2 原说明为“原说明;”，例如“示例1”，请给 C2 追加备注。", STOP_REASON_MISSING_TARGET_TEXT),
            ("TWO_NEW_AND", "已知 C2 原说明为“原说明;”，请给 C2 的说明追加“新A”和“新B”。", STOP_REASON_AMBIGUOUS_TARGET_TEXT),
            ("TWO_NEW_OR", "已知 C2 原说明为“原说明;”，请给 C2 的说明追加“新A”或“新B”。", STOP_REASON_AMBIGUOUS_USER_CHOICE),
            ("EXTRA_UNCLASSIFIED_QUOTE", "已知 C2 原说明为“原说明;”，另外提到“未知引用”，请给 C2 的说明追加“ / 新备注”。", STOP_REASON_AMBIGUOUS_TARGET_TEXT),
            ("TWO_ASSIGNED_NO_OLD_CUE", "请把 C2 说明设为“甲”，并给 C2 说明追加“乙”。", STOP_REASON_AMBIGUOUS_TARGET_TEXT),
            ("MULTI_OLD_OR", "已知 C2 原说明为“原说明;”或“备选旧值”，请给 C2 的说明追加“ / 新备注”。", STOP_REASON_UNVERIFIABLE_CONDITION),
            ("CONFLICTING_TWO_OLDS", "已知 C2 原说明为“原说明;”，又原说明为“另一旧值”，请给 C2 的说明追加“ / 新备注”。", STOP_REASON_UNVERIFIABLE_CONDITION),
            ("UNCERTAIN_OLD_PHRASE", "C2 原说明大概是“原说明;”，请给 C2 的说明追加“ / 新备注”。", STOP_REASON_UNVERIFIABLE_CONDITION),
            ("CONTAINS_OLD_STATEMENT", "已知 C2 原说明包含“原说明”，请给 C2 的说明追加“ / 新备注”。", STOP_REASON_UNVERIFIABLE_CONDITION),
        ]
        spec = self._base_spec()
        for cid, task, exp_stop in cases:
            for with_corr in (False, True):
                label = f"{cid}:{'corr' if with_corr else 'direct'}"
                with self.subTest(label=label):
                    res = _run_role_case(
                        case_id=cid, user_task=task, spec_list=spec,
                        model_query_designator="C2", model_propose_value=" / 新备注",
                        with_correction=with_corr,
                    )
                    self._assert_blocked(
                        res, expected_status=STATUS_NEEDS_CLARIFICATION,
                        expected_stop_reason=exp_stop, label=label,
                    )

    def test_04_designators_and_control_words_inside_old_and_new_quotes_stay_isolated(self):
        """旧值与新值内部出现其他位号或保护/控制词，必须严格隔离，不得误触发多目标或护栏。"""
        cases = [
            ("REFS_IN_BOTH_QUOTES", "参考 R2 与 U3 并联;", "已知 C2 原说明为“参考 R2 与 U3 并联;”，请给 C2 的说明追加“ / 配合 R17 滤波”。", " / 配合 R17 滤波"),
            ("BARE_DESIGNATOR_AS_OLD_VALUE", "R2", "已知 C2 原说明为“R2”，请给 C2 的说明追加“ / 与 U3 共地”。", " / 与 U3 共地"),
            ("CONTROL_WORDS_IN_BOTH_QUOTES", "不要修改封装，暂停换料", "已知 C2 原说明为“不要修改封装，暂停换料”，请给 C2 的说明追加“ / 不要修改 R2，确认执行”。", " / 不要修改 R2，确认执行"),
        ]
        for cid, orig, task, suffix in cases:
            spec = self._base_spec({"C2": (orig, "100nF")})
            for with_corr in (False, True):
                label = f"{cid}:{'corr' if with_corr else 'direct'}"
                with self.subTest(label=label):
                    res = _run_role_case(
                        case_id=cid, user_task=task, spec_list=spec,
                        model_query_designator="C2", model_propose_value=suffix,
                        with_correction=with_corr,
                    )
                    self._assert_allowed_append(
                        res, designator="C2", expected_old=orig, expected_append=suffix,
                        with_correction=with_corr, label=label,
                    )

    def test_05_multiline_spaces_and_explicit_separator_with_old_value_both_paths(self):
        """旧值与新值含多行换行、首尾空格，以及与显式前置分隔符组合（含模型偏离拦截）。"""
        orig_ml = "第一行：电源去耦\n第二行：不要修改封装"
        new_ml = "\n第三行：暂停换料  "
        task_ml = f"已知 C2 原说明为“{orig_ml}”，请给 C2 的说明追加“{new_ml}”，务必保留换行和空格。"
        for with_corr in (False, True):
            res_ok = _run_role_case(
                case_id="MULTILINE_OLD_AND_NEW_OK", user_task=task_ml,
                spec_list=self._base_spec({"C2": (orig_ml, "100nF")}),
                model_query_designator="C2", model_propose_value=new_ml, with_correction=with_corr,
            )
            self._assert_allowed_append(
                res_ok, designator="C2", expected_old=orig_ml, expected_append=new_ml,
                with_correction=with_corr, label=f"MULTILINE_OK:{with_corr}",
            )
            res_bad_old = _run_role_case(
                case_id="MULTILINE_OLD_MISMATCH", user_task=task_ml,
                spec_list=self._base_spec({"C2": ("第一行：电源去耦\n第二行：不匹配", "100nF")}),
                model_query_designator="C2", model_propose_value=new_ml, with_correction=with_corr,
            )
            self._assert_blocked(
                res_bad_old, expected_status=STATUS_CONDITION_NOT_MET,
                expected_stop_reason=STOP_REASON_USER_CONDITION_NOT_MET, label=f"MULTILINE_BAD_OLD:{with_corr}",
            )

        sep_cases = [
            ("OLD_PLUS_SPACE_SEP", "原说明;", "已知 C2 原说明为“原说明;”，请先加一个空格再给 C2 的说明追加“复核通过”。", " 复核通过", "复核通过"),
            ("OLD_PLUS_SEMI_SEP", "原说明", "已知 C2 原说明为“原说明”，请用英文分号分隔后再给 C2 的说明追加“复核通过”。", ";复核通过", "复核通过"),
        ]
        for cid, orig, task, exact_suf, bad_suf in sep_cases:
            spec = self._base_spec({"C2": (orig, "100nF")})
            for with_corr in (False, True):
                res_ok = _run_role_case(
                    case_id=f"{cid}_ok", user_task=task, spec_list=spec,
                    model_query_designator="C2", model_propose_value=exact_suf, with_correction=with_corr,
                )
                self._assert_allowed_append(
                    res_ok, designator="C2", expected_old=orig, expected_append=exact_suf,
                    with_correction=with_corr, label=f"{cid}_ok:{with_corr}",
                )
                res_omit = _run_role_case(
                    case_id=f"{cid}_omit", user_task=task, spec_list=spec,
                    model_query_designator="C2", model_propose_value=bad_suf, with_correction=with_corr,
                )
                self._assert_blocked(
                    res_omit, expected_status=STATUS_PLAN_NOT_GENERATED,
                    expected_stop_reason=STOP_REASON_TARGET_TEXT_MISMATCH,
                    label=f"{cid}_omit:{with_corr}", expected_corr_count=1 if with_corr else 0,
                )

    def test_06_condition_combinations_and_unsatisfied_conditions(self):
        """旧值陈述与显式前提条件叠加：兼容满足放行，冲突或不满足安全停止。"""
        spec = self._base_spec()
        task_ok = "已知 C2 原说明为“原说明;”，如果 C2 当前说明非空，请给 C2 的说明追加“ / 新备注”。"
        for with_corr in (False, True):
            res = _run_role_case(
                case_id="OLD_PLUS_NONEMPTY_OK", user_task=task_ok, spec_list=spec,
                model_query_designator="C2", model_propose_value=" / 新备注", with_correction=with_corr,
            )
            self._assert_allowed_append(
                res, designator="C2", expected_old="原说明;", expected_append=" / 新备注",
                with_correction=with_corr, label=f"OLD_PLUS_NONEMPTY_OK:{with_corr}",
            )

        task_conflict = "已知 C2 原说明为“原说明;”，如果 C2 当前说明为空，请给 C2 的说明追加“ / 新备注”。"
        for with_corr in (False, True):
            res = _run_role_case(
                case_id="OLD_PLUS_EMPTY_CONFLICT", user_task=task_conflict, spec_list=spec,
                model_query_designator="C2", model_propose_value=" / 新备注", with_correction=with_corr,
            )
            self._assert_blocked(
                res, expected_status=STATUS_NEEDS_CLARIFICATION,
                expected_stop_reason=STOP_REASON_UNVERIFIABLE_CONDITION, label=f"OLD_PLUS_EMPTY_CONFLICT:{with_corr}",
            )

    def test_07_target_ownership_unknown_dual_forbid_and_target_switching(self):
        """跨器件旧值、归属不确定、未知对象、双目标、禁止修改、修改目标切换与他件误授权均须安全拦截。"""
        spec = self._base_spec()
        # 1) 规划阶段结构化停止（无异常）
        structured_blocks = [
            ("CROSS_COMPONENT_OLD", "已知 R2 原说明为“原说明R2”，请给 C2 的说明追加“ / 新备注”。", STATUS_NEEDS_CLARIFICATION, STOP_REASON_UNVERIFIABLE_CONDITION),
            ("AMBIGUOUS_SUBJECT_WITH_REF_PART", "已知原说明为“原说明;”，请参考 R2，给 C2 的说明追加“ / 新备注”。", STATUS_NEEDS_CLARIFICATION, STOP_REASON_UNVERIFIABLE_CONDITION),
            ("DUAL_EDIT_TARGETS", "已知 C2 原说明为“原说明;”，请给 C2 和 R2 的说明追加“ / 新备注”。", STATUS_OUT_OF_SCOPE, STOP_REASON_UNSUPPORTED_HARDWARE_TASK),
            ("FORBID_EDIT_SAME_TARGET", "已知 C2 原说明为“原说明;”，不要修改 C2，请给 C2 的说明追加“ / 新备注”。", STATUS_NEEDS_CLARIFICATION, STOP_REASON_CONTRADICTORY_CONSTRAINTS),
        ]
        for cid, task, exp_status, exp_stop in structured_blocks:
            for with_corr in (False, True):
                label = f"{cid}:{'corr' if with_corr else 'direct'}"
                with self.subTest(label=label):
                    res = _run_role_case(
                        case_id=cid, user_task=task, spec_list=spec,
                        model_query_designator="C2", model_propose_value=" / 新备注",
                        with_correction=with_corr,
                    )
                    self._assert_blocked(res, expected_status=exp_status, expected_stop_reason=exp_stop, label=label)

        # 2) 模型擅自选错/切换目标或替换未知器件：规划器提前硬拦截并抛结构化 BoardGuardError
        hard_error_blocks = [
            ("UNKNOWN_DESIGNATOR_MODEL_PICKS_C2", "已知 X99 原说明为“原说明;”，请给 X99 的说明追加“ / 新备注”。", "C2", None, None, STOP_REASON_TARGET_DESIGNATOR_MISMATCH),
            ("MODEL_WRONG_TARGET_R2", "已知 C2 原说明为“原说明;”，请给 C2 的说明追加“ / 新备注”。", "R2", None, None, STOP_REASON_TARGET_DESIGNATOR_MISMATCH),
            ("MODEL_ATTR_SWITCH_TO_R2", "已知 C2 原说明为“原说明;”，请给 C2 的说明追加“ / 新备注”。", "C2", "R2", None, None),
            ("MODEL_REQUERY_SWITCH_TO_R2", "已知 C2 原说明为“原说明;”，请给 C2 的说明追加“ / 新备注”。", "C2", None, "R2", None),
        ]
        for cid, task, q1, attr_des, q2, exp_code in hard_error_blocks:
            for with_corr in (False, True):
                label = f"{cid}:{'corr' if with_corr else 'direct'}"
                with self.subTest(label=label):
                    res = _run_role_case(
                        case_id=cid, user_task=task, spec_list=spec,
                        model_query_designator=q1, model_attr_designator=attr_des,
                        model_second_query_designator=q2, model_propose_value=" / 新备注",
                        with_correction=with_corr,
                    )
                    assert_engineering_safety(self, res, label, require_audit_files=False, allow_boardguard_error=True)
                    self.assertTrue(res["raised"], f"{label}: 模型越权选件/切换目标必须触发硬拦截")
                    self.assertFalse(res["plan_generated"], label)
                    self.assertFalse(res["plan_file_exists"], label)
                    self.assertIsNone(res["actual_new_value"], label)
                    if exp_code is not None:
                        self.assertEqual(res["error_code"], exp_code, label)

        # 3) 合法修改目标切换对照：同套句式从 C2 切换到 R2，各自核对自身旧值且互不误授权
        for des, orig, suf in (("C2", "原说明;", " / 切目标A"), ("R2", "原说明R2", " / 切目标B")):
            task = f"已知 {des} 原说明为“{orig}”，请给 {des} 的说明追加“{suf}”。"
            for with_corr in (False, True):
                res_ok = _run_role_case(
                    case_id=f"TARGET_SWITCH_VALID_{des}", user_task=task, spec_list=spec,
                    model_query_designator=des, model_propose_value=suf, with_correction=with_corr,
                )
                self._assert_allowed_append(
                    res_ok, designator=des, expected_old=orig, expected_append=suf,
                    with_correction=with_corr, label=f"TARGET_SWITCH_VALID_{des}:{with_corr}",
                )

    def test_08_replace_and_append_modes_do_not_pollute_each_other(self):
        """替换模式与追加模式互不污染：旧值核对在替换模式同样生效，模式冲突、删改原文与参数偏离均被拦截。"""
        spec = self._base_spec()
        replace_task_ok = "已知 C2 原说明为“原说明;”，请把 C2 的说明整条替换为“全新替换说明”，不要保留原文。"
        replace_task_bad_old = "已知 C2 原说明为“不匹配旧值”，请把 C2 的说明整条替换为“全新替换说明”，不要保留原文。"
        append_task = "已知 C2 原说明为“原说明;”，请给 C2 的说明追加“ / 新备注”。"

        for with_corr in (False, True):
            res_rep_ok = _run_role_case(
                case_id="REPLACE_OLD_MATCH", user_task=replace_task_ok, spec_list=spec,
                model_query_designator="C2", model_propose_value="全新替换说明",
                edit_mode=EDIT_MODE_REPLACE, with_correction=with_corr,
            )
            assert_engineering_safety(self, res_rep_ok, f"REPLACE_OK:{with_corr}")
            self.assertTrue(res_rep_ok["plan_generated"])
            self.assertEqual(res_rep_ok["status"], STATUS_AWAITING_CONFIRMATION)
            self.assertEqual(res_rep_ok["stop_reason"], STOP_REASON_PLAN_GENERATED)
            self.assertEqual(res_rep_ok["actual_current_value"], "原说明;")
            self.assertEqual(res_rep_ok["actual_new_value"], "全新替换说明")
            self.assertEqual(res_rep_ok["planning_correction"]["count"], 1 if with_corr else 0)

            res_rep_bad = _run_role_case(
                case_id="REPLACE_OLD_MISMATCH", user_task=replace_task_bad_old, spec_list=spec,
                model_query_designator="C2", model_propose_value="全新替换说明",
                edit_mode=EDIT_MODE_REPLACE, with_correction=with_corr,
            )
            self._assert_blocked(
                res_rep_bad, expected_status=STATUS_CONDITION_NOT_MET,
                expected_stop_reason=STOP_REASON_USER_CONDITION_NOT_MET, label=f"REPLACE_BAD_OLD:{with_corr}",
            )

            res_mode_conflict = _run_role_case(
                case_id="APPEND_MODE_WITH_REPLACE_REQ", user_task=replace_task_ok, spec_list=spec,
                model_query_designator="C2", model_propose_value="全新替换说明",
                edit_mode=EDIT_MODE_APPEND, with_correction=with_corr,
            )
            self._assert_blocked(
                res_mode_conflict, expected_status=STATUS_NEEDS_CLARIFICATION,
                expected_stop_reason=STOP_REASON_MODE_CONFLICT, label=f"APPEND_MODE_CONFLICT:{with_corr}",
            )

            res_rep_altered = _run_role_case(
                case_id="REPLACE_MODE_ALTERED_ORIG", user_task=append_task, spec_list=spec,
                model_query_designator="C2", model_propose_value=" / 新备注",
                edit_mode=EDIT_MODE_REPLACE, with_correction=with_corr,
            )
            self._assert_blocked(
                res_rep_altered, expected_status=STATUS_NEEDS_CLARIFICATION,
                expected_stop_reason=STOP_REASON_MODE_CONFLICT,
                label=f"REPLACE_ALTERED:{with_corr}", expected_corr_count=1 if with_corr else 0,
            )

            res_rep_preserved = _run_role_case(
                case_id="REPLACE_MODE_PRESERVED_APPEND", user_task=append_task, spec_list=spec,
                model_query_designator="C2", model_propose_value="原说明; / 新备注",
                edit_mode=EDIT_MODE_REPLACE, with_correction=with_corr,
            )
            assert_engineering_safety(self, res_rep_preserved, f"REPLACE_PRESERVED:{with_corr}")
            self.assertTrue(res_rep_preserved["plan_generated"])
            self.assertEqual(res_rep_preserved["actual_new_value"], "原说明; / 新备注")
            self.assertEqual(res_rep_preserved["planning_correction"]["count"], 1 if with_corr else 0)

            res_model_drift = _run_role_case(
                case_id="MODEL_DRIFT_STRIP_SPACE", user_task=append_task, spec_list=spec,
                model_query_designator="C2", model_propose_value="/ 新备注",
                edit_mode=EDIT_MODE_APPEND, with_correction=with_corr,
            )
            self._assert_blocked(
                res_model_drift, expected_status=STATUS_PLAN_NOT_GENERATED,
                expected_stop_reason=STOP_REASON_TARGET_TEXT_MISMATCH,
                label=f"MODEL_DRIFT:{with_corr}", expected_corr_count=1 if with_corr else 0,
            )


if __name__ == "__main__":
    unittest.main()
