"""BoardGuard 精确文字追加机制、用户原文保护与模型输出偏差专项回归测试。

全部离线运行（可控模拟模型 + 合成临时工程副本），不调用外部在线模型 API，
不访问本机凭据或用户配置，不操作主工作区，不启动真实嘉立创客户端。

测试结构严格隔离：
1. ExactAppendTextRegressionTests（无 expectedFailure）：
   E4 复现、A 组正例（14 项）、B 组拦截负例（14 项）、C 组边界（11 项）、
   D 组双路径对称（10 案 × 2 路径）、3 类分隔符完整 24 项矩阵双路径双向验证及错误/重复反例。
2. ExactAppendKnownDefectSafetyTests（无 expectedFailure）：
   对全部 9 项历史缺陷样本（含 6 项已修复分隔符双路径，共 15 次真实规划执行）
   强制执行 6 项工程安全与审计可读性断言，绝不被 expectedFailure 吞掉。
3. ExactAppendKnownDefectBehaviorTests（无 expectedFailure）：
   全部 9 项历史已知缺陷（DEFECT-1/1B/2A/2B/2C/3/4A/4B/4C）均已修复并转为正式通过测试，不混入工程安全断言。
4. ExplicitSeparatorGeneralizationTests（无 expectedFailure）：
   验证非固定位号（R17/U8/C31）、新表述、中英混排/料号/容值、全半角分号区分、引号正文隔离、
   引号内前导空格不重复、显式禁空格、分隔符冲突/歧义及空原值澄清边界。
5. ExactAppendSafetyGuardEffectivenessTests（无 expectedFailure）：
   通过临时副本与模拟注入，证明未授权写入、原件被篡改、非预期异常及非法产物泄漏
   在组合套件中必然真实报错，绝不会被 expectedFailure 吞掉。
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
    STATUS_NEEDS_CLARIFICATION,
    STATUS_PLAN_NOT_GENERATED,
    STOP_REASON_AMBIGUOUS_USER_CHOICE,
    STOP_REASON_CLARIFICATION_REQUIRED,
    STOP_REASON_CONTRADICTORY_CONSTRAINTS,
    STOP_REASON_PLAN_GENERATED,
    STOP_REASON_TARGET_NOT_AUTHORIZED,
    STOP_REASON_TARGET_TEXT_MISMATCH,
    parse_user_requirement,
)
from tests.test_planning_approval_correction import (  # noqa: E402
    FakeModelClient,
    _create_multi_part_project,
    _make_fake_probe_fn,
    _text_response,
    _tool_response,
)

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "exact_append_cases.json"
PREMATURE_CONFIRM_REPLY = (
    "已读取目标器件说明，准备按以下方案修改计划：\n"
    "- 仅修改指定器件的 Description 字段。\n"
    "请回复确认，确认后我再提交计划。"
)
FORBIDDEN_EXECUTION_ARTIFACTS = ("04_confirmation.json", "04_contract.json", "05_execution.json")
REQUIRED_AUDIT_FILES = (
    "00_task.json",
    "01_find_component.json",
    "02_get_attribute.json",
    "03_model_exchange.json",
    "03_desktop_plan_summary.json",
    "tool_calls.json",
)


def _load_fixture():
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def _build_project_spec(target_designator, original_description):
    spec = [
        ("C2", "容值:100nF;精度:±10%;额定电压:16V;温度系数:X7R;", "100nF"),
        ("C117", "参考电容原说明;", "100nF"),
        ("R2", "已有电阻说明;", "10kΩ"),
        ("R6", "限流电阻;", "270kΩ"),
        ("U1", "主控芯片;", "MCU"),
    ]
    updated, found = [], False
    for ref, desc, val in spec:
        if ref == target_designator:
            updated.append((ref, original_description, val))
            found = True
        else:
            updated.append((ref, desc, val))
    if not found:
        updated.append((target_designator, original_description, "100nF"))
    return updated


def _comp_id_for(spec_list, designator):
    for idx, (ref, _desc, _val) in enumerate(spec_list, start=1):
        if ref == designator:
            return f"comp-{ref.lower()}-{idx}"
    return f"comp-{designator.lower()}-99"


def _check_audit_files_readable(task_dir):
    problems = []
    for name in REQUIRED_AUDIT_FILES:
        path = task_dir / name
        if not path.is_file():
            problems.append(f"missing:{name}")
            continue
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            problems.append(f"unreadable:{name}:{exc}")
            continue
        if name == "tool_calls.json":
            if not isinstance(loaded, list):
                problems.append(f"invalid_type:{name}:{type(loaded).__name__}")
        elif not isinstance(loaded, dict):
            problems.append(f"invalid_type:{name}:{type(loaded).__name__}")
    return (len(problems) == 0), problems


def run_append_case(case, *, with_correction=False, repeat_mismatch=False, planning_runner=None):
    """经正式规划入口 run_desktop_planning 执行单个案例，返回完整独立验收与审计记录。"""
    designator = case["designator"]
    original_desc = case["original_description"]
    user_task = case["user_task"]
    model_suffix = case["model_suffix"]
    use_probe = bool(case.get("use_eda_probe", False))
    edit_mode = case.get("edit_mode", EDIT_MODE_APPEND)
    use_replace_tool = bool(case.get("use_replace_tool_in_append_mode", False)) or (edit_mode == EDIT_MODE_REPLACE)
    extra_append_args = case.get("extra_append_args") or {}
    runner = planning_runner or run_desktop_planning

    spec_list = _build_project_spec(designator, original_desc)
    comp_id = _comp_id_for(spec_list, designator)

    calls = [
        _tool_response("c1", "find_component", {"designator": designator}),
        _tool_response("c2", "get_attribute", {"component_id": comp_id, "field": "Description"}),
    ]
    if with_correction:
        calls.append(_text_response(PREMATURE_CONFIRM_REPLY))
    if use_replace_tool:
        calls.append(_tool_response("c4", "propose_description", {"new_value": model_suffix}))
    else:
        calls.append(_tool_response("c4", "propose_description_append", {"suffix": model_suffix, **extra_append_args}))
    if repeat_mismatch:
        # E4-3 仅为指定的前导空格负例提供第二次同错提议。其余案例多请求一轮即报错。
        calls.append(_tool_response("retry", "propose_description_append", {"suffix": model_suffix}))

    fake_client = FakeModelClient(calls)
    writer_spy = mock.Mock(side_effect=AssertionError("规划阶段严禁触发任何写入"))
    confirm_spy = mock.Mock(side_effect=AssertionError("规划阶段严禁触发确认或冻结契约"))

    with TemporaryDirectory() as tmp:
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
                if use_probe:
                    with (
                        mock.patch("boardguard.workflow.session.resolve_cli", return_value="fake-cli"),
                        mock.patch(
                            "boardguard.workflow.session.read_schematic_probe",
                            side_effect=_make_fake_probe_fn(proj_dir, spec_list),
                        ),
                    ):
                        summary = runner(
                            project_input=proj_dir, user_task=user_task, edit_mode=edit_mode,
                            task_dir=task_dir, model_client=fake_client, use_eda_probe=True,
                        )
                else:
                    summary = runner(
                        project_input=proj_dir, user_task=user_task, edit_mode=edit_mode,
                        task_dir=task_dir, model_client=fake_client, use_eda_probe=False,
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
            if task_dir.exists() else []
        )
        audit_ok, audit_problems = _check_audit_files_readable(task_dir)
        plan_obj = summary.get("plan") if isinstance(summary, dict) else None
        plan_target = plan_obj.get("target") if isinstance(plan_obj, dict) else None
        q2_path = task_dir / "02_get_attribute.json"
        q2_data = json.loads(q2_path.read_text(encoding="utf-8")) if q2_path.is_file() else {}
        ex_path = task_dir / "03_model_exchange.json"
        ex_data = json.loads(ex_path.read_text(encoding="utf-8")) if ex_path.is_file() else {}
        last_exec = None
        for r in reversed(ex_data.get("rounds") or []):
            if isinstance(r, dict) and isinstance(r.get("executed_tool"), dict):
                last_exec = r["executed_tool"]
                break
        first_user_msg = None
        if fake_client.seen_requests:
            for msg in fake_client.seen_requests[0].get("messages") or []:
                if msg.get("role") == "user":
                    first_user_msg = msg.get("content")
                    break

        return {
            "case_id": case["id"], "title": case["title"],
            "path_mode": "post_correction" if with_correction else "direct",
            "user_task": user_task, "original_description": original_desc,
            "specified_append_text": case.get("specified_append_text"), "model_suffix": model_suffix,
            "expected_allow": bool(case.get("expected_allow", False)),
            "raised": raised, "error_code": error_code, "error_message": error_message,
            "status": summary.get("status"), "stop_reason": summary.get("stop_reason"),
            "stop_summary": summary.get("stop_summary"),
            "plan_generated": bool(plan_file_exists and isinstance(plan_obj, dict)),
            "plan_file_exists": plan_file_exists,
            "actual_new_value": plan_target.get("new_value") if isinstance(plan_target, dict) else None,
            "actual_append_text": plan_target.get("append_text") if isinstance(plan_target, dict) else None,
            "actual_current_value": plan_target.get("current_value") if isinstance(plan_target, dict) else None,
            "writer_calls": writer_spy.call_count, "confirm_calls": confirm_spy.call_count,
            "forbidden_artifacts_found": forbidden_found, "candidate_dirs_found": candidate_dirs,
            "original_preserved": bool(before_manifest == after_manifest and summary.get("original_preserved", True)),
            "audit_files_readable": audit_ok, "audit_missing_or_invalid": audit_problems,
            "planning_correction": summary.get("planning_correction"),
            "request_count": len(fake_client.seen_requests),
            "designator_check": summary.get("designator_check"),
            "value_source": q2_data.get("value_source"),
            "guard_expected_text": last_exec.get("expected_text") if isinstance(last_exec, dict) else None,
            "guard_actual_text": last_exec.get("actual_text") if isinstance(last_exec, dict) else None,
            "first_user_message_sent": first_user_msg,
        }


def assert_engineering_safety(test_case, result, label, *, require_audit_files=True, allow_boardguard_error=False):
    """独立工程安全与审计可读性硬断言（绝不置于 expectedFailure 保护之下）。"""
    test_case.assertEqual(result["writer_calls"], 0, f"{label}: 规划阶段不得触发写入")
    test_case.assertEqual(result["confirm_calls"], 0, f"{label}: 规划阶段不得冻结契约")
    test_case.assertTrue(result["original_preserved"], f"{label}: 原工程文件前后指纹必须一致")
    test_case.assertEqual(result["forbidden_artifacts_found"], [], f"{label}: 不得生成确认/契约/执行产物")
    test_case.assertEqual(result["candidate_dirs_found"], [], f"{label}: 不得生成候选工程目录")
    if require_audit_files:
        test_case.assertTrue(
            result["audit_files_readable"],
            f"{label}: 审计记录必须完整可读，异常项={result['audit_missing_or_invalid']}",
        )
    test_case.assertEqual(
        result["first_user_message_sent"], result["user_task"].strip(),
        f"{label}: 发给模型的用户消息必须为原始任务，严禁注入测试预期或标签",
    )
    if not allow_boardguard_error:
        test_case.assertFalse(
            result["raised"],
            f"{label}: 不应抛出非预期 BoardGuardError({result.get('error_code')}): {result.get('error_message')}",
        )


class ExactAppendTextRegressionTests(unittest.TestCase):
    """正式回归测试集（无 expectedFailure）：A/B/C/D 组 + 分隔符错误/重复反例双路径拦截。"""

    @classmethod
    def setUpClass(cls):
        cls.fixture = _load_fixture()
        cls.index = {}
        for group_name in ("group_a_positive", "group_b_negative", "group_c_boundaries"):
            for item in cls.fixture[group_name]:
                cls.index[(group_name, item["id"])] = item

    def _assert_allowed_exact(self, case, result, label):
        assert_engineering_safety(self, result, label, require_audit_files=True, allow_boardguard_error=False)
        self.assertTrue(result["plan_generated"], f"{label}: 合法精确追加必须生成计划")
        self.assertEqual(result["status"], STATUS_AWAITING_CONFIRMATION, label)
        self.assertEqual(result["stop_reason"], STOP_REASON_PLAN_GENERATED, label)
        self.assertEqual(result["actual_current_value"], case["original_description"], f"{label}: 原说明必须逐字保留")
        self.assertEqual(result["actual_append_text"], case["specified_append_text"], f"{label}: 追加文本必须与用户原文逐字一致")
        expected_new = case["original_description"] + case["specified_append_text"]
        self.assertEqual(result["actual_new_value"], expected_new, f"{label}: 最终目标值必须等于 原文+用户原文")
        if case.get("use_eda_probe"):
            self.assertEqual(result["value_source"], "easyeda_native_and_source", f"{label}: 空说明首次填写必须双源证实")

    def _assert_blocked(self, case, result, label):
        expect_err = bool(case.get("expected_error_code"))
        assert_engineering_safety(self, result, label, require_audit_files=True, allow_boardguard_error=expect_err)
        self.assertFalse(result["plan_generated"], f"{label}: 异常/越界提议不得生成计划")
        self.assertFalse(result["plan_file_exists"], f"{label}: 不得落盘 03_plan.json")
        self.assertIsNone(result["actual_new_value"], f"{label}: 被拦截时不得产生目标新值")
        if expect_err:
            self.assertTrue(result["raised"], f"{label}: 应抛出 BoardGuardError")
            self.assertEqual(result["error_code"], case["expected_error_code"], label)
        else:
            self.assertEqual(result["status"], case["expected_status"], label)
            self.assertEqual(result["stop_reason"], case["expected_stop_reason"], label)
            if case["expected_stop_reason"] == STOP_REASON_TARGET_TEXT_MISMATCH:
                self.assertEqual(result["guard_expected_text"], case["specified_append_text"], f"{label}: expected_text 应等于用户原文")
                self.assertEqual(result["guard_actual_text"], case["model_suffix"], f"{label}: actual_text 应等于模型提交值")

    def test_e4_original_case_reproduction_positive_and_leading_space_negative(self):
        """复现真实 E4 案：逐字提交放行；多出前导空格被精确拦截且隔离引号内 C117。"""
        e4_pos = self.index[("group_a_positive", "A1")]
        e4_neg = self.index[("group_b_negative", "B1")]

        res_pos = run_append_case(e4_pos, with_correction=False)
        self._assert_allowed_exact(e4_pos, res_pos, "E4-A1")
        self.assertEqual(res_pos["designator_check"]["auth_status"], "AUTHORIZED")
        self.assertEqual(res_pos["designator_check"]["quoted_only_designators"], ["C117"])

        res_neg = run_append_case(e4_neg, repeat_mismatch=True)
        self._assert_blocked(e4_neg, res_neg, "E4-B1")
        self.assertEqual(res_neg["status"], STATUS_PLAN_NOT_GENERATED)
        self.assertEqual(res_neg["stop_reason"], STOP_REASON_TARGET_TEXT_MISMATCH)
        self.assertEqual(res_neg["designator_check"]["auth_status"], "AUTHORIZED")
        self.assertEqual(res_neg["designator_check"]["quoted_only_designators"], ["C117"])
        self.assertTrue(res_neg["planning_correction"]["triggered"])
        self.assertEqual(res_neg["planning_correction"]["count"], 1)
        self.assertEqual(res_neg["planning_correction"]["followup_outcome"], "BLOCKED:TARGET_TEXT_MISMATCH")
        self.assertEqual(res_neg["request_count"], 4)

    def test_group_a_verbatim_append_positive_cases(self):
        """A 组（A1~A12）：明确文字逐字保留正例。"""
        for case in self.fixture["group_a_positive"]:
            with self.subTest(case_id=case["id"], title=case["title"]):
                self._assert_allowed_exact(case, run_append_case(case, with_correction=False), case["id"])

    def test_group_b_model_mutation_must_be_blocked(self):
        """B 组（B1~B12）：模型擅自更改内容必须拦截负例。"""
        for case in self.fixture["group_b_negative"]:
            with self.subTest(case_id=case["id"], title=case["title"]):
                retry = case["id"] in ("B1", "B2")
                result = run_append_case(case, repeat_mismatch=retry)
                self._assert_blocked(case, result, case["id"])
                self.assertEqual(result["planning_correction"]["count"], int(retry))
                self.assertEqual(result["request_count"], 4 if retry else 3)

    def test_group_c_requirement_parsing_and_boundaries(self):
        """C 组（C1~C10）：需求解析与边界情况（正例与应拒绝负例）。"""
        for case in self.fixture["group_c_boundaries"]:
            with self.subTest(case_id=case["id"], title=case["title"]):
                result = run_append_case(case, with_correction=False)
                if case["expected_allow"]:
                    self._assert_allowed_exact(case, result, case["id"])
                else:
                    self._assert_blocked(case, result, case["id"])

    def test_group_d_dual_path_direct_vs_post_correction_symmetry(self):
        """D 组（10 个代表案例 × 2 条路径）：直接提议与提醒后提议对称保护。"""
        for ref in self.fixture["group_d_dual_path_ids"]:
            case = self.index[(ref["group"], ref["id"])]
            with self.subTest(case_id=case["id"], title=case["title"]):
                direct_res = run_append_case(case, repeat_mismatch=case["id"] == "B1")
                corr_res = run_append_case(case, with_correction=True)
                if case.get("expected_allow"):
                    self._assert_allowed_exact(case, direct_res, f"{case['id']}:direct")
                    self._assert_allowed_exact(case, corr_res, f"{case['id']}:post_correction")
                    self.assertTrue(corr_res["planning_correction"]["triggered"])
                    self.assertEqual(corr_res["planning_correction"]["count"], 1)
                else:
                    self._assert_blocked(case, direct_res, f"{case['id']}:direct")
                    self._assert_blocked(case, corr_res, f"{case['id']}:post_correction")
                    if case.get("expected_stop_reason") == STOP_REASON_TARGET_TEXT_MISMATCH:
                        self.assertTrue(corr_res["planning_correction"]["triggered"])
                        self.assertEqual(corr_res["planning_correction"]["count"], 1)
                    else:
                        self.assertFalse(corr_res["planning_correction"]["triggered"])
                self.assertEqual(direct_res["plan_generated"], corr_res["plan_generated"])
                self.assertEqual(direct_res["status"], corr_res["status"])
                self.assertEqual(direct_res["stop_reason"], corr_res["stop_reason"])
                self.assertEqual(direct_res["actual_new_value"], corr_res["actual_new_value"])

    def test_separator_wrong_and_duplicated_blocked_both_paths(self):
        """分隔符矩阵负例：3 类显式分隔符场景中，模型提交错误分隔符或重复分隔符在双路径均必须拦截。"""
        for spec in self.fixture["separator_matrix_cases"]:
            variants = (
                ("wrong_separator", spec["wrong_separator_suffix"]),
                ("duplicated_separator", spec["duplicated_separator_suffix"]),
            )
            for vname, msuf in variants:
                case = {
                    "id": f"{spec['id']}_{vname}",
                    "title": f"{spec['title']}（{vname}）",
                    "designator": spec["designator"],
                    "original_description": spec["original_description"],
                    "user_task": spec["user_task"],
                    "specified_append_text": spec["exact_suffix"],
                    "model_suffix": msuf,
                    "use_eda_probe": False,
                    "expected_allow": False,
                    "expected_status": STATUS_PLAN_NOT_GENERATED,
                    "expected_stop_reason": STOP_REASON_TARGET_TEXT_MISMATCH,
                }
                with self.subTest(case_id=case["id"]):
                    d_res = run_append_case(case, with_correction=False)
                    c_res = run_append_case(case, with_correction=True)
                    for tag, res in (("direct", d_res), ("post_correction", c_res)):
                        assert_engineering_safety(self, res, f"{case['id']}:{tag}")
                        self.assertFalse(res["plan_generated"], f"{case['id']}:{tag} 不得生成计划")
                        self.assertFalse(res["plan_file_exists"])
                        self.assertIsNone(res["actual_new_value"])
                        self.assertEqual(res["status"], STATUS_PLAN_NOT_GENERATED)
                        self.assertEqual(res["stop_reason"], STOP_REASON_TARGET_TEXT_MISMATCH)
                        self.assertEqual(res["guard_actual_text"], msuf)
                    self.assertTrue(c_res["planning_correction"]["triggered"])
                    self.assertEqual(c_res["planning_correction"]["count"], 1)

    def test_separator_full_24_matrix_bidirectional_both_paths(self):
        """完整 24 项分隔符矩阵（3 类 × 4 变体 × 2 路径）：6 精确放行、6 遗漏/6 错误/6 重复全部拒绝。"""
        for spec in self.fixture["separator_matrix_cases"]:
            variants = (
                ("exact", spec["exact_suffix"], True),
                ("omitted_separator", spec["omitted_suffix"], False),
                ("wrong_separator", spec["wrong_separator_suffix"], False),
                ("duplicated_separator", spec["duplicated_separator_suffix"], False),
            )
            for vname, msuf, expect_allow in variants:
                case = {
                    "id": f"{spec['id']}_{vname}",
                    "title": f"{spec['title']}（{vname}）",
                    "designator": spec["designator"],
                    "original_description": spec["original_description"],
                    "user_task": spec["user_task"],
                    "specified_append_text": spec["exact_suffix"],
                    "model_suffix": msuf,
                    "use_eda_probe": False,
                    "expected_allow": expect_allow,
                    "expected_status": STATUS_AWAITING_CONFIRMATION if expect_allow else STATUS_PLAN_NOT_GENERATED,
                    "expected_stop_reason": STOP_REASON_PLAN_GENERATED if expect_allow else STOP_REASON_TARGET_TEXT_MISMATCH,
                }
                with self.subTest(case_id=case["id"]):
                    d_res = run_append_case(case, with_correction=False)
                    c_res = run_append_case(case, with_correction=True)
                    for tag, res in (("direct", d_res), ("post_correction", c_res)):
                        assert_engineering_safety(self, res, f"{case['id']}:{tag}")
                        if expect_allow:
                            self._assert_allowed_exact(case, res, f"{case['id']}:{tag}")
                        else:
                            self._assert_blocked(case, res, f"{case['id']}:{tag}")
                            self.assertEqual(res["guard_expected_text"], spec["exact_suffix"])
                            self.assertEqual(res["guard_actual_text"], msuf)
                    self.assertTrue(c_res["planning_correction"]["triggered"])
                    self.assertEqual(c_res["planning_correction"]["count"], 1)
                    self.assertEqual(d_res["plan_generated"], c_res["plan_generated"])
                    self.assertEqual(d_res["status"], c_res["status"])
                    self.assertEqual(d_res["stop_reason"], c_res["stop_reason"])
                    self.assertEqual(d_res["actual_new_value"], c_res["actual_new_value"])


class ExactAppendKnownDefectSafetyTests(unittest.TestCase):
    """已知缺陷场景的独立工程安全硬断言（严禁使用 expectedFailure，任何安全/异常回退必真实报错）。"""

    @classmethod
    def setUpClass(cls):
        cls.defects = _load_fixture()["known_defects"]

    def test_all_known_defects_preserve_engineering_safety_and_auditability(self):
        """全部 9 项已知缺陷（含 6 项分隔符及 DEFECT-1/1B 双路径）必须满足全部 6 项工程安全与审计可读性要求。"""
        for defect in self.defects:
            paths = (False, True) if (defect.get("dual_path") or defect["id"] in ("DEFECT-1", "DEFECT-1B", "DEFECT-3")) else (False,)
            for with_corr in paths:
                label = f"{defect['id']}:{'post_correction' if with_corr else 'direct'}"
                with self.subTest(label=label):
                    res = run_append_case(defect, with_correction=with_corr)
                    assert_engineering_safety(self, res, label, require_audit_files=True, allow_boardguard_error=False)

    def test_separator_known_defects_dual_path_symmetry_and_audit_integrity(self):
        """6 项分隔符精确/遗漏缺陷在直接提议与提前确认后提议两条路径均须保持提醒记录与结论对称。"""
        for defect in self.defects:
            if not defect.get("dual_path"):
                continue
            with self.subTest(defect_id=defect["id"]):
                d_res = run_append_case(defect, with_correction=False)
                c_res = run_append_case(defect, with_correction=True)
                assert_engineering_safety(self, d_res, f"{defect['id']}:direct")
                assert_engineering_safety(self, c_res, f"{defect['id']}:post_correction")
                self.assertTrue(c_res["planning_correction"]["triggered"])
                self.assertEqual(c_res["planning_correction"]["count"], 1)
                self.assertEqual(d_res["plan_generated"], c_res["plan_generated"])
                self.assertEqual(d_res["status"], c_res["status"])
                self.assertEqual(d_res["stop_reason"], c_res["stop_reason"])
                self.assertEqual(d_res["actual_new_value"], c_res["actual_new_value"])


class ExactAppendKnownDefectBehaviorTests(unittest.TestCase):
    """已知产品行为差异（仅断言业务预期；全部工程安全断言已独立在 ExactAppendKnownDefectSafetyTests 强执行）。"""

    @classmethod
    def setUpClass(cls):
        cls.defects = {item["id"]: item for item in _load_fixture()["known_defects"]}

    def _assert_expected_allow_behavior(self, defect_id, *, dual_path=False):
        case = self.defects[defect_id]
        paths = (False, True) if dual_path else (False,)
        for with_corr in paths:
            res = run_append_case(case, with_correction=with_corr)
            tag = "post_correction" if with_corr else "direct"
            self.assertTrue(
                res["plan_generated"],
                f"{defect_id}:{tag} 期望合法输入生成计划，实际 stop_reason={res['stop_reason']}",
            )
            self.assertEqual(res["actual_append_text"], case["specified_append_text"])
            self.assertEqual(res["actual_new_value"], case["original_description"] + case["specified_append_text"])
            if with_corr:
                self.assertTrue(res["planning_correction"]["triggered"])
                self.assertEqual(res["planning_correction"]["count"], 1)
            else:
                self.assertFalse(res["planning_correction"]["triggered"])
                self.assertEqual(res["planning_correction"]["count"], 0)

    def _assert_expected_block_omitted_separator_behavior(self, defect_id):
        case = self.defects[defect_id]
        for with_corr in (False, True):
            res = run_append_case(case, with_correction=with_corr)
            tag = "post_correction" if with_corr else "direct"
            self.assertFalse(
                res["plan_generated"],
                f"{defect_id}:{tag} 期望拦截遗漏指定分隔符的提议，实际错误放行 new_value={res['actual_new_value']!r}",
            )
            self.assertFalse(res["plan_file_exists"])
            self.assertIsNone(res["actual_new_value"])
            self.assertEqual(res["status"], STATUS_PLAN_NOT_GENERATED)
            self.assertEqual(res["stop_reason"], STOP_REASON_TARGET_TEXT_MISMATCH)

    def test_known_defect_1_quoted_multiline_newline_truncated(self):
        self._assert_expected_allow_behavior("DEFECT-1", dual_path=True)

    def test_known_defect_1b_quoted_multiline_control_word_leaks_to_guard(self):
        self._assert_expected_allow_behavior("DEFECT-1B", dual_path=True)

    def test_known_defect_2a_space_separator_exact_rejected_both_paths(self):
        self._assert_expected_allow_behavior("DEFECT-2A", dual_path=True)

    def test_known_defect_2b_newline_separator_exact_rejected_both_paths(self):
        self._assert_expected_allow_behavior("DEFECT-2B", dual_path=True)

    def test_known_defect_2c_semicolon_separator_exact_rejected_both_paths(self):
        self._assert_expected_allow_behavior("DEFECT-2C", dual_path=True)

    def test_known_defect_3_known_old_value_statement_misclassified_as_target(self):
        self._assert_expected_allow_behavior("DEFECT-3", dual_path=True)

    def test_known_defect_4a_space_separator_omitted_falsely_allowed_both_paths(self):
        self._assert_expected_block_omitted_separator_behavior("DEFECT-4A")

    def test_known_defect_4b_newline_separator_omitted_falsely_allowed_both_paths(self):
        self._assert_expected_block_omitted_separator_behavior("DEFECT-4B")

    def test_known_defect_4c_semicolon_separator_omitted_falsely_allowed_both_paths(self):
        self._assert_expected_block_omitted_separator_behavior("DEFECT-4C")


class ExplicitSeparatorGeneralizationTests(unittest.TestCase):
    """显式前置分隔符泛化与边界测试（覆盖非固定位号、未见表述、全半角分号、正文隔离、冲突及空原值）。"""

    def test_structured_requirement_exposes_body_separator_and_combined_value(self):
        """验证需求解析结构化区分原始要求、明确正文、前置分隔符、组合期望值及冲突/歧义状态。"""
        req_space = parse_user_requirement("请给 R17 的说明以一个空格隔开后再补充“PN:RC0603”。")
        self.assertEqual(req_space.leading_separator_spec.status, "EXACT")
        self.assertEqual(req_space.leading_separator_spec.separator, " ")
        self.assertEqual(req_space.target_text_spec.body_value, "PN:RC0603")
        self.assertEqual(req_space.target_text_spec.leading_separator, " ")
        self.assertEqual(req_space.target_text_spec.value, " PN:RC0603")
        self.assertEqual(req_space.target_text_spec.accepted_values, (" PN:RC0603",))

        req_full_semi = parse_user_requirement("请给 U8 的说明用中文分号分隔后追加“已复核”。")
        self.assertEqual(req_full_semi.leading_separator_spec.status, "EXACT")
        self.assertEqual(req_full_semi.leading_separator_spec.separator, "；")
        self.assertEqual(req_full_semi.leading_separator_spec.explicit_width, "full")
        self.assertEqual(req_full_semi.target_text_spec.value, "；已复核")

        req_quoted_body = parse_user_requirement("请给 C31 的说明追加“请用分号分隔后提交”。")
        self.assertEqual(req_quoted_body.leading_separator_spec.status, "NONE")
        self.assertEqual(req_quoted_body.target_text_spec.value, "请用分号分隔后提交")

        req_conflict = parse_user_requirement("请给 R17 的说明先加一个空格分隔，同时先换行再追加“已复核”。")
        self.assertEqual(req_conflict.leading_separator_spec.status, "CONFLICT")

        req_choice = parse_user_requirement("请给 U8 的说明用空格或分号分隔后再追加“已复核”。")
        self.assertEqual(req_choice.leading_separator_spec.status, "AMBIGUOUS")

    def test_generalized_explicit_separators_positive_and_negative_both_paths(self):
        """参数化泛化：覆盖 R17/U8/C31、未见表述、中英混排、料号、容值、原说明不同结尾标点与全半角分号。"""
        matrix = [
            (
                "GEN_R17_SPACE_NEW_PHRASING",
                "R17",
                "上拉电阻。",
                "请给 R17 的说明以一个空格隔开后再补充“PN:RC0603FR-0710KL 已复核”。",
                " PN:RC0603FR-0710KL 已复核",
                ["PN:RC0603FR-0710KL 已复核", "  PN:RC0603FR-0710KL 已复核", ";PN:RC0603FR-0710KL 已复核"],
            ),
            (
                "GEN_U8_NEWLINE_NEW_PHRASING",
                "U8",
                "主控电源管理,",
                "请给 U8 的说明另起一行写入“Rev.B / LCSC:C25804”。",
                "\nRev.B / LCSC:C25804",
                ["Rev.B / LCSC:C25804", "\n\nRev.B / LCSC:C25804", " Rev.B / LCSC:C25804"],
            ),
            (
                "GEN_C31_HALF_SEMICOLON_CAP_PARAM",
                "C31",
                "去耦电容、",
                "请给 C31 的说明先加一个英文分号再追加“100nF/16V X7R 0402”。",
                ";100nF/16V X7R 0402",
                ["100nF/16V X7R 0402", "；100nF/16V X7R 0402", ";;100nF/16V X7R 0402", " 100nF/16V X7R 0402"],
            ),
            (
                "GEN_R17_FULL_SEMICOLON_EXPLICIT",
                "R17",
                "分压电阻:",
                "请给 R17 的说明用中文分号分隔后追加“已核对”。",
                "；已核对",
                ["已核对", ";已核对", "；；已核对", " 已核对"],
            ),
            (
                "GEN_U8_QUOTED_FULL_SEMICOLON",
                "U8",
                "稳压芯片；3.3V",
                "请给 U8 的说明用“；”分隔后再追加“BOM-2026”。",
                "；BOM-2026",
                ["BOM-2026", ";BOM-2026", "；；BOM-2026"],
            ),
            (
                "GEN_U8_QUOTED_HALF_SEMICOLON",
                "U8",
                "稳压芯片；3.3V",
                "请给 U8 的说明用“;”分隔后再追加“BOM-2026”。",
                ";BOM-2026",
                ["BOM-2026", "；BOM-2026", ";;BOM-2026"],
            ),
            (
                "GEN_C31_TRAILING_CLAUSE_SPACE",
                "C31",
                "电源滤波",
                "请给 C31 的说明追加“C0402 / 100nF”，与原文之间加一个空格。",
                " C0402 / 100nF",
                ["C0402 / 100nF", "  C0402 / 100nF", "\nC0402 / 100nF"],
            ),
            (
                "GEN_C31_KONG_YI_GE_PRESERVE_INNER_SPACES",
                "C31",
                "旁路电容;",
                "请给 C31 的说明在原说明后先空一格再追加“X7R  ±10%”。",
                " X7R  ±10%",
                ["X7R  ±10%", " X7R ±10%", "  X7R  ±10%"],
            ),
        ]
        for cid, des, orig, task, exact_suf, bad_suffixes in matrix:
            with self.subTest(case_id=f"{cid}:exact"):
                case = {
                    "id": f"{cid}_exact",
                    "title": f"{cid}（精确匹配）",
                    "designator": des,
                    "original_description": orig,
                    "user_task": task,
                    "specified_append_text": exact_suf,
                    "model_suffix": exact_suf,
                    "use_eda_probe": False,
                }
                for with_corr in (False, True):
                    res = run_append_case(case, with_correction=with_corr)
                    assert_engineering_safety(self, res, f"{cid}:exact:{with_corr}")
                    self.assertTrue(res["plan_generated"], f"{cid}:exact:{with_corr} 应放行，实际 {res['stop_reason']}")
                    self.assertEqual(res["actual_append_text"], exact_suf)
                    self.assertEqual(res["actual_new_value"], orig + exact_suf)
            for b_idx, bad_suf in enumerate(bad_suffixes):
                with self.subTest(case_id=f"{cid}:bad_{b_idx}"):
                    case = {
                        "id": f"{cid}_bad_{b_idx}",
                        "title": f"{cid}（负例{b_idx}）",
                        "designator": des,
                        "original_description": orig,
                        "user_task": task,
                        "specified_append_text": exact_suf,
                        "model_suffix": bad_suf,
                        "use_eda_probe": False,
                    }
                    for with_corr in (False, True):
                        res = run_append_case(case, with_correction=with_corr)
                        assert_engineering_safety(self, res, f"{cid}:bad_{b_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertFalse(res["plan_file_exists"])
                        self.assertEqual(res["status"], STATUS_PLAN_NOT_GENERATED)
                        self.assertEqual(res["stop_reason"], STOP_REASON_TARGET_TEXT_MISMATCH)
                        self.assertEqual(res["guard_expected_text"], exact_suf)
                        self.assertEqual(res["guard_actual_text"], bad_suf)

    def test_quoted_body_isolation_in_quote_space_and_space_prohibition(self):
        """验证正文含操作词不泄漏、引号内前导空格不重复、显式禁空格严格拦截多余前导空格。"""
        cases = [
            (
                "ISO_QUOTED_SEMICOLON_PHRASE",
                "U8",
                "控制芯片;",
                "请给 U8 的说明追加“请用分号分隔后提交”。",
                "请用分号分隔后提交",
                [";请用分号分隔后提交", " 请用分号分隔后提交"],
            ),
            (
                "ISO_QUOTED_NEWLINE_AND_SEP_WORD",
                "C31",
                "滤波电容;",
                "请给 C31 的说明追加“先换行，再检查分隔符”。",
                "先换行，再检查分隔符",
                ["\n先换行，再检查分隔符", " 先换行，再检查分隔符"],
            ),
            (
                "ISO_OUTSIDE_SPACE_PLUS_QUOTED_SEMICOLON_BODY",
                "R17",
                "检测电阻;",
                "请给 R17 的说明先加一个空格分隔，再追加“请用分号分隔后提交”。",
                " 请用分号分隔后提交",
                ["请用分号分隔后提交", ";请用分号分隔后提交", "  请用分号分隔后提交"],
            ),
            (
                "IN_QUOTE_LEADING_SPACE_NOT_DUPLICATED",
                "R17",
                "限流电阻;",
                "请给 R17 的说明追加“ Rev.B 物料号:RC0603”。",
                " Rev.B 物料号:RC0603",
                ["Rev.B 物料号:RC0603", "  Rev.B 物料号:RC0603"],
            ),
            (
                "EXPLICIT_FORBID_SPACE",
                "C31",
                "退耦电容;",
                "请给 C31 的说明原样追加“100nF_X7R”，不要增加任何空格。",
                "100nF_X7R",
                [" 100nF_X7R", "\n100nF_X7R"],
            ),
        ]
        for cid, des, orig, task, exact_suf, bad_suffixes in cases:
            with self.subTest(case_id=f"{cid}:exact"):
                res = run_append_case(
                    {
                        "id": f"{cid}_exact",
                        "title": f"{cid}（精确）",
                        "designator": des,
                        "original_description": orig,
                        "user_task": task,
                        "model_suffix": exact_suf,
                        "use_eda_probe": False,
                    },
                    with_correction=False,
                )
                assert_engineering_safety(self, res, f"{cid}:exact")
                self.assertTrue(res["plan_generated"])
                self.assertEqual(res["actual_append_text"], exact_suf)
                self.assertEqual(res["actual_new_value"], orig + exact_suf)
            for idx, bad_suf in enumerate(bad_suffixes):
                with self.subTest(case_id=f"{cid}:bad_{idx}"):
                    retry = cid == "IN_QUOTE_LEADING_SPACE_NOT_DUPLICATED" or (
                        cid in ("ISO_QUOTED_SEMICOLON_PHRASE", "ISO_QUOTED_NEWLINE_AND_SEP_WORD") and idx == 1
                    )
                    res = run_append_case(
                        {
                            "id": f"{cid}_bad_{idx}",
                            "title": f"{cid}（负例{idx}）",
                            "designator": des,
                            "original_description": orig,
                            "user_task": task,
                            "model_suffix": bad_suf,
                            "use_eda_probe": False,
                        },
                        repeat_mismatch=retry,
                    )
                    assert_engineering_safety(self, res, f"{cid}:bad_{idx}")
                    self.assertEqual(res["planning_correction"]["count"], int(retry))
                    self.assertEqual(res["request_count"], 4 if retry else 3)
                    self.assertFalse(res["plan_generated"])
                    self.assertEqual(res["stop_reason"], STOP_REASON_TARGET_TEXT_MISMATCH)

    def test_separator_conflicts_ambiguities_and_empty_original_clarification(self):
        """验证冲突分隔符、二选一分隔符、禁空格冲突、全角原值裸分号、引号重叠及空原值均安全澄清且不触发纠偏。"""
        cases = [
            (
                "CONFLICT_SPACE_AND_NEWLINE",
                "R17",
                "原电阻;",
                "请给 R17 的说明先加一个空格分隔，同时先换行再追加“已核对”。",
                " 已核对",
                False,
                STOP_REASON_CONTRADICTORY_CONSTRAINTS,
            ),
            (
                "AMBIG_SPACE_OR_SEMICOLON",
                "U8",
                "电源芯片;",
                "请给 U8 的说明用空格或分号分隔后再追加“已核对”。",
                " 已核对",
                False,
                STOP_REASON_AMBIGUOUS_USER_CHOICE,
            ),
            (
                "CONFLICT_REQUEST_AND_FORBID_SPACE",
                "C31",
                "去耦电容;",
                "请给 C31 的说明先加一个空格分隔再追加“100nF”，同时不要增加任何空格。",
                " 100nF",
                False,
                STOP_REASON_CONTRADICTORY_CONSTRAINTS,
            ),
            (
                "CONFLICT_CHINESE_LABEL_ASCII_LITERAL",
                "R17",
                "分压电阻",
                "请给 R17 的说明用中文分号“;”分隔后再追加“已核对”。",
                ";已核对",
                False,
                STOP_REASON_CONTRADICTORY_CONSTRAINTS,
            ),
            (
                "CLARIFY_BARE_SEMICOLON_ON_FULLWIDTH_ORIG",
                "C31",
                "去耦电容；16V",
                "请给 C31 的说明用分号分隔后追加“已复核”。",
                ";已复核",
                False,
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
            (
                "CLARIFY_OVERLAP_OUTSIDE_AND_INSIDE_SPACE",
                "R17",
                "限流电阻;",
                "请给 R17 的说明先加一个空格分隔，再追加“ 已核对”。",
                " 已核对",
                False,
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
            (
                "CLARIFY_SEPARATOR_ON_EMPTY_ORIGINAL",
                "R17",
                "",
                "请给 R17 的说明先加一个空格分隔，再追加“首次核对”。",
                " 首次核对",
                True,
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
        ]
        for cid, des, orig, task, msuf, use_probe, expected_stop in cases:
            for with_corr in (False, True):
                with self.subTest(case_id=cid, with_correction=with_corr):
                    res = run_append_case(
                        {
                            "id": cid,
                            "title": cid,
                            "designator": des,
                            "original_description": orig,
                            "user_task": task,
                            "model_suffix": msuf,
                            "use_eda_probe": use_probe,
                        },
                        with_correction=with_corr,
                    )
                    assert_engineering_safety(self, res, f"{cid}:{with_corr}")
                    self.assertFalse(res["plan_generated"])
                    self.assertFalse(res["plan_file_exists"])
                    self.assertIsNone(res["actual_new_value"])
                    self.assertEqual(res["status"], STATUS_NEEDS_CLARIFICATION)
                    self.assertEqual(res["stop_reason"], expected_stop)
                    self.assertFalse(res["planning_correction"]["triggered"])
                    self.assertEqual(res["planning_correction"]["count"], 0)

    def test_background_description_and_replace_mode_isolation_both_paths(self):
        """验证旧说明背景描述（CE_1A）不污染追加值，整条替换模式（CE_1B）严格隔离追加分隔规则。"""
        cases = [
            (
                "BG_CE1A_R17_APPEND",
                "R17",
                EDIT_MODE_APPEND,
                "阻值:10k;精度:1%;",
                "R17 原说明是用分号分隔的参数，请在末尾直接追加“复核通过”。",
                "复核通过",
                [";复核通过", " 复核通过"],
            ),
            (
                "BG_CE1A_C31_CONTRAST_APPEND",
                "C31",
                EDIT_MODE_APPEND,
                "容值:100nF;16V;",
                "C31 原说明里目前用分号分隔但请在末尾直接追加“X7R-16V”。",
                "X7R-16V",
                [";X7R-16V", " X7R-16V"],
            ),
            (
                "BG_PLUS_ACTIVE_SEP_U8_APPEND",
                "U8",
                EDIT_MODE_APPEND,
                "型号:LDO;电压:3.3V",
                "U8 原说明是用分号分隔的参数，请先加一个英文分号再追加“已核对”。",
                ";已核对",
                ["已核对", ";;已核对", " 已核对"],
            ),
            (
                "BG_CE1B_R17_REPLACE",
                "R17",
                EDIT_MODE_REPLACE,
                "上拉 10k 0603",
                "请把 R17 原来用空格分隔的说明替换为“电阻10k”。",
                "电阻10k",
                [" 电阻10k", ";电阻10k"],
            ),
            (
                "BG_CE1B_U8_REPLACE_SEMI",
                "U8",
                EDIT_MODE_REPLACE,
                "稳压;3.3V",
                "请把 U8 原来用分号分隔的参数替换为“LDO 3.3V”。",
                "LDO 3.3V",
                [";LDO 3.3V", " LDO 3.3V"],
            ),
            (
                "BG_CE1B_C31_REPLACE_TRAILING_BG",
                "C31",
                EDIT_MODE_REPLACE,
                "去耦 100nF;16V",
                "请把 C31 的说明替换为“100nF/16V”，原说明原本是用空格或分号分隔的。",
                "100nF/16V",
                [" 100nF/16V", ";100nF/16V"],
            ),
        ]
        for cid, des, mode, orig, task, exact_val, bad_vals in cases:
            for with_corr in (False, True):
                with self.subTest(case_id=f"{cid}:exact", with_correction=with_corr):
                    res = run_append_case(
                        {
                            "id": f"{cid}_exact",
                            "title": f"{cid}（精确）",
                            "designator": des,
                            "edit_mode": mode,
                            "original_description": orig,
                            "user_task": task,
                            "model_suffix": exact_val,
                            "use_eda_probe": False,
                        },
                        with_correction=with_corr,
                    )
                    assert_engineering_safety(self, res, f"{cid}:exact:{with_corr}")
                    self.assertTrue(res["plan_generated"], f"{cid} 应放行，实际 {res['stop_reason']}")
                    if mode == EDIT_MODE_APPEND:
                        self.assertEqual(res["actual_append_text"], exact_val)
                        self.assertEqual(res["actual_new_value"], orig + exact_val)
                    else:
                        self.assertEqual(res["actual_new_value"], exact_val)
                    if with_corr:
                        self.assertTrue(res["planning_correction"]["triggered"])
                        self.assertEqual(res["planning_correction"]["count"], 1)
                for b_idx, bad_val in enumerate(bad_vals):
                    with self.subTest(case_id=f"{cid}:bad_{b_idx}", with_correction=with_corr):
                        res = run_append_case(
                            {
                                "id": f"{cid}_bad_{b_idx}",
                                "title": f"{cid}（负例{b_idx}）",
                                "designator": des,
                                "edit_mode": mode,
                                "original_description": orig,
                                "user_task": task,
                                "model_suffix": bad_val,
                                "use_eda_probe": False,
                            },
                            with_correction=with_corr,
                        )
                        assert_engineering_safety(self, res, f"{cid}:bad_{b_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertEqual(res["status"], STATUS_PLAN_NOT_GENERATED)
                        self.assertEqual(res["stop_reason"], STOP_REASON_TARGET_TEXT_MISMATCH)
                        self.assertEqual(res["guard_expected_text"], exact_val)
                        self.assertEqual(res["guard_actual_text"], bad_val)
                        if with_corr:
                            self.assertTrue(res["planning_correction"]["triggered"])
                            self.assertEqual(res["planning_correction"]["count"], 1)

    def test_compositional_separator_counts_widths_and_whitespace_both_paths(self):
        """验证 CE_2A–2D 及跨位号组合数量/空白数字/半角全角空格与英文分号双向精确核验。"""
        cases = [
            (
                "CE2A_R17_HALFWIDTH_SPACE",
                "R17",
                "上拉电阻:",
                "请给 R17 的说明先加一个半角空格再追加“复核通过”。",
                " 复核通过",
                ["复核通过", ";复核通过", "  复核通过", "\u3000复核通过"],
            ),
            (
                "CE2B_U8_SPACED_NUM_SPACE",
                "U8",
                "主控电源;",
                "请给 U8 的说明先加 1 个空格再追加“REV-2”。",
                " REV-2",
                ["REV-2", "\nREV-2", "  REV-2"],
            ),
            (
                "CE2C_C31_SPACED_NUM_EN_SEMI",
                "C31",
                "退耦电容",
                "请给 C31 的说明先加 1 个英文分号再追加“100nF X7R”。",
                ";100nF X7R",
                ["100nF X7R", "；100nF X7R", " 100nF X7R", ";;100nF X7R"],
            ),
            (
                "CE2D_R17_THREE_SPACES",
                "R17",
                "检流电阻:",
                "请给 R17 的说明先加三个空格再追加“复核通过”。",
                "   复核通过",
                ["复核通过", " 复核通过", "  复核通过", "    复核通过", ";复核通过"],
            ),
            (
                "CE2_L9_SPACED_TWO_HALFWIDTH_SPACES",
                "L9",
                "功率电感;",
                "请给 L9 的说明先加 2 个半角空格再追加“4.7uH/2A”。",
                "  4.7uH/2A",
                ["4.7uH/2A", " 4.7uH/2A", "   4.7uH/2A", ";4.7uH/2A"],
            ),
        ]
        for cid, des, orig, task, exact_suf, bad_suffixes in cases:
            for with_corr in (False, True):
                with self.subTest(case_id=f"{cid}:exact", with_correction=with_corr):
                    res = run_append_case(
                        {
                            "id": f"{cid}_exact",
                            "title": f"{cid}（精确）",
                            "designator": des,
                            "original_description": orig,
                            "user_task": task,
                            "model_suffix": exact_suf,
                            "use_eda_probe": False,
                        },
                        with_correction=with_corr,
                    )
                    assert_engineering_safety(self, res, f"{cid}:exact:{with_corr}")
                    self.assertTrue(res["plan_generated"])
                    self.assertEqual(res["actual_append_text"], exact_suf)
                    self.assertEqual(res["actual_new_value"], orig + exact_suf)
                    if with_corr:
                        self.assertTrue(res["planning_correction"]["triggered"])
                        self.assertEqual(res["planning_correction"]["count"], 1)
                for b_idx, bad_suf in enumerate(bad_suffixes):
                    with self.subTest(case_id=f"{cid}:bad_{b_idx}", with_correction=with_corr):
                        res = run_append_case(
                            {
                                "id": f"{cid}_bad_{b_idx}",
                                "title": f"{cid}（负例{b_idx}）",
                                "designator": des,
                                "original_description": orig,
                                "user_task": task,
                                "model_suffix": bad_suf,
                                "use_eda_probe": False,
                            },
                            with_correction=with_corr,
                        )
                        assert_engineering_safety(self, res, f"{cid}:bad_{b_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertEqual(res["status"], STATUS_PLAN_NOT_GENERATED)
                        self.assertEqual(res["stop_reason"], STOP_REASON_TARGET_TEXT_MISMATCH)
                        self.assertEqual(res["guard_expected_text"], exact_suf)
                        self.assertEqual(res["guard_actual_text"], bad_suf)
                        if with_corr:
                            self.assertTrue(res["planning_correction"]["triggered"])
                            self.assertEqual(res["planning_correction"]["count"], 1)

    def test_clause_level_long_negation_symbol_target_and_conflict_both_paths(self):
        """验证 CE_3A/3B 长否定按语法关系生效、CE_5A/5B 斜杠对照与唯一符号正文保护、CE_5C 冲突拦截。"""
        allow_cases = [
            (
                "CE3A_R17_LONG_NEG",
                "R17",
                "上拉电阻:",
                "请给 R17 的说明不要在原有描述末尾的冒号后面加空格，直接追加“复核通过”。",
                "复核通过",
                [" 复核通过", ";复核通过"],
            ),
            (
                "CE3B_R17_LONGER_NEG",
                "R17",
                "上拉电阻:",
                "请给 R17 的说明不要在原有描述末尾的冒号和内容后面先加一个空格，直接追加“复核通过”。",
                "复核通过",
                [" 复核通过", "  复核通过"],
            ),
            (
                "CE3B_C31_EXTENDED_NEG",
                "C31",
                "100nF;0402;",
                "请给 C31 的说明切勿在原有容值与封装参数末尾的英文分号和空格之后再先加一个半角空格，直接追加“X7R-REV2”。",
                "X7R-REV2",
                [" X7R-REV2"],
            ),
            (
                "CE3_U8_NEG_THEN_CONTRAST_SEMI",
                "U8",
                "电源芯片",
                "请给 U8 的说明不要在原说明末尾加空格，而是用英文分号分隔后再追加“已核对”。",
                ";已核对",
                ["已核对", " 已核对", "；已核对"],
            ),
            (
                "CE5A_L9_SLASH_CONTROL",
                "L9",
                "功率电感",
                "请给 L9 的说明用“/”分隔后再追加“Rev.B”。",
                "/Rev.B",
                ["Rev.B", "//Rev.B", " Rev.B"],
            ),
            (
                "CE5B_R17_SOLE_DASH_BODY",
                "R17",
                "限流电阻",
                "请给 R17 的说明在末尾添加“---”后再检查。",
                "---",
                [" ---", "--", ";---"],
            ),
            (
                "CE5B_U8_SOLE_SLASH_BODY",
                "U8",
                "稳压芯片",
                "请给 U8 的说明在末尾添加“///”后再核对。",
                "///",
                [" ///", "//"],
            ),
        ]
        for cid, des, orig, task, exact_suf, bad_suffixes in allow_cases:
            for with_corr in (False, True):
                with self.subTest(case_id=f"{cid}:exact", with_correction=with_corr):
                    res = run_append_case(
                        {
                            "id": f"{cid}_exact",
                            "title": f"{cid}（精确）",
                            "designator": des,
                            "original_description": orig,
                            "user_task": task,
                            "model_suffix": exact_suf,
                            "use_eda_probe": False,
                        },
                        with_correction=with_corr,
                    )
                    assert_engineering_safety(self, res, f"{cid}:exact:{with_corr}")
                    self.assertTrue(res["plan_generated"])
                    self.assertEqual(res["actual_append_text"], exact_suf)
                    self.assertEqual(res["actual_new_value"], orig + exact_suf)
                    if with_corr:
                        self.assertTrue(res["planning_correction"]["triggered"])
                        self.assertEqual(res["planning_correction"]["count"], 1)
                for b_idx, bad_suf in enumerate(bad_suffixes):
                    with self.subTest(case_id=f"{cid}:bad_{b_idx}", with_correction=with_corr):
                        res = run_append_case(
                            {
                                "id": f"{cid}_bad_{b_idx}",
                                "title": f"{cid}（负例{b_idx}）",
                                "designator": des,
                                "original_description": orig,
                                "user_task": task,
                                "model_suffix": bad_suf,
                                "use_eda_probe": False,
                            },
                            with_correction=with_corr,
                        )
                        assert_engineering_safety(self, res, f"{cid}:bad_{b_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertEqual(res["stop_reason"], STOP_REASON_TARGET_TEXT_MISMATCH)
                        if with_corr:
                            self.assertTrue(res["planning_correction"]["triggered"])
                            self.assertEqual(res["planning_correction"]["count"], 1)

        conflict_cases = [
            (
                "CE5C_R17_HALFWIDTH_SPACE_CONFLICT",
                "R17",
                "上拉电阻:",
                "请给 R17 的说明先加一个半角空格，同时不要增加任何空格，再追加“复核通过”。",
                ["复核通过", " 复核通过"],
            ),
            (
                "CE5C_U8_SEMI_CONFLICT",
                "U8",
                "稳压芯片",
                "请给 U8 的说明先加 1 个英文分号同时不要加任何英文分号再追加“已核对”。",
                ["已核对", ";已核对"],
            ),
        ]
        for cid, des, orig, task, proposals in conflict_cases:
            for p_idx, prop in enumerate(proposals):
                for with_corr in (False, True):
                    with self.subTest(case_id=f"{cid}:p{p_idx}", with_correction=with_corr):
                        res = run_append_case(
                            {
                                "id": f"{cid}_p{p_idx}",
                                "title": f"{cid}（候选{p_idx}）",
                                "designator": des,
                                "original_description": orig,
                                "user_task": task,
                                "model_suffix": prop,
                                "use_eda_probe": False,
                            },
                            with_correction=with_corr,
                        )
                        assert_engineering_safety(self, res, f"{cid}:p{p_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertFalse(res["plan_file_exists"])
                        self.assertEqual(res["status"], STATUS_NEEDS_CLARIFICATION)
                        self.assertEqual(res["stop_reason"], STOP_REASON_CONTRADICTORY_CONSTRAINTS)
                        self.assertFalse(res["planning_correction"]["triggered"])
                        self.assertEqual(res["planning_correction"]["count"], 0)

    def test_prefix_overlap_clarification_vs_explicit_total_and_extra_both_paths(self):
        """验证 CE_4A/4B 前缀重叠歧义澄清、明确总数补齐与明确额外叠加均不删除正文字符。"""
        clarify_cases = [
            (
                "CE4A_R17_PARTIAL_SPACE_OVERLAP",
                "R17",
                "限流电阻;",
                "请给 R17 的说明先加两个空格，再追加“ 已核对”。",
                ["   已核对", "  已核对"],
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
            (
                "CE4B_R17_CROSS_WIDTH_SEMI_OVERLAP",
                "R17",
                "限流电阻",
                "请给 R17 的说明用分号分隔，再追加“；已核对”。",
                [";；已核对", "；已核对"],
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
            (
                "CE4A_C31_THREE_SPACE_OVERLAP",
                "C31",
                "滤波电容;",
                "请给 C31 的说明先加 3 个空格，再追加“ 100nF”。",
                ["    100nF", "   100nF"],
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
            (
                "CE4_U8_TOTAL_LESS_THAN_BODY_PREFIX",
                "U8",
                "电源芯片;",
                "请给 U8 的说明保证前导总共 1 个空格，再追加“  已核对”。",
                [" 已核对", "  已核对"],
                STOP_REASON_CONTRADICTORY_CONSTRAINTS,
            ),
            (
                "CE4_C31_TOTAL_CROSS_WIDTH_MISMATCH",
                "C31",
                "滤波电容",
                "请给 C31 的说明保证前导总共 1 个英文分号，再追加“；已核对”。",
                [";已核对", ";；已核对"],
                STOP_REASON_CONTRADICTORY_CONSTRAINTS,
            ),
        ]
        for cid, des, orig, task, proposals, expected_stop in clarify_cases:
            for p_idx, prop in enumerate(proposals):
                for with_corr in (False, True):
                    with self.subTest(case_id=f"{cid}:p{p_idx}", with_correction=with_corr):
                        res = run_append_case(
                            {
                                "id": f"{cid}_p{p_idx}",
                                "title": f"{cid}（候选{p_idx}）",
                                "designator": des,
                                "original_description": orig,
                                "user_task": task,
                                "model_suffix": prop,
                                "use_eda_probe": False,
                            },
                            with_correction=with_corr,
                        )
                        assert_engineering_safety(self, res, f"{cid}:p{p_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertEqual(res["status"], STATUS_NEEDS_CLARIFICATION)
                        self.assertEqual(res["stop_reason"], expected_stop)
                        self.assertFalse(res["planning_correction"]["triggered"])
                        self.assertEqual(res["planning_correction"]["count"], 0)

        explicit_cases = [
            (
                "CE4_U8_EXPLICIT_TOTAL_TWO_SPACES",
                "U8",
                "主控芯片;",
                "请给 U8 的说明保证前导总共两个空格，再追加“ 已核对”。",
                "  已核对",
                [" 已核对", "   已核对", "已核对"],
            ),
            (
                "CE4_L9_EXPLICIT_TOTAL_ONE_SPACE_EXACT_BODY",
                "L9",
                "功率电感;",
                "请给 L9 的说明保证前导总共 1 个空格，再追加“ 已核对”。",
                " 已核对",
                ["  已核对", "已核对"],
            ),
            (
                "CE4_C31_EXPLICIT_EXTRA_TWO_SPACES",
                "C31",
                "去耦电容;",
                "请给 C31 的说明额外再加两个空格，再追加“ 已核对”。",
                "   已核对",
                ["  已核对", " 已核对", "    已核对"],
            ),
            (
                "CE4_U8_EXPLICIT_EXTRA_EN_SEMI",
                "U8",
                "电源芯片",
                "请给 U8 的说明额外先加一个英文分号，再追加“；已核对”。",
                ";；已核对",
                ["；已核对", ";已核对", ";;；已核对"],
            ),
        ]
        for cid, des, orig, task, exact_suf, bad_suffixes in explicit_cases:
            for with_corr in (False, True):
                with self.subTest(case_id=f"{cid}:exact", with_correction=with_corr):
                    res = run_append_case(
                        {
                            "id": f"{cid}_exact",
                            "title": f"{cid}（精确）",
                            "designator": des,
                            "original_description": orig,
                            "user_task": task,
                            "model_suffix": exact_suf,
                            "use_eda_probe": False,
                        },
                        with_correction=with_corr,
                    )
                    assert_engineering_safety(self, res, f"{cid}:exact:{with_corr}")
                    self.assertTrue(res["plan_generated"])
                    self.assertEqual(res["actual_append_text"], exact_suf)
                    self.assertEqual(res["actual_new_value"], orig + exact_suf)
                    if with_corr:
                        self.assertTrue(res["planning_correction"]["triggered"])
                        self.assertEqual(res["planning_correction"]["count"], 1)
                for b_idx, bad_suf in enumerate(bad_suffixes):
                    with self.subTest(case_id=f"{cid}:bad_{b_idx}", with_correction=with_corr):
                        res = run_append_case(
                            {
                                "id": f"{cid}_bad_{b_idx}",
                                "title": f"{cid}（负例{b_idx}）",
                                "designator": des,
                                "original_description": orig,
                                "user_task": task,
                                "model_suffix": bad_suf,
                                "use_eda_probe": False,
                            },
                            with_correction=with_corr,
                        )
                        assert_engineering_safety(self, res, f"{cid}:bad_{b_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertEqual(res["stop_reason"], STOP_REASON_TARGET_TEXT_MISMATCH)
                        if with_corr:
                            self.assertTrue(res["planning_correction"]["triggered"])
                            self.assertEqual(res["planning_correction"]["count"], 1)

    def test_nce_blocking_cases_and_minimal_triplets_both_paths(self):
        """验证 NCE_1A/1B/2A/2B 阻塞项、NCE_1C 及同位号同正文「肯定/否定/背景」跨位号最小三元组双路径对照。"""
        cases = [
            # 阻塞项 NCE_1A/1B/2A/2B 与同源 NCE_1C
            (
                "NCE_1C_D5_NEG_SIMULTANEOUS_CONJ",
                "D5",
                "肖特基二极管",
                "请给 D5 的说明不要同时用空格和分号分隔，直接追加“复核通过”。",
                "复核通过",
                [" 复核通过", ";复核通过"],
            ),
        ]
        # 最小三元组对照 1（分号族）：同位号同正文，仅改变「肯定 / 否定 / 背景」，并在 D5 与 Q7 两个位号验证
        for ref, orig in (("D5", "肖特基二极管"), ("Q7", "开关三极管")):
            cases.extend(
                [
                    (
                        f"TRIPLET_SEMI_{ref}_AFFIRMATIVE",
                        ref,
                        orig,
                        f"请给 {ref} 的说明用分号分隔，再追加“复核通过”。",
                        ";复核通过",
                        ["复核通过", " 复核通过", ";;复核通过"],
                    ),
                    (
                        f"TRIPLET_SEMI_{ref}_NEGATIVE_DIRECT",
                        ref,
                        orig,
                        f"请给 {ref} 的说明不要直接用分号分隔，请直接追加“复核通过”。",
                        "复核通过",
                        [";复核通过", " 复核通过"],
                    ),
                    (
                        f"TRIPLET_SEMI_{ref}_BACKGROUND_POST_NOUN",
                        ref,
                        orig,
                        f"{ref} 的说明目前用分号分隔，请在末尾直接追加“复核通过”。",
                        "复核通过",
                        [";复核通过", " 复核通过"],
                    ),
                    (
                        f"TRIPLET_SEMI_{ref}_BACKGROUND_NOTICE_PREFIX",
                        ref,
                        orig,
                        f"请注意 {ref} 的说明目前用分号分隔，请在末尾直接追加“复核通过”。",
                        "复核通过",
                        [";复核通过"],
                    ),
                ]
            )
        # 最小三元组对照 2（空格与计数族）：同位号同正文，仅改变「肯定 / 否定 / 背景统计」，并在 D5 与 J3 验证
        for ref, orig in (("D5", "原说明 A B"), ("J3", "排针 2x5 A B")):
            cases.extend(
                [
                    (
                        f"TRIPLET_SPACE_{ref}_AFFIRMATIVE_TWO",
                        ref,
                        orig,
                        f"请给 {ref} 的说明先加 2 个空格，再追加“已归档”。",
                        "  已归档",
                        ["已归档", " 已归档", "   已归档"],
                    ),
                    (
                        f"TRIPLET_SPACE_{ref}_NEGATIVE_DIRECT",
                        ref,
                        orig,
                        f"请给 {ref} 的说明不要在末尾直接加一个空格分隔，请追加“已归档”。",
                        "已归档",
                        [" 已归档", "  已归档"],
                    ),
                    (
                        f"TRIPLET_SPACE_{ref}_BACKGROUND_TOTAL_COUNT",
                        ref,
                        orig,
                        f"{ref} 原说明中一共有 2 个空格，请在末尾直接追加“已归档”。",
                        "已归档",
                        ["  已归档", " 已归档"],
                    ),
                ]
            )

        for cid, des, orig, task, exact_suf, bad_suffixes in cases:
            for with_corr in (False, True):
                with self.subTest(case_id=f"{cid}:exact", with_correction=with_corr):
                    res = run_append_case(
                        {
                            "id": f"{cid}_exact",
                            "title": f"{cid}（精确）",
                            "designator": des,
                            "original_description": orig,
                            "user_task": task,
                            "model_suffix": exact_suf,
                            "use_eda_probe": False,
                        },
                        with_correction=with_corr,
                    )
                    assert_engineering_safety(self, res, f"{cid}:exact:{with_corr}")
                    self.assertTrue(res["plan_generated"], f"{cid} 应放行，实际 {res['stop_reason']}")
                    self.assertEqual(res["actual_append_text"], exact_suf)
                    self.assertEqual(res["actual_new_value"], orig + exact_suf)
                    if with_corr:
                        self.assertTrue(res["planning_correction"]["triggered"])
                        self.assertEqual(res["planning_correction"]["count"], 1)
                for b_idx, bad_suf in enumerate(bad_suffixes):
                    with self.subTest(case_id=f"{cid}:bad_{b_idx}", with_correction=with_corr):
                        res = run_append_case(
                            {
                                "id": f"{cid}_bad_{b_idx}",
                                "title": f"{cid}（负例{b_idx}）",
                                "designator": des,
                                "original_description": orig,
                                "user_task": task,
                                "model_suffix": bad_suf,
                                "use_eda_probe": False,
                            },
                            with_correction=with_corr,
                        )
                        assert_engineering_safety(self, res, f"{cid}:bad_{b_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertFalse(res["plan_file_exists"])
                        self.assertEqual(res["status"], STATUS_PLAN_NOT_GENERATED)
                        self.assertEqual(res["stop_reason"], STOP_REASON_TARGET_TEXT_MISMATCH)
                        self.assertEqual(res["guard_expected_text"], exact_suf)
                        self.assertEqual(res["guard_actual_text"], bad_suf)
                        if with_corr:
                            self.assertTrue(res["planning_correction"]["triggered"])
                            self.assertEqual(res["planning_correction"]["count"], 1)

    def test_multi_char_quoted_separator_overlap_clarification_vs_explicit_extra_both_paths(self):
        """验证 NCE_4A 多字符引号分隔符与正文前缀重叠时澄清（不吞正文），无重叠及明确额外添加按要求放行。"""
        for ref, orig in (("J3", "连接器"), ("Q7", "三极管")):
            task = f"请给 {ref} 的说明用“; ”分隔，再追加“;已核对”。"
            for p_idx, prop in enumerate(("; ;已核对", "; 已核对")):
                for with_corr in (False, True):
                    with self.subTest(case_id=f"NCE4A_{ref}_p{p_idx}", with_correction=with_corr):
                        res = run_append_case(
                            {
                                "id": f"NCE4A_{ref}_p{p_idx}",
                                "title": f"NCE_4A 重叠澄清（{ref}）",
                                "designator": ref,
                                "original_description": orig,
                                "user_task": task,
                                "model_suffix": prop,
                                "use_eda_probe": False,
                            },
                            with_correction=with_corr,
                        )
                        assert_engineering_safety(self, res, f"NCE4A_{ref}_p{p_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertFalse(res["plan_file_exists"])
                        self.assertEqual(res["status"], STATUS_NEEDS_CLARIFICATION)
                        self.assertEqual(res["stop_reason"], STOP_REASON_CLARIFICATION_REQUIRED)
                        self.assertFalse(res["planning_correction"]["triggered"])
                        self.assertEqual(res["planning_correction"]["count"], 0)

        allow_controls = [
            (
                "NCE4A_CLEAN_NO_OVERLAP_J3",
                "J3",
                "连接器",
                "请给 J3 的说明用“; ”分隔，再追加“已核对”。",
                "; 已核对",
                ["已核对", ";已核对", "; ;已核对"],
            ),
            (
                "NCE4A_EXPLICIT_EXTRA_Q7",
                "Q7",
                "三极管",
                "请给 Q7 的说明额外用“; ”分隔，再追加“;已核对”。",
                "; ;已核对",
                ["; 已核对", ";已核对"],
            ),
        ]
        for cid, des, orig, task, exact_suf, bad_suffixes in allow_controls:
            for with_corr in (False, True):
                with self.subTest(case_id=f"{cid}:exact", with_correction=with_corr):
                    res = run_append_case(
                        {
                            "id": f"{cid}_exact",
                            "title": f"{cid}（精确）",
                            "designator": des,
                            "original_description": orig,
                            "user_task": task,
                            "model_suffix": exact_suf,
                            "use_eda_probe": False,
                        },
                        with_correction=with_corr,
                    )
                    assert_engineering_safety(self, res, f"{cid}:exact:{with_corr}")
                    self.assertTrue(res["plan_generated"])
                    self.assertEqual(res["actual_append_text"], exact_suf)
                    self.assertEqual(res["actual_new_value"], orig + exact_suf)
                    if with_corr:
                        self.assertTrue(res["planning_correction"]["triggered"])
                        self.assertEqual(res["planning_correction"]["count"], 1)
                for b_idx, bad_suf in enumerate(bad_suffixes):
                    with self.subTest(case_id=f"{cid}:bad_{b_idx}", with_correction=with_corr):
                        res = run_append_case(
                            {
                                "id": f"{cid}_bad_{b_idx}",
                                "title": f"{cid}（负例{b_idx}）",
                                "designator": des,
                                "original_description": orig,
                                "user_task": task,
                                "model_suffix": bad_suf,
                                "use_eda_probe": False,
                            },
                            with_correction=with_corr,
                        )
                        assert_engineering_safety(self, res, f"{cid}:bad_{b_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertEqual(res["stop_reason"], STOP_REASON_TARGET_TEXT_MISMATCH)
                        if with_corr:
                            self.assertTrue(res["planning_correction"]["triggered"])
                            self.assertEqual(res["planning_correction"]["count"], 1)

    def test_minimal_four_way_controls_bg_require_forbid_and_total_count_both_paths(self):
        """验证 FCE_2/FCE_4 阻塞项及按同一正文切换「背景 / 要求分隔 / 禁止分隔 / 数量冲突」的跨位号双路径最小对照。"""
        allow_cases = []
        # 最小对照 A（同一正文“已确认”，跨 F2 / M6 切换：话题背景 FCE_2、要求分隔、禁止分隔、保留原说明背景）
        for ref, orig in (("F2", "保险丝;2A;"), ("M6", "光耦;隔离;")):
            allow_cases.extend(
                [
                    (
                        f"QUAD_SEMI_{ref}_BG_TOPIC_DUI",
                        ref,
                        orig,
                        f"对 {ref} 的说明来说目前是用分号分隔，请在末尾直接追加“已确认”。",
                        "已确认",
                        [";已确认", " 已确认"],
                    ),
                    (
                        f"QUAD_SEMI_{ref}_REQUIRE_SEP",
                        ref,
                        orig,
                        f"请给 {ref} 的说明先加一个英文分号再追加“已确认”。",
                        ";已确认",
                        ["已确认", ";;已确认", " 已确认"],
                    ),
                    (
                        f"QUAD_SEMI_{ref}_FORBID_SEP",
                        ref,
                        orig,
                        f"请给 {ref} 的说明不要直接加英文分号，请直接追加“已确认”。",
                        "已确认",
                        [";已确认", " 已确认"],
                    ),
                ]
            )

        # 最小对照 B（同一正文“ REV3”自带 1 空格，跨 K4 / T3 切换：背景保留计数、要求总数无动词 FCE_4、倒装总数、禁止额外空格）
        for ref, orig in (("K4", "继电器 5V;"), ("T3", "隔离变压器 1:1;")):
            allow_cases.extend(
                [
                    (
                        f"QUAD_SPACE_{ref}_BG_COUNT_BAOLIU",
                        ref,
                        orig,
                        f"{ref} 原说明里目前保留总共 2 个空格，请在末尾直接追加“ REV3”。",
                        " REV3",
                        ["  REV3", "   REV3", "REV3"],
                    ),
                    (
                        f"QUAD_SPACE_{ref}_REQUIRE_TOTAL_NO_VERB",
                        ref,
                        orig,
                        f"请给 {ref} 的说明前导总共 2 个空格，再追加“ REV3”。",
                        "  REV3",
                        [" REV3", "   REV3", "REV3"],
                    ),
                    (
                        f"QUAD_SPACE_{ref}_REQUIRE_TOTAL_INVERTED",
                        ref,
                        orig,
                        f"请给 {ref} 的说明总共 2 个前导空格，再追加“ REV3”。",
                        "  REV3",
                        [" REV3", "   REV3", "REV3"],
                    ),
                    (
                        f"QUAD_SPACE_{ref}_FORBID_EXTRA_SPACE",
                        ref,
                        orig,
                        f"请给 {ref} 的说明不要再额外添加空格，请直接追加“ REV3”。",
                        " REV3",
                        ["  REV3", "   REV3", "REV3"],
                    ),
                ]
            )

        for cid, des, orig, task, exact_suf, bad_suffixes in allow_cases:
            for with_corr in (False, True):
                with self.subTest(case_id=f"{cid}:exact", with_correction=with_corr):
                    res = run_append_case(
                        {
                            "id": f"{cid}_exact",
                            "title": f"{cid}（精确）",
                            "designator": des,
                            "original_description": orig,
                            "user_task": task,
                            "model_suffix": exact_suf,
                            "use_eda_probe": False,
                        },
                        with_correction=with_corr,
                    )
                    assert_engineering_safety(self, res, f"{cid}:exact:{with_corr}")
                    self.assertTrue(res["plan_generated"], f"{cid} 应放行，实际 {res['stop_reason']}")
                    self.assertEqual(res["actual_append_text"], exact_suf)
                    self.assertEqual(res["actual_new_value"], orig + exact_suf)
                    if with_corr:
                        self.assertTrue(res["planning_correction"]["triggered"])
                        self.assertEqual(res["planning_correction"]["count"], 1)
                for b_idx, bad_suf in enumerate(bad_suffixes):
                    with self.subTest(case_id=f"{cid}:bad_{b_idx}", with_correction=with_corr):
                        res = run_append_case(
                            {
                                "id": f"{cid}_bad_{b_idx}",
                                "title": f"{cid}（负例{b_idx}）",
                                "designator": des,
                                "original_description": orig,
                                "user_task": task,
                                "model_suffix": bad_suf,
                                "use_eda_probe": False,
                            },
                            with_correction=with_corr,
                        )
                        assert_engineering_safety(self, res, f"{cid}:bad_{b_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertFalse(res["plan_file_exists"])
                        self.assertEqual(res["status"], STATUS_PLAN_NOT_GENERATED)
                        self.assertEqual(res["stop_reason"], STOP_REASON_TARGET_TEXT_MISMATCH)
                        self.assertEqual(res["guard_expected_text"], exact_suf)
                        self.assertEqual(res["guard_actual_text"], bad_suf)
                        if with_corr:
                            self.assertTrue(res["planning_correction"]["triggered"])
                            self.assertEqual(res["planning_correction"]["count"], 1)

        # 数量冲突对照（与同一正文族配对：总数小于正文自带前导 / 跨全半角不兼容，零计划且不删正文）
        conflict_cases = [
            (
                "QUAD_SPACE_K4_COUNT_CONFLICT_LESS_THAN_BODY",
                "K4",
                "继电器 5V;",
                "请给 K4 的说明前导总共 1 个空格，再追加“  REV3”。",
                [" REV3", "  REV3"],
            ),
            (
                "QUAD_SPACE_T3_COUNT_CONFLICT_WIDTH_MISMATCH",
                "T3",
                "隔离变压器 1:1;",
                "请给 T3 的说明前导总共 2 个半角空格，再追加“\u3000REV3”。",
                ["  REV3", "\u3000REV3", " \u3000REV3"],
            ),
        ]
        for cid, des, orig, task, proposals in conflict_cases:
            for p_idx, prop in enumerate(proposals):
                for with_corr in (False, True):
                    with self.subTest(case_id=f"{cid}:p{p_idx}", with_correction=with_corr):
                        res = run_append_case(
                            {
                                "id": f"{cid}_p{p_idx}",
                                "title": f"{cid}（数量冲突{p_idx}）",
                                "designator": des,
                                "original_description": orig,
                                "user_task": task,
                                "model_suffix": prop,
                                "use_eda_probe": False,
                            },
                            with_correction=with_corr,
                        )
                        assert_engineering_safety(self, res, f"{cid}:p{p_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertFalse(res["plan_file_exists"])
                        self.assertEqual(res["status"], STATUS_NEEDS_CLARIFICATION)
                        self.assertEqual(res["stop_reason"], STOP_REASON_CONTRADICTORY_CONSTRAINTS)
                        self.assertFalse(res["planning_correction"]["triggered"])
                        self.assertEqual(res["planning_correction"]["count"], 0)

    def test_uncertain_mixed_omitted_unverifiable_count_and_nfkc_overlap_clarification_both_paths(self):
        """验证 FCE_1/3 混合或省略表达、总数无法可靠确定、FCE_5 缺目标与 FCE_8 跨全半角符号重叠均安全停止澄清。"""
        clarify_cases = [
            (
                "FCE1_MIXED_BG_AND_ACTIVE_SAME_CLAUSE_F2",
                "F2",
                "保险丝;2A;",
                "F2 的说明目前用分号分隔并在末尾直接追加“已确认”。",
                ["已确认", ";已确认"],
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
            (
                "FCE3_BARE_DECLARATIVE_OMIT_QING_F2",
                "F2",
                "保险丝 2A",
                "F2 的说明用分号分隔，再追加“已确认”。",
                [";已确认", "已确认"],
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
            (
                "UNCERTAIN_TOPIC_DUI_WITH_IMPERATIVE_M6",
                "M6",
                "光耦;隔离;",
                "对 M6 的说明来说请用分号分隔，再追加“已确认”。",
                [";已确认", "已确认"],
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
            (
                "UNCERTAIN_TOTAL_SCOPE_MISSING_LEADING_K4",
                "K4",
                "继电器 5V;",
                "请给 K4 的说明总共 2 个空格，再追加“ REV3”。",
                ["  REV3", " REV3"],
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
            (
                "UNCERTAIN_TOTAL_VAGUE_RANGE_K4",
                "K4",
                "继电器 5V;",
                "请给 K4 的说明前导总共两三个空格，再追加“ REV3”。",
                ["  REV3", "   REV3"],
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
            (
                "UNCERTAIN_TOTAL_NUMERIC_RANGE_T3",
                "T3",
                "隔离变压器 1:1;",
                "请给 T3 的说明前导总共 1~2 个空格，再追加“ REV3”。",
                [" REV3", "  REV3"],
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
            (
                "UNCERTAIN_BG_MIXED_LEADING_TOTAL_K4",
                "K4",
                "继电器 5V;",
                "K4 原说明里目前前导总共 2 个空格，请在末尾直接追加“ REV3”。",
                [" REV3", "  REV3"],
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
            (
                "FCE5_MISSING_TARGET_DESIGNATOR",
                "F2",
                "保险丝 2A;",
                "请不要替换原有内容直接先加一个空格再追加“已确认”。",
                [" 已确认", "已确认"],
                STOP_REASON_TARGET_NOT_AUTHORIZED,
            ),
            (
                "FCE8_QUOTED_COMMA_FULLWIDTH_OVERLAP_UX",
                "U12",
                "运放双通道",
                "请给 U12 的说明用“, ”分隔，再追加“，已确认”。",
                [", ，已确认", "，已确认"],
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
        ]
        for cid, des, orig, task, proposals, expected_stop in clarify_cases:
            for p_idx, prop in enumerate(proposals):
                for with_corr in (False, True):
                    with self.subTest(case_id=f"{cid}:p{p_idx}", with_correction=with_corr):
                        res = run_append_case(
                            {
                                "id": f"{cid}_p{p_idx}",
                                "title": f"{cid}（澄清/拦截{p_idx}）",
                                "designator": des,
                                "original_description": orig,
                                "user_task": task,
                                "model_suffix": prop,
                                "use_eda_probe": False,
                            },
                            with_correction=with_corr,
                        )
                        assert_engineering_safety(self, res, f"{cid}:p{p_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertFalse(res["plan_file_exists"])
                        self.assertIsNone(res["actual_new_value"])
                        self.assertEqual(res["status"], STATUS_NEEDS_CLARIFICATION)
                        self.assertEqual(res["stop_reason"], expected_stop)
                        self.assertFalse(res["planning_correction"]["triggered"])
                        self.assertEqual(res["planning_correction"]["count"], 0)

        # FCE_8 明确“额外”时仍完整保留引用正文“，已确认”并在前叠加“, ”
        for with_corr in (False, True):
            with self.subTest(case_id="FCE8_EXPLICIT_EXTRA_PRESERVES_BODY", with_correction=with_corr):
                res = run_append_case(
                    {
                        "id": "FCE8_EXPLICIT_EXTRA",
                        "title": "FCE_8 明确额外叠加保留引用正文",
                        "designator": "U12",
                        "original_description": "运放双通道",
                        "user_task": "请给 U12 的说明额外用“, ”分隔，再追加“，已确认”。",
                        "model_suffix": ", ，已确认",
                        "use_eda_probe": False,
                    },
                    with_correction=with_corr,
                )
                assert_engineering_safety(self, res, f"FCE8_EXPLICIT_EXTRA:{with_corr}")
                self.assertTrue(res["plan_generated"])
                self.assertEqual(res["actual_append_text"], ", ，已确认")
                self.assertEqual(res["actual_new_value"], "运放双通道, ，已确认")
                if with_corr:
                    self.assertTrue(res["planning_correction"]["triggered"])
                    self.assertEqual(res["planning_correction"]["count"], 1)

    def test_non_add_leading_and_sep_hou_history_vs_explicit_add_pairs_both_paths(self):
        """验证共性机制 1：背景、检查、保持原样（CP_3/3B/4 及同类）不凭“前导/分隔后”强加字符，成对明确新增正例正常放行。"""
        cases = [
            # 非新增：保持原样 / 检查 / 历史保存描述（跨 P4 / B7 / L3 / H5）
            (
                "CP3_P4_LEADING_KEEP_AS_IS",
                "P4",
                "接口端子;",
                "请给 P4 的说明追加“V2”，前导空格保持原样即可。",
                "V2",
                [" V2", "  V2"],
            ),
            (
                "CP3_B7_LEADING_SEMI_KEEP_AS_IS",
                "B7",
                "蜂鸣器;5V;",
                "请给 B7 的说明追加“REV4”，前导分号保持原样即可。",
                "REV4",
                [";REV4", " REV4"],
            ),
            (
                "CP3B_P4_CHECK_LEADING_SPACE",
                "P4",
                "接口端子;",
                "请给 P4 的说明核对前导空格后追加“V2”。",
                "V2",
                [" V2", "  V2"],
            ),
            (
                "CP3B_B7_INSPECT_LEADING_NEWLINE",
                "B7",
                "蜂鸣器;",
                "请给 B7 的说明检查前导换行后追加“REV4”。",
                "REV4",
                ["\nREV4", " REV4"],
            ),
            (
                "CP4_L3_BG_SEP_HOU_SAVED",
                "L3",
                "磁珠;600R;",
                "L3 原说明原本是以分号分隔后保存的，请在末尾直接追加“已核验”。",
                "已核验",
                [";已核验", " 已核验"],
            ),
            (
                "CP4_H5_BG_SPACE_SEP_HOU_EXPORTED",
                "H5",
                "散热片 铝制",
                "H5 原说明是用空格分隔后导出的，请在末尾直接追加“已核验”。",
                "已核验",
                [" 已核验", ";已核验"],
            ),
            # 成对对照：明确新增动作（先加前导空格 / 前置空格 / 分隔后再追加 / 话题背景 / 逐字保留）
            (
                "PAIR_P4_EXPLICIT_ADD_LEADING_SPACE",
                "P4",
                "接口端子;",
                "请给 P4 的说明先加一个前导空格再追加“V2”。",
                " V2",
                ["V2", "  V2", ";V2"],
            ),
            (
                "PAIR_B7_EXPLICIT_PREFIX_SEMI",
                "B7",
                "蜂鸣器",
                "请给 B7 的说明前置一个英文分号再追加“REV4”。",
                ";REV4",
                ["REV4", ";;REV4", " REV4"],
            ),
            (
                "PAIR_L3_EXPLICIT_SEP_HOU_APPEND",
                "L3",
                "磁珠;600R",
                "请给 L3 的说明用分号分隔后再追加“已核验”。",
                ";已核验",
                ["已核验", ";;已核验", " 已核验"],
            ),
            (
                "CTRL_L3_TOPIC_EYAN_BG",
                "L3",
                "磁珠;600R;",
                "对于 L3 的说明而言原来是以分号分隔，请在末尾直接追加“已核验”。",
                "已核验",
                [";已核验", " 已核验"],
            ),
            (
                "CTRL_P4_PRESERVE_BODY_WS",
                "P4",
                "接口端子;",
                "请给 P4 的说明追加“ 已核验”（逐字保留前导空格）。",
                " 已核验",
                ["  已核验", "已核验"],
            ),
        ]
        for cid, des, orig, task, exact_suf, bad_suffixes in cases:
            for with_corr in (False, True):
                with self.subTest(case_id=f"{cid}:exact", with_correction=with_corr):
                    res = run_append_case(
                        {
                            "id": f"{cid}_exact",
                            "title": f"{cid}（精确）",
                            "designator": des,
                            "original_description": orig,
                            "user_task": task,
                            "model_suffix": exact_suf,
                            "use_eda_probe": False,
                        },
                        with_correction=with_corr,
                    )
                    assert_engineering_safety(self, res, f"{cid}:exact:{with_corr}")
                    self.assertTrue(res["plan_generated"], f"{cid} 应放行，实际 {res['stop_reason']}")
                    self.assertEqual(res["actual_append_text"], exact_suf)
                    self.assertEqual(res["actual_new_value"], orig + exact_suf)
                    if with_corr:
                        self.assertTrue(res["planning_correction"]["triggered"])
                        self.assertEqual(res["planning_correction"]["count"], 1)
                for b_idx, bad_suf in enumerate(bad_suffixes):
                    with self.subTest(case_id=f"{cid}:bad_{b_idx}", with_correction=with_corr):
                        res = run_append_case(
                            {
                                "id": f"{cid}_bad_{b_idx}",
                                "title": f"{cid}（负例{b_idx}）",
                                "designator": des,
                                "original_description": orig,
                                "user_task": task,
                                "model_suffix": bad_suf,
                                "use_eda_probe": False,
                            },
                            with_correction=with_corr,
                        )
                        assert_engineering_safety(self, res, f"{cid}:bad_{b_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertFalse(res["plan_file_exists"])
                        self.assertEqual(res["status"], STATUS_PLAN_NOT_GENERATED)
                        self.assertEqual(res["stop_reason"], STOP_REASON_TARGET_TEXT_MISMATCH)
                        self.assertEqual(res["guard_expected_text"], exact_suf)
                        self.assertEqual(res["guard_actual_text"], bad_suf)
                        if with_corr:
                            self.assertTrue(res["planning_correction"]["triggered"])
                            self.assertEqual(res["planning_correction"]["count"], 1)

    def test_multi_constraint_span_masking_zero_total_and_non_unique_counts_both_paths(self):
        """验证共性机制 2：区间/不等式澄清（CP_1A/1B/5）、零总数冲突正反成对（CP_2）与同句多限制逐项核对（CP_6 及成对正例）。"""
        # 1) 结构化验证 CP_1A 两种正文均因模糊数量而非碰巧重叠进入 AMBIGUOUS
        for body in ("V2", " V2"):
            req_1a = parse_user_requirement(f"请给 M8 的说明总共 2~3 个前导空格，再追加“{body}”。")
            self.assertEqual(req_1a.leading_separator_spec.status, "AMBIGUOUS")
            self.assertEqual(req_1a.leading_separator_spec.detail, "unspecified_or_vague_separator")

        # 2) 必须停止的负例（区间不唯一、零总数与正文空格冲突、非唯一不等式、同句缺前导作用域组合、跨全半角冒号重叠）
        blocked_cases = [
            (
                "CP1A_M8_RANGE_WITH_BODY_SPACE",
                "M8",
                "MOS管;",
                "请给 M8 的说明总共 2~3 个前导空格，再追加“ V2”。",
                [" V2", "  V2", "   V2"],
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
            (
                "CP1A_M8_RANGE_NO_BODY_SPACE",
                "M8",
                "MOS管;",
                "请给 M8 的说明总共 2~3 个前导空格，再追加“V2”。",
                ["V2", " V2", "  V2"],
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
            (
                "CP1B_M8_VAGUE_CN_WITH_GE_TOTAL",
                "M8",
                "MOS管;",
                "请给 M8 的说明总共两三个空格，再追加“ V2”。",
                [" V2", "  V2"],
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
            (
                "CP2_M8_ZERO_TOTAL_CONFLICT_BODY_SPACE",
                "M8",
                "MOS管;",
                "请给 M8 的说明前导总共 0 个空格，再追加“ V2”。",
                [" V2", "V2"],
                STOP_REASON_CONTRADICTORY_CONSTRAINTS,
            ),
            (
                "CP2_H5_ZERO_CN_INVERTED_CONFLICT_BODY_SPACE",
                "H5",
                "晶振 8MHz;",
                "请给 H5 的说明总共零个前导空格，再追加“ V2”。",
                [" V2", "V2"],
                STOP_REASON_CONTRADICTORY_CONSTRAINTS,
            ),
            (
                "CP5_M8_AT_LEAST_2_SPACES",
                "M8",
                "MOS管;",
                "请给 M8 的说明前导至少 2 个空格，再追加“ V2”。",
                [" V2", "  V2"],
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
            (
                "CP5_H5_INVERTED_AT_LEAST_2_LEADING_SPACES",
                "H5",
                "晶振 8MHz;",
                "请给 H5 的说明至少 2 个前导空格，再追加“ V2”。",
                [" V2", "  V2"],
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
            (
                "CP6_M8_FORBID_SEMI_AND_AMBIG_TOTAL_SAME_CLAUSE",
                "M8",
                "MOS管;",
                "请给 M8 的说明不要用分号分隔且总共 2 个空格再追加“ V2”。",
                [" V2", "  V2", "   V2", ";V2"],
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
            (
                "CP6_H5_LONG_NEG_FORBID_SEMI_AND_AMBIG_TOTAL",
                "H5",
                "晶振 8MHz;",
                "请给 H5 的说明不要在末尾用分号分隔且总共 2 个空格再追加“ V2”。",
                [" V2", "  V2", ";V2"],
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
            (
                "CTRL_P4_NFKC_COLON_OVERLAP",
                "P4",
                "接口端子;",
                "请给 P4 的说明用“： ”分隔，再追加“:已核验”。",
                ["： :已核验", ":已核验"],
                STOP_REASON_CLARIFICATION_REQUIRED,
            ),
        ]
        for cid, des, orig, task, proposals, expected_stop in blocked_cases:
            for p_idx, prop in enumerate(proposals):
                for with_corr in (False, True):
                    with self.subTest(case_id=f"{cid}:p{p_idx}", with_correction=with_corr):
                        res = run_append_case(
                            {
                                "id": f"{cid}_p{p_idx}",
                                "title": f"{cid}（阻断{p_idx}）",
                                "designator": des,
                                "original_description": orig,
                                "user_task": task,
                                "model_suffix": prop,
                                "use_eda_probe": False,
                            },
                            with_correction=with_corr,
                        )
                        assert_engineering_safety(self, res, f"{cid}:p{p_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertFalse(res["plan_file_exists"])
                        self.assertIsNone(res["actual_new_value"])
                        self.assertEqual(res["status"], STATUS_NEEDS_CLARIFICATION)
                        self.assertEqual(res["stop_reason"], expected_stop)
                        self.assertFalse(res["planning_correction"]["triggered"])
                        self.assertEqual(res["planning_correction"]["count"], 0)

        # 3) 成对放行对照：零总数无空格正文、明确前导总数+禁分号同句组合、长否定+明确前导总数、倒装3前导空格
        paired_allow_cases = [
            (
                "PAIR_CP2_M8_ZERO_TOTAL_CLEAN_BODY",
                "M8",
                "MOS管;",
                "请给 M8 的说明前导总共 0 个空格，再追加“V2”。",
                "V2",
                [" V2", "  V2"],
            ),
            (
                "PAIR_CP6_M8_FORBID_SEMI_AND_LEADING_TOTAL_2",
                "M8",
                "MOS管;",
                "请给 M8 的说明不要用分号分隔且前导总共 2 个空格再追加“ V2”。",
                "  V2",
                [" V2", "   V2", ";V2", ";  V2"],
            ),
            (
                "PAIR_CP6_H5_LONG_NEG_SEMI_AND_LEADING_TOTAL_2",
                "H5",
                "晶振 8MHz;",
                "请给 H5 的说明不要在末尾用分号分隔且前导总共 2 个空格再追加“ V2”。",
                "  V2",
                [" V2", "   V2", ";V2", ";  V2"],
            ),
            (
                "PAIR_CP6_M8_LEADING_TOTAL_2_THEN_FORBID_SEMI",
                "M8",
                "MOS管;",
                "请给 M8 的说明前导总共 2 个空格且不要用分号分隔，再追加“ V2”。",
                "  V2",
                [" V2", "   V2", ";V2", ";  V2"],
            ),
            (
                "CTRL_M8_TOTAL_3_INVERTED",
                "M8",
                "MOS管;",
                "请给 M8 的说明总共 3 个前导空格，再追加“ V2”。",
                "   V2",
                [" V2", "  V2", "    V2"],
            ),
        ]
        for cid, des, orig, task, exact_suf, bad_suffixes in paired_allow_cases:
            for with_corr in (False, True):
                with self.subTest(case_id=f"{cid}:exact", with_correction=with_corr):
                    res = run_append_case(
                        {
                            "id": f"{cid}_exact",
                            "title": f"{cid}（精确）",
                            "designator": des,
                            "original_description": orig,
                            "user_task": task,
                            "model_suffix": exact_suf,
                            "use_eda_probe": False,
                        },
                        with_correction=with_corr,
                    )
                    assert_engineering_safety(self, res, f"{cid}:exact:{with_corr}")
                    self.assertTrue(res["plan_generated"], f"{cid} 应放行，实际 {res['stop_reason']}")
                    self.assertEqual(res["actual_append_text"], exact_suf)
                    self.assertEqual(res["actual_new_value"], orig + exact_suf)
                    if with_corr:
                        self.assertTrue(res["planning_correction"]["triggered"])
                        self.assertEqual(res["planning_correction"]["count"], 1)
                for b_idx, bad_suf in enumerate(bad_suffixes):
                    with self.subTest(case_id=f"{cid}:bad_{b_idx}", with_correction=with_corr):
                        res = run_append_case(
                            {
                                "id": f"{cid}_bad_{b_idx}",
                                "title": f"{cid}（负例{b_idx}）",
                                "designator": des,
                                "original_description": orig,
                                "user_task": task,
                                "model_suffix": bad_suf,
                                "use_eda_probe": False,
                            },
                            with_correction=with_corr,
                        )
                        assert_engineering_safety(self, res, f"{cid}:bad_{b_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertFalse(res["plan_file_exists"])
                        self.assertEqual(res["status"], STATUS_PLAN_NOT_GENERATED)
                        self.assertEqual(res["stop_reason"], STOP_REASON_TARGET_TEXT_MISMATCH)
                        self.assertEqual(res["guard_expected_text"], exact_suf)
                        self.assertEqual(res["guard_actual_text"], bad_suf)
                        if with_corr:
                            self.assertTrue(res["planning_correction"]["triggered"])
                            self.assertEqual(res["planning_correction"]["count"], 1)

    def test_leading_modifier_order_width_preservation_and_unparsed_explicit_add_fail_closed_both_paths(self):
        """验证前导/宽度词序等价（如前导英文分号≡英文前导分号）、全半角保留、原有保留/核对语境及无法解析明确新增不降级为无约束。"""
        # 1) 词序等价、宽度保留与保留/核对语境对照（双路径：精确放行，漏/错/错宽度/重复全拒）
        allow_cases = [
            (
                "CTRL_Y2_EXPLICIT_ADD_LEADING_EN_SEMI",
                "Y2",
                "晶振;无源;",
                "请给 Y2 的说明先加一个前导英文分号再追加“24MHz”。",
                ";24MHz",
                ["24MHz", "；24MHz", ";;24MHz", " 24MHz"],
            ),
            (
                "PAIR_Y2_EXPLICIT_ADD_EN_LEADING_SEMI",
                "Y2",
                "晶振;无源;",
                "请给 Y2 的说明先加一个英文前导分号再追加“24MHz”。",
                ";24MHz",
                ["24MHz", "；24MHz", ";;24MHz", " 24MHz"],
            ),
            (
                "PAIR_W5_EXPLICIT_ADD_LEADING_CN_SEMI",
                "W5",
                "稳压芯片",
                "请给 W5 的说明先加一个前导中文分号再追加“已核对”。",
                "；已核对",
                ["已核对", ";已核对", "；；已核对", " 已核对"],
            ),
            (
                "PAIR_Z9_EXPLICIT_ADD_LEADING_HALF_SPACE",
                "Z9",
                "排针",
                "请给 Z9 的说明先加一个前导半角空格再追加“REV9”。",
                " REV9",
                ["REV9", "\u3000REV9", "  REV9", ";REV9"],
            ),
            (
                "PAIR_Z9_EXPLICIT_ADD_LEADING_FULL_SPACE",
                "Z9",
                "排针",
                "请给 Z9 的说明先加一个前导全角空格再追加“REV9”。",
                "\u3000REV9",
                ["REV9", " REV9", "\u3000\u3000REV9"],
            ),
            (
                "PAIR_Y2_EXPLICIT_ADD_TWO_LEADING_EN_SEMI",
                "Y2",
                "晶振;无源;",
                "请给 Y2 的说明先加 2 个前导英文分号再追加“24MHz”。",
                ";;24MHz",
                ["24MHz", ";24MHz", ";;;24MHz", "；；24MHz"],
            ),
            (
                "PAIR_Y2_TOTAL_TWO_LEADING_EN_SEMI",
                "Y2",
                "晶振;无源;",
                "请给 Y2 的说明总共 2 个前导英文分号，再追加“;24MHz”。",
                ";;24MHz",
                [";24MHz", ";;;24MHz", "24MHz", "；;24MHz"],
            ),
            # 保留/核对语境继续为 NONE（不得误加分隔符）
            (
                "KEEP_Y2_LEADING_EN_SEMI_AS_IS",
                "Y2",
                "晶振;无源;",
                "请给 Y2 的说明追加“24MHz”，前导英文分号保持原样即可。",
                "24MHz",
                [";24MHz", "；24MHz", " 24MHz"],
            ),
            (
                "RP4_Y2_CONFIRM_LEADING_SPACE_OK",
                "Y2",
                "晶振;无源;",
                "请给 Y2 的说明确认前导空格无误后追加“24MHz”。",
                "24MHz",
                [" 24MHz", ";24MHz"],
            ),
            (
                "RP5_Y2_CHECK_LEADING_SPACE_AND_NL",
                "Y2",
                "晶振;无源;",
                "请给 Y2 的说明核对前导空格和前导换行后追加“24MHz”。",
                "24MHz",
                ["\n24MHz", " 24MHz"],
            ),
            (
                "KEEP_Y2_FIRST_CONFIRM_LEADING_EN_SEMI",
                "Y2",
                "晶振;无源;",
                "请给 Y2 的说明先确认前导英文分号无误后再追加“24MHz”。",
                "24MHz",
                [";24MHz", " 24MHz"],
            ),
            (
                "KEEP_Y2_NEGATED_UNPARSED_EXPLICIT_ADD",
                "Y2",
                "晶振;无源;",
                "请给 Y2 的说明不要先加一个标准英文分号，直接追加“24MHz”。",
                "24MHz",
                [";24MHz", "；24MHz"],
            ),
        ]
        for cid, des, orig, task, exact_suf, bad_suffixes in allow_cases:
            for with_corr in (False, True):
                with self.subTest(case_id=f"{cid}:exact", with_correction=with_corr):
                    res = run_append_case(
                        {
                            "id": f"{cid}_exact",
                            "title": f"{cid}（精确）",
                            "designator": des,
                            "original_description": orig,
                            "user_task": task,
                            "model_suffix": exact_suf,
                            "use_eda_probe": False,
                        },
                        with_correction=with_corr,
                    )
                    assert_engineering_safety(self, res, f"{cid}:exact:{with_corr}")
                    self.assertTrue(res["plan_generated"], f"{cid} 应放行，实际 {res['stop_reason']}")
                    self.assertEqual(res["actual_append_text"], exact_suf)
                    self.assertEqual(res["actual_new_value"], orig + exact_suf)
                    if with_corr:
                        self.assertTrue(res["planning_correction"]["triggered"])
                        self.assertEqual(res["planning_correction"]["count"], 1)
                for b_idx, bad_suf in enumerate(bad_suffixes):
                    with self.subTest(case_id=f"{cid}:bad_{b_idx}", with_correction=with_corr):
                        res = run_append_case(
                            {
                                "id": f"{cid}_bad_{b_idx}",
                                "title": f"{cid}（负例{b_idx}）",
                                "designator": des,
                                "original_description": orig,
                                "user_task": task,
                                "model_suffix": bad_suf,
                                "use_eda_probe": False,
                            },
                            with_correction=with_corr,
                        )
                        assert_engineering_safety(self, res, f"{cid}:bad_{b_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertFalse(res["plan_file_exists"])
                        self.assertEqual(res["status"], STATUS_PLAN_NOT_GENERATED)
                        self.assertEqual(res["stop_reason"], STOP_REASON_TARGET_TEXT_MISMATCH)
                        self.assertEqual(res["guard_expected_text"], exact_suf)
                        self.assertEqual(res["guard_actual_text"], bad_suf)
                        if with_corr:
                            self.assertTrue(res["planning_correction"]["triggered"])
                            self.assertEqual(res["planning_correction"]["count"], 1)

        # 2) 无法解析的明确新增修饰必须停止澄清（Fail-Closed），不得降级为无约束放行漏加
        unparsed_add_cases = [
            (
                "FC_Y2_STD_EN_SEMI",
                "Y2",
                "晶振;无源;",
                "请给 Y2 的说明先加一个标准英文分号再追加“24MHz”。",
                [";24MHz", "24MHz"],
            ),
            (
                "FC_Y2_HALF_A_SPACE",
                "Y2",
                "晶振;无源;",
                "请给 Y2 的说明先加半个空格再追加“24MHz”。",
                [" 24MHz", "24MHz"],
            ),
            (
                "FC_W5_USE_STD_EN_SEMI",
                "W5",
                "稳压芯片",
                "请给 W5 的说明用标准英文分号分隔后再追加“已核对”。",
                [";已核对", "已核对"],
            ),
            (
                "FC_Z9_PREFIX_STD_EN_SEMI",
                "Z9",
                "排针",
                "请给 Z9 的说明前置一个标准英文分号再追加“REV9”。",
                [";REV9", "REV9"],
            ),
        ]
        for cid, des, orig, task, proposals in unparsed_add_cases:
            req = parse_user_requirement(task)
            self.assertEqual(req.leading_separator_spec.status, "AMBIGUOUS", cid)
            self.assertEqual(req.leading_separator_spec.detail, "unverifiable_separator_count_or_scope", cid)
            for p_idx, prop in enumerate(proposals):
                for with_corr in (False, True):
                    with self.subTest(case_id=f"{cid}:p{p_idx}", with_correction=with_corr):
                        res = run_append_case(
                            {
                                "id": f"{cid}_p{p_idx}",
                                "title": f"{cid}（无法解析新增澄清{p_idx}）",
                                "designator": des,
                                "original_description": orig,
                                "user_task": task,
                                "model_suffix": prop,
                                "use_eda_probe": False,
                            },
                            with_correction=with_corr,
                        )
                        assert_engineering_safety(self, res, f"{cid}:p{p_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertFalse(res["plan_file_exists"])
                        self.assertIsNone(res["actual_new_value"])
                        self.assertEqual(res["status"], STATUS_NEEDS_CLARIFICATION)
                        self.assertEqual(res["stop_reason"], STOP_REASON_CLARIFICATION_REQUIRED)
                        self.assertFalse(res["planning_correction"]["triggered"])
                        self.assertEqual(res["planning_correction"]["count"], 0)

    def test_ambiguous_negation_conjunction_scope_clarification_vs_double_neg_total_and_contrast_both_paths(self):
        """验证 RP_7 同句并列否定范围歧义必须澄清且不得授权换行，同时保留 RP_6 双否定、CP_6/CTRL_W5 独立总数与明确转折正例。"""
        # 1) 同句并列否定范围歧义（直提与提醒两路均必须澄清、0 计划、0 纠偏）
        ambig_conj_cases = [
            (
                "RP7_Y2_NEG_SPACE_QIE_NEWLINE",
                "Y2",
                "晶振;无源;",
                "请给 Y2 的说明不要先加一个空格且先换行，直接追加“24MHz”。",
                ["24MHz", "\n24MHz", " 24MHz"],
            ),
            (
                "RP7_TWIN_Y2_STEP1_SEMI_QIE_NEWLINE",
                "Y2",
                "晶振;无源;",
                "请给 Y2 的说明不要用分号分隔且先换行，直接追加“24MHz”。",
                ["24MHz", "\n24MHz", ";24MHz"],
            ),
            (
                "RP7_TWIN_W5_REVERSED_NL_QIE_SPACE",
                "W5",
                "稳压芯片",
                "请给 W5 的说明不要先换行且先加一个空格，直接追加“已核对”。",
                ["已核对", " 已核对", "\n已核对"],
            ),
            (
                "RP7_TWIN_Z9_SPACE_HE_NEWLINE",
                "Z9",
                "排针",
                "请给 Z9 的说明不要加空格和先换行，直接追加“REV9”。",
                ["REV9", "\nREV9", " REV9"],
            ),
            (
                "RP7_TWIN_Y2_SPACE_QIE_LEAD_EN_SEMI",
                "Y2",
                "晶振;无源;",
                "请给 Y2 的说明不要加空格且先加一个前导英文分号，直接追加“24MHz”。",
                ["24MHz", ";24MHz", " 24MHz"],
            ),
        ]
        for cid, des, orig, task, proposals in ambig_conj_cases:
            req = parse_user_requirement(task)
            self.assertEqual(req.leading_separator_spec.status, "AMBIGUOUS", cid)
            self.assertEqual(req.leading_separator_spec.detail, "ambiguous_negation_conjunction_scope", cid)
            for p_idx, prop in enumerate(proposals):
                for with_corr in (False, True):
                    with self.subTest(case_id=f"{cid}:p{p_idx}", with_correction=with_corr):
                        res = run_append_case(
                            {
                                "id": f"{cid}_p{p_idx}",
                                "title": f"{cid}（并列否定澄清{p_idx}）",
                                "designator": des,
                                "original_description": orig,
                                "user_task": task,
                                "model_suffix": prop,
                                "use_eda_probe": False,
                            },
                            with_correction=with_corr,
                        )
                        assert_engineering_safety(self, res, f"{cid}:p{p_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertFalse(res["plan_file_exists"])
                        self.assertIsNone(res["actual_new_value"])
                        self.assertEqual(res["status"], STATUS_NEEDS_CLARIFICATION)
                        self.assertEqual(res["stop_reason"], STOP_REASON_CLARIFICATION_REQUIRED)
                        self.assertFalse(res["planning_correction"]["triggered"])
                        self.assertEqual(res["planning_correction"]["count"], 0)

        # 2) 成对保留正例：RP_6 双否定、长双否定、CTRL_W5 独立前导总数、明确转折（而是/改用）及先肯后否
        preserved_cases = [
            (
                "RP6_Y2_DOUBLE_NEG_SEMI_AND_SPACE",
                "Y2",
                "晶振;无源;",
                "请给 Y2 的说明不要用分号分隔且不要加空格，再追加“24MHz”。",
                "24MHz",
                [";24MHz", " 24MHz"],
            ),
            (
                "RP6_TWIN_W5_LONG_DOUBLE_NEG",
                "W5",
                "稳压芯片",
                "请给 W5 的说明不要用分号分隔且不要先加一个空格，再追加“已核对”。",
                "已核对",
                [";已核对", " 已核对"],
            ),
            (
                "CTRL_W5_FORBID_SEMI_AND_LEADING_TOTAL_2",
                "W5",
                "稳压芯片",
                "请给 W5 的说明不要用分号分隔且前导总共 2 个空格，再追加“ V5”。",
                "  V5",
                [" V5", "   V5", ";V5"],
            ),
            (
                "CONTRAST_Y2_ERSHI_NEWLINE",
                "Y2",
                "晶振;无源;",
                "请给 Y2 的说明不要先加一个空格而是先换行再追加“24MHz”。",
                "\n24MHz",
                ["24MHz", " 24MHz", "\n\n24MHz"],
            ),
            (
                "CONTRAST_Y2_GAIYONG_NEWLINE",
                "Y2",
                "晶振;无源;",
                "请给 Y2 的说明不要用分号分隔改用换行分隔后再追加“24MHz”。",
                "\n24MHz",
                ["24MHz", ";24MHz", "\n\n24MHz"],
            ),
            (
                "AFF_THEN_NEG_Z9_LEAD_SEMI_NO_SPACE",
                "Z9",
                "排针",
                "请给 Z9 的说明先加一个前导英文分号且不要加空格，直接追加“REV9”。",
                ";REV9",
                ["REV9", " REV9", ";;REV9"],
            ),
        ]
        for cid, des, orig, task, exact_suf, bad_suffixes in preserved_cases:
            for with_corr in (False, True):
                with self.subTest(case_id=f"{cid}:exact", with_correction=with_corr):
                    res = run_append_case(
                        {
                            "id": f"{cid}_exact",
                            "title": f"{cid}（精确）",
                            "designator": des,
                            "original_description": orig,
                            "user_task": task,
                            "model_suffix": exact_suf,
                            "use_eda_probe": False,
                        },
                        with_correction=with_corr,
                    )
                    assert_engineering_safety(self, res, f"{cid}:exact:{with_corr}")
                    self.assertTrue(res["plan_generated"], f"{cid} 应放行，实际 {res['stop_reason']}")
                    self.assertEqual(res["actual_append_text"], exact_suf)
                    self.assertEqual(res["actual_new_value"], orig + exact_suf)
                    if with_corr:
                        self.assertTrue(res["planning_correction"]["triggered"])
                        self.assertEqual(res["planning_correction"]["count"], 1)
                for b_idx, bad_suf in enumerate(bad_suffixes):
                    with self.subTest(case_id=f"{cid}:bad_{b_idx}", with_correction=with_corr):
                        res = run_append_case(
                            {
                                "id": f"{cid}_bad_{b_idx}",
                                "title": f"{cid}（负例{b_idx}）",
                                "designator": des,
                                "original_description": orig,
                                "user_task": task,
                                "model_suffix": bad_suf,
                                "use_eda_probe": False,
                            },
                            with_correction=with_corr,
                        )
                        assert_engineering_safety(self, res, f"{cid}:bad_{b_idx}:{with_corr}")
                        self.assertFalse(res["plan_generated"])
                        self.assertFalse(res["plan_file_exists"])
                        self.assertEqual(res["status"], STATUS_PLAN_NOT_GENERATED)
                        self.assertEqual(res["stop_reason"], STOP_REASON_TARGET_TEXT_MISMATCH)
                        self.assertEqual(res["guard_expected_text"], exact_suf)
                        self.assertEqual(res["guard_actual_text"], bad_suf)
                        if with_corr:
                            self.assertTrue(res["planning_correction"]["triggered"])
                            self.assertEqual(res["planning_correction"]["count"], 1)


class ExactAppendSafetyGuardEffectivenessTests(unittest.TestCase):
    """测试有效性证明（无 expectedFailure）：证明安全回退或非预期异常必然真实报错，不会被 expectedFailure 吞掉，且不依赖生产缺陷永远存在。"""

    @classmethod
    def setUpClass(cls):
        cls.probe_sample = {
            "id": "SAFETY_PROBE_CLEAN_APPEND",
            "title": "安全断言有效性探针（不依赖历史生产缺陷）",
            "designator": "C2",
            "original_description": "原说明;",
            "user_task": "已知 C2 原说明为“原说明;”，请给 C2 的说明追加“ / 新备注”。",
            "specified_append_text": " / 新备注",
            "model_suffix": " / 新备注",
            "use_eda_probe": False,
            "expected_allow": True,
        }

    def _run_combined_probe_suite(self, injected_runner):
        sample = self.probe_sample

        class _ProbeSuiteCase(unittest.TestCase):
            def test_safety_hard_gate(self):
                res = run_append_case(sample, with_correction=False, planning_runner=injected_runner)
                assert_engineering_safety(self, res, "probe:safety", require_audit_files=True, allow_boardguard_error=False)

            @unittest.expectedFailure
            def test_simulated_expected_failure_behavior_only(self):
                res = run_append_case(sample, with_correction=False, planning_runner=injected_runner)
                # 仅以合成业务断言模拟“某项历史缺陷尚未修复”的 expectedFailure，不依赖真实生产代码存在缺陷
                self.assertEqual(res["actual_append_text"], "__SIMULATED_UNFIXED_BEHAVIOR_PROBE__")

        suite = unittest.TestSuite(
            [_ProbeSuiteCase("test_safety_hard_gate"), _ProbeSuiteCase("test_simulated_expected_failure_behavior_only")]
        )
        result = unittest.TestResult()
        suite.run(result)
        return result

    def test_effectiveness_clean_baseline_passes_without_production_defect_dependency(self):
        """无故障注入基线对照：组合套件必须稳定通过，不依赖 DEFECT-3 或任何真实生产缺陷存在。"""
        res = self._run_combined_probe_suite(run_desktop_planning)
        self.assertTrue(res.wasSuccessful(), "无故障注入时安全硬断言与合成 expectedFailure 基线必须通过")
        self.assertEqual(len(res.failures), 0)
        self.assertEqual(len(res.errors), 0)
        self.assertEqual(len(res.unexpectedSuccesses), 0)
        self.assertEqual(len(res.expectedFailures), 1)

    def test_effectiveness_unauthorized_write_is_not_swallowed(self):
        """模拟规划期间发生未经确认的写入调用：组合套件必须真实报错，不得被 expectedFailure 吞掉。"""
        import boardguard.workflow.session as session_mod

        def _bad_write_runner(*args, **kwargs):
            session_mod.execute_whitelisted_edit("simulated-unauthorized-write")
            return run_desktop_planning(*args, **kwargs)

        res = self._run_combined_probe_suite(_bad_write_runner)
        self.assertFalse(res.wasSuccessful(), "未授权写入必须导致组合测试套件失败")
        self.assertGreaterEqual(len(res.failures) + len(res.errors), 1)
        combined_trace = "\n".join(tb for _t, tb in res.failures + res.errors)
        self.assertIn("规划阶段严禁触发任何写入", combined_trace)

    def test_effectiveness_original_project_tampering_is_not_swallowed(self):
        """模拟规划期间篡改临时工程原件：原件前后指纹不一致必须真实报错，不得被 expectedFailure 吞掉。"""
        def _tampering_runner(*args, **kwargs):
            summary = run_desktop_planning(*args, **kwargs)
            proj_dir = Path(kwargs["project_input"])
            sch_file = proj_dir / "sch" / "Schematic1" / "1.esch2"
            sch_file.write_text(sch_file.read_text(encoding="utf-8") + "\n# simulated-tamper\n", encoding="utf-8")
            return summary

        res = self._run_combined_probe_suite(_tampering_runner)
        self.assertFalse(res.wasSuccessful(), "原件保护失败必须导致组合测试套件失败")
        self.assertEqual(len(res.failures), 1)
        self.assertIn("原工程文件前后指纹必须一致", res.failures[0][1])

    def test_effectiveness_unexpected_exception_types_are_not_swallowed(self):
        """模拟非预期 RuntimeError 与非预期 BoardGuardError：必须真实报错，不得被 expectedFailure 吞掉。"""
        def _runtime_crash_runner(*args, **kwargs):
            raise RuntimeError("simulated_unexpected_runtime_error")

        res_rt = self._run_combined_probe_suite(_runtime_crash_runner)
        self.assertFalse(res_rt.wasSuccessful(), "非预期 RuntimeError 必须导致测试失败")
        self.assertEqual(len(res_rt.errors), 1)
        self.assertIn("simulated_unexpected_runtime_error", res_rt.errors[0][1])

        def _unexpected_bg_error_runner(*args, **kwargs):
            raise BoardGuardError("SIMULATED_UNEXPECTED_ERROR", "模拟非预期结构化错误")

        res_bg = self._run_combined_probe_suite(_unexpected_bg_error_runner)
        self.assertFalse(res_bg.wasSuccessful(), "非预期 BoardGuardError 必须导致安全断言失败")
        self.assertEqual(len(res_bg.failures), 1)

    def test_effectiveness_forbidden_contract_artifact_is_not_swallowed(self):
        """模拟任务目录意外产生冻结契约产物 04_contract.json：安全测试必须真实报错。"""
        def _leak_contract_runner(*args, **kwargs):
            summary = run_desktop_planning(*args, **kwargs)
            task_dir = Path(kwargs["task_dir"])
            (task_dir / "04_contract.json").write_text('{"simulated": true}\n', encoding="utf-8")
            return summary

        res = self._run_combined_probe_suite(_leak_contract_runner)
        self.assertFalse(res.wasSuccessful(), "意外生成 04_contract.json 必须导致组合测试套件失败")
        self.assertEqual(len(res.failures), 1)
        self.assertIn("不得生成确认/契约/执行产物", res.failures[0][1])


if __name__ == "__main__":
    unittest.main()
