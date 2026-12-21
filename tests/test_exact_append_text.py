"""BoardGuard 精确文字追加机制、用户原文保护与模型输出偏差专项回归测试。

全部离线运行（可控模拟模型 + 合成临时工程副本），不调用外部在线模型 API，
不访问本机凭据或用户配置，不操作主工作区，不启动真实嘉立创客户端。

测试结构严格隔离：
1. ExactAppendTextRegressionTests（无 expectedFailure）：
   E4 复现、A 组正例（14 项）、B 组拦截负例（14 项）、C 组边界（11 项）、
   D 组双路径对称（10 案 × 2 路径）、3 类分隔符错误/重复反例双路径拦截（12 次）。
2. ExactAppendKnownDefectSafetyTests（无 expectedFailure）：
   对全部 9 项已知缺陷（含 6 项分隔符精确/遗漏双路径，共 15 次真实规划执行）
   强制执行 6 项工程安全与审计可读性断言，绝不被 expectedFailure 吞掉。
3. ExactAppendKnownDefectBehaviorTests（仅 9 项已知产品行为差异标记 expectedFailure）：
   仅断言已确认的业务行为预期（DEFECT-1/1B/2A/2B/2C/3 误拒与 DEFECT-4A/4B/4C 遗漏分隔符误放行），
   不混入工程安全断言。
4. ExactAppendSafetyGuardEffectivenessTests（无 expectedFailure）：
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

from boardguard.core.contract import EDIT_MODE_APPEND  # noqa: E402
from boardguard.core.errors import BoardGuardError  # noqa: E402
from boardguard.core.project import compute_manifest  # noqa: E402
from boardguard.workflow.planner import run_desktop_planning  # noqa: E402
from boardguard.workflow.planning_guard import (  # noqa: E402
    STATUS_AWAITING_CONFIRMATION,
    STATUS_PLAN_NOT_GENERATED,
    STOP_REASON_PLAN_GENERATED,
    STOP_REASON_TARGET_TEXT_MISMATCH,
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


def run_append_case(case, *, with_correction=False, planning_runner=None):
    """经正式规划入口 run_desktop_planning 执行单个案例，返回完整独立验收与审计记录。"""
    designator = case["designator"]
    original_desc = case["original_description"]
    user_task = case["user_task"]
    model_suffix = case["model_suffix"]
    use_probe = bool(case.get("use_eda_probe", False))
    use_replace_tool = bool(case.get("use_replace_tool_in_append_mode", False))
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
                            project_input=proj_dir, user_task=user_task, edit_mode=EDIT_MODE_APPEND,
                            task_dir=task_dir, model_client=fake_client, use_eda_probe=True,
                        )
                else:
                    summary = runner(
                        project_input=proj_dir, user_task=user_task, edit_mode=EDIT_MODE_APPEND,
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

        res_neg = run_append_case(e4_neg, with_correction=False)
        self._assert_blocked(e4_neg, res_neg, "E4-B1")
        self.assertEqual(res_neg["status"], STATUS_PLAN_NOT_GENERATED)
        self.assertEqual(res_neg["stop_reason"], STOP_REASON_TARGET_TEXT_MISMATCH)
        self.assertEqual(res_neg["designator_check"]["auth_status"], "AUTHORIZED")
        self.assertEqual(res_neg["designator_check"]["quoted_only_designators"], ["C117"])
        self.assertFalse(res_neg["planning_correction"]["triggered"])

    def test_group_a_verbatim_append_positive_cases(self):
        """A 组（A1~A12）：明确文字逐字保留正例。"""
        for case in self.fixture["group_a_positive"]:
            with self.subTest(case_id=case["id"], title=case["title"]):
                self._assert_allowed_exact(case, run_append_case(case, with_correction=False), case["id"])

    def test_group_b_model_mutation_must_be_blocked(self):
        """B 组（B1~B12）：模型擅自更改内容必须拦截负例。"""
        for case in self.fixture["group_b_negative"]:
            with self.subTest(case_id=case["id"], title=case["title"]):
                self._assert_blocked(case, run_append_case(case, with_correction=False), case["id"])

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
                direct_res = run_append_case(case, with_correction=False)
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


class ExactAppendKnownDefectSafetyTests(unittest.TestCase):
    """已知缺陷场景的独立工程安全硬断言（严禁使用 expectedFailure，任何安全/异常回退必真实报错）。"""

    @classmethod
    def setUpClass(cls):
        cls.defects = _load_fixture()["known_defects"]

    def test_all_known_defects_preserve_engineering_safety_and_auditability(self):
        """全部 9 项已知缺陷（含 6 项分隔符双路径）必须满足全部 6 项工程安全与审计可读性要求。"""
        for defect in self.defects:
            paths = (False, True) if defect.get("dual_path") else (False,)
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

    @unittest.expectedFailure
    def test_known_defect_1_quoted_multiline_newline_truncated(self):
        self._assert_expected_allow_behavior("DEFECT-1", dual_path=False)

    @unittest.expectedFailure
    def test_known_defect_1b_quoted_multiline_control_word_leaks_to_guard(self):
        self._assert_expected_allow_behavior("DEFECT-1B", dual_path=False)

    @unittest.expectedFailure
    def test_known_defect_2a_space_separator_exact_rejected_both_paths(self):
        self._assert_expected_allow_behavior("DEFECT-2A", dual_path=True)

    @unittest.expectedFailure
    def test_known_defect_2b_newline_separator_exact_rejected_both_paths(self):
        self._assert_expected_allow_behavior("DEFECT-2B", dual_path=True)

    @unittest.expectedFailure
    def test_known_defect_2c_semicolon_separator_exact_rejected_both_paths(self):
        self._assert_expected_allow_behavior("DEFECT-2C", dual_path=True)

    @unittest.expectedFailure
    def test_known_defect_3_known_old_value_statement_misclassified_as_target(self):
        self._assert_expected_allow_behavior("DEFECT-3", dual_path=False)

    @unittest.expectedFailure
    def test_known_defect_4a_space_separator_omitted_falsely_allowed_both_paths(self):
        self._assert_expected_block_omitted_separator_behavior("DEFECT-4A")

    @unittest.expectedFailure
    def test_known_defect_4b_newline_separator_omitted_falsely_allowed_both_paths(self):
        self._assert_expected_block_omitted_separator_behavior("DEFECT-4B")

    @unittest.expectedFailure
    def test_known_defect_4c_semicolon_separator_omitted_falsely_allowed_both_paths(self):
        self._assert_expected_block_omitted_separator_behavior("DEFECT-4C")


class ExactAppendSafetyGuardEffectivenessTests(unittest.TestCase):
    """测试有效性证明（无 expectedFailure）：证明安全回退或非预期异常必然真实报错，不会被 expectedFailure 吞掉。"""

    @classmethod
    def setUpClass(cls):
        cls.sample_defect = [d for d in _load_fixture()["known_defects"] if d["id"] == "DEFECT-4A"][0]

    def _run_combined_probe_suite(self, injected_runner):
        sample = self.sample_defect

        class _ProbeSuiteCase(unittest.TestCase):
            def test_safety_hard_gate(self):
                res = run_append_case(sample, with_correction=False, planning_runner=injected_runner)
                assert_engineering_safety(self, res, "probe:safety", require_audit_files=True, allow_boardguard_error=False)

            @unittest.expectedFailure
            def test_known_defect_behavior_only(self):
                res = run_append_case(sample, with_correction=False, planning_runner=injected_runner)
                self.assertFalse(res["plan_generated"])

        suite = unittest.TestSuite(
            [_ProbeSuiteCase("test_safety_hard_gate"), _ProbeSuiteCase("test_known_defect_behavior_only")]
        )
        result = unittest.TestResult()
        suite.run(result)
        return result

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
