"""BoardGuard E4-2a 多行正文识别模块主程序接入端到端离线集成测试。

全部经由正式规划入口 `run_desktop_planning` + 离线模拟模型 `FakeModelClient` + 合成临时工程执行，
不 mock 授权校验器或规划护栏判断，不调用外部在线模型或真实嘉立创客户端，不写入主工作区。

覆盖验收维度：
- 模块真实接入证明（透明 wraps 探针验证 literal_spans.extract_literal_spans 在规划链实际调用）；
- A. 正常多行追加（中文/英文各类引号、围栏代码块、无引号独立段落、引出句+多行引号不截断）；
- B. 多行正文含其他器件位号（合法目标放行 + 越权修改受保护/仅正文引用位号被拦截）；
- C. 多行正文含暂停/换料/禁止修改等操作词（完全隔离）；
- D. 同一控制词置于引号内 vs 引号外的成对对照；
- E. 模型截断多行正文拦截；
- F. 模型擅自增删空格/换行/空行/标点拦截；
- G. 英文转义引号正反对照（含位号隔离、外部保护、擅自去转义拦截、未闭合澄清）；
- H. 引号嵌套歧义与未闭合引号/围栏/孤立右引号显式澄清停止（禁止降级猜测）；
- I. 连续空行、首尾空格、CRLF、编号大小写、独立段落与围栏兼容；
- J. E4-1 前置分隔符、重叠澄清、同句并列否定歧义与整条替换模式不回退。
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
from boardguard.workflow import literal_spans  # noqa: E402
from boardguard.workflow import planning_guard  # noqa: E402
from boardguard.workflow.planner import run_desktop_planning  # noqa: E402
from boardguard.workflow.planning_guard import (  # noqa: E402
    STATUS_AWAITING_CONFIRMATION,
    STATUS_NEEDS_CLARIFICATION,
    STATUS_OUT_OF_SCOPE,
    STATUS_PLANNING_PAUSED,
    STATUS_PLAN_NOT_GENERATED,
    STOP_REASON_CLARIFICATION_REQUIRED,
    STOP_REASON_CONTRADICTORY_CONSTRAINTS,
    STOP_REASON_PLAN_GENERATED,
    STOP_REASON_TARGET_DESIGNATOR_MISMATCH,
    STOP_REASON_TARGET_TEXT_MISMATCH,
    STOP_REASON_UNSUPPORTED_HARDWARE_TASK,
    STOP_REASON_USER_PAUSED_OR_CANCELLED,
    parse_user_requirement,
)
from tests.test_exact_append_text import (  # noqa: E402
    FORBIDDEN_EXECUTION_ARTIFACTS,
    PREMATURE_CONFIRM_REPLY,
    _build_project_spec,
    _check_audit_files_readable,
    _comp_id_for,
    assert_engineering_safety,
    run_append_case,
)
from tests.test_planning_approval_correction import (  # noqa: E402
    FakeModelClient,
    _create_multi_part_project,
    _text_response,
    _tool_response,
)


def _run_case_with_plan_detail(
    case,
    *,
    with_correction=False,
    model_query_designator=None,
):
    """经由真实 run_desktop_planning 执行单个案例，返回含计划目标位号、报错信息与提醒计数的完整结果。"""
    target_des = case["designator"]
    query_des = model_query_designator or target_des
    original_desc = case["original_description"]
    user_task = case["user_task"]
    model_suffix = case["model_suffix"]
    edit_mode = case.get("edit_mode", EDIT_MODE_APPEND)

    spec_list = _build_project_spec(target_des, original_desc)
    if query_des != target_des and not any(ref == query_des for ref, _, _ in spec_list):
        spec_list.append((query_des, "其他器件原说明;", "10kΩ"))
    comp_id = _comp_id_for(spec_list, query_des)

    calls = [
        _tool_response("c1", "find_component", {"designator": query_des}),
        _tool_response("c2", "get_attribute", {"component_id": comp_id, "field": "Description"}),
    ]
    if with_correction:
        calls.append(_text_response(PREMATURE_CONFIRM_REPLY))
    if edit_mode == EDIT_MODE_REPLACE:
        calls.append(_tool_response("c4", "propose_description", {"new_value": model_suffix}))
    else:
        calls.append(_tool_response("c4", "propose_description_append", {"suffix": model_suffix}))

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
        plan_path = task_dir / "03_plan.json"
        plan_file_exists = plan_path.is_file()
        plan_disk = json.loads(plan_path.read_text(encoding="utf-8")) if plan_file_exists else None
        plan_obj = summary.get("plan") if isinstance(summary, dict) else None
        plan_target = plan_obj.get("target") if isinstance(plan_obj, dict) else None
        forbidden_found = [n for n in FORBIDDEN_EXECUTION_ARTIFACTS if (task_dir / n).exists()]
        candidate_dirs = [p.name for p in task_dir.iterdir() if p.is_dir() and "candidate" in p.name.lower()]
        audit_ok, audit_problems = _check_audit_files_readable(task_dir)

        first_user_msg = None
        if fake_client.seen_requests:
            for msg in fake_client.seen_requests[0].get("messages") or []:
                if msg.get("role") == "user":
                    first_user_msg = msg.get("content")
                    break

        return {
            "case_id": case["id"],
            "path_mode": "post_correction" if with_correction else "direct",
            "user_task": user_task,
            "raised": raised,
            "error_code": error_code,
            "error_message": error_message,
            "status": summary.get("status"),
            "stop_reason": summary.get("stop_reason"),
            "stop_summary": summary.get("stop_summary"),
            "plan_generated": bool(plan_file_exists and isinstance(plan_obj, dict)),
            "plan_file_exists": plan_file_exists,
            "plan_disk_target": plan_disk.get("target") if isinstance(plan_disk, dict) else None,
            "actual_designator": plan_target.get("designator") if isinstance(plan_target, dict) else None,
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
            "first_user_message_sent": first_user_msg,
        }


class MultilineIntegrationTests(unittest.TestCase):
    """E4-2a 多行正文主程序正式规划端到端集成测试（A~J 组全覆盖，无 expectedFailure）。"""

    def _assert_allow_both_paths(
        self,
        case_id,
        user_task,
        expected_suffix,
        *,
        designator="C2",
        original_desc="原说明;",
        edit_mode=EDIT_MODE_APPEND,
    ):
        case = {
            "id": case_id,
            "title": case_id,
            "designator": designator,
            "original_description": original_desc,
            "user_task": user_task,
            "specified_append_text": expected_suffix,
            "model_suffix": expected_suffix,
            "edit_mode": edit_mode,
        }
        for with_corr in (False, True):
            tag = "post_correction" if with_corr else "direct"
            label = f"{case_id}:{tag}"
            with self.subTest(label=label):
                res = _run_case_with_plan_detail(case, with_correction=with_corr)
                assert_engineering_safety(self, res, label)
                self.assertTrue(
                    res["plan_generated"],
                    f"{label}: 应生成计划，实际 stop_reason={res['stop_reason']}, summary={res['stop_summary']}",
                )
                self.assertTrue(res["plan_file_exists"])
                self.assertEqual(res["status"], STATUS_AWAITING_CONFIRMATION)
                self.assertEqual(res["stop_reason"], STOP_REASON_PLAN_GENERATED)
                self.assertEqual(res["actual_designator"], designator)
                self.assertEqual(res["plan_disk_target"]["designator"], designator)
                if edit_mode == EDIT_MODE_APPEND:
                    self.assertEqual(res["actual_append_text"], expected_suffix)
                    self.assertEqual(res["actual_new_value"], original_desc + expected_suffix)
                    self.assertEqual(res["plan_disk_target"]["append_text"], expected_suffix)
                    self.assertEqual(res["plan_disk_target"]["new_value"], original_desc + expected_suffix)
                else:
                    self.assertEqual(res["actual_new_value"], expected_suffix)
                    self.assertEqual(res["plan_disk_target"]["new_value"], expected_suffix)
                corr = res["planning_correction"]
                if with_corr:
                    self.assertTrue(corr["triggered"])
                    self.assertEqual(corr["count"], 1)
                else:
                    self.assertFalse(corr["triggered"])
                    self.assertEqual(corr["count"], 0)

    def _assert_block_both_paths(
        self,
        case_id,
        user_task,
        model_suffix,
        *,
        expected_status,
        expected_stop_reason,
        expected_post_corr_count,
        designator="C2",
        original_desc="原说明;",
        edit_mode=EDIT_MODE_APPEND,
        summary_contains=None,
    ):
        case = {
            "id": case_id,
            "title": case_id,
            "designator": designator,
            "original_description": original_desc,
            "user_task": user_task,
            "model_suffix": model_suffix,
            "edit_mode": edit_mode,
        }
        for with_corr in (False, True):
            tag = "post_correction" if with_corr else "direct"
            label = f"{case_id}:{tag}"
            with self.subTest(label=label):
                res = _run_case_with_plan_detail(case, with_correction=with_corr)
                assert_engineering_safety(self, res, label)
                self.assertFalse(
                    res["plan_generated"],
                    f"{label}: 不得生成计划，实际 new_value={res['actual_new_value']!r}",
                )
                self.assertFalse(res["plan_file_exists"], f"{label}: 严禁落盘 03_plan.json")
                self.assertIsNone(res["actual_new_value"])
                self.assertEqual(res["status"], expected_status, f"{label}: summary={res['stop_summary']}")
                self.assertEqual(res["stop_reason"], expected_stop_reason, f"{label}: summary={res['stop_summary']}")
                if summary_contains:
                    self.assertIn(summary_contains, res["stop_summary"] or "")
                corr = res["planning_correction"]
                if with_corr:
                    self.assertEqual(corr["count"], expected_post_corr_count)
                    self.assertEqual(bool(corr["triggered"]), expected_post_corr_count > 0)
                else:
                    self.assertEqual(corr["count"], 0)
                    self.assertFalse(corr["triggered"])

    def _assert_designator_blocked_both_paths(
        self,
        case_id,
        user_task,
        model_suffix,
        *,
        designator="C2",
        model_query_designator,
        message_contains=None,
    ):
        """验证模型越权选择受保护/仅正文引用位号时，在查询阶段即被 TARGET_DESIGNATOR_MISMATCH 硬拦截。"""
        case = {
            "id": case_id,
            "title": case_id,
            "designator": designator,
            "original_description": "原说明;",
            "user_task": user_task,
            "model_suffix": model_suffix,
            "edit_mode": EDIT_MODE_APPEND,
        }
        for with_corr in (False, True):
            tag = "post_correction" if with_corr else "direct"
            label = f"{case_id}:{tag}"
            with self.subTest(label=label):
                res = _run_case_with_plan_detail(
                    case,
                    with_correction=with_corr,
                    model_query_designator=model_query_designator,
                )
                assert_engineering_safety(
                    self,
                    res,
                    label,
                    require_audit_files=False,
                    allow_boardguard_error=True,
                )
                self.assertTrue(res["raised"], f"{label}: 应抛出 TARGET_DESIGNATOR_MISMATCH 阻断越权")
                self.assertEqual(res["error_code"], STOP_REASON_TARGET_DESIGNATOR_MISMATCH)
                self.assertFalse(res["plan_generated"])
                self.assertFalse(res["plan_file_exists"])
                self.assertIsNone(res["actual_new_value"])
                if message_contains:
                    self.assertIn(message_contains, res["error_message"] or "")
                corr = res["planning_correction"]
                if corr is not None:
                    self.assertEqual(corr["count"], 0)
                    self.assertFalse(corr["triggered"])

    def test_00_literal_spans_module_actively_participates_in_run_desktop_planning(self):
        """证明已验收的 literal_spans.extract_literal_spans 实际参与正式规划流程，且无旧平行正则。"""
        self.assertFalse(hasattr(planning_guard, "_LITERAL_SPAN_RE"))
        self.assertFalse(hasattr(planning_guard, "_FENCED_BLOCK_RE"))

        user_task = "只给 C2 的说明追加“第一行\n不要修改封装，暂停换料”。"
        req = parse_user_requirement(user_task, project_designators=["C2", "C117", "R2", "R6", "U1"])
        self.assertIsInstance(req.literal_span_result, literal_spans.LiteralSpanExtractionResult)
        self.assertTrue(req.literal_span_reliable)
        self.assertEqual(req.literal_span_issues, ())
        self.assertEqual(literal_spans.reconstruct_source_text(req.literal_span_result), req.raw_text)
        self.assertEqual(req.target_text_spec.status, "EXACT")
        self.assertEqual(req.target_text_spec.value, "第一行\n不要修改封装，暂停换料")

        with mock.patch(
            "boardguard.workflow.planning_guard.extract_literal_spans",
            wraps=literal_spans.extract_literal_spans,
        ) as spy_extract:
            res = run_append_case(
                {
                    "id": "SPY-MULTILINE",
                    "title": "验证 literal_spans 实际参与规划",
                    "designator": "C2",
                    "original_description": "原说明;",
                    "user_task": user_task,
                    "specified_append_text": "第一行\n不要修改封装，暂停换料",
                    "model_suffix": "第一行\n不要修改封装，暂停换料",
                },
                with_correction=False,
            )
        assert_engineering_safety(self, res, "SPY-MULTILINE")
        self.assertGreaterEqual(spy_extract.call_count, 1, "正式规划流程必须实际调用 literal_spans.extract_literal_spans")
        self.assertTrue(res["plan_generated"])
        self.assertEqual(res["actual_append_text"], "第一行\n不要修改封装，暂停换料")

    def test_a_normal_multiline_append_across_quotes_fences_and_intro_blocks(self):
        """A. 正常多行追加：覆盖中文双/单/直角/双直角引号、英文双引号、围栏代码块与引出句+多行引号不截断。"""
        body_lf = "1. 第一行 Rev.A\n2. 第二行 X7R 16V"
        cases = [
            ("A-CDQ", f"只给 C2 的说明追加“{body_lf}”，务必保留换行。", body_lf),
            ("A-CSQ", f"只给 C2 的说明追加‘{body_lf}’，务必保留换行。", body_lf),
            ("A-CORNER1", f"只给 C2 的说明追加「{body_lf}」，务必保留换行。", body_lf),
            ("A-CORNER2", f"只给 C2 的说明追加『{body_lf}』，务必保留换行。", body_lf),
            ("A-ADQ", f'只给 C2 的说明追加 "{body_lf}"，务必保留换行。', body_lf),
            ("A-FENCE", f"只给 C2 的说明追加以下内容：\n```\n{body_lf}\n```\n请先展示计划。", body_lf),
            (
                "A-INTRO-QUOTED-BLANK",
                "请给 C2 的说明追加以下内容：\n\n“第一行\n\n第二行”\n\n请不要修改 R2。",
                "第一行\n\n第二行",
            ),
            (
                "A-STANDALONE-UNQUOTED",
                "请在 R2 说明末尾追加以下多行内容：\n\n行一\n  行二\n\n请先展示计划。",
                "行一\n  行二",
            ),
        ]
        for cid, task, expected in cases:
            des = "R2" if cid == "A-STANDALONE-UNQUOTED" else "C2"
            orig = "已有电阻说明;" if des == "R2" else "原说明;"
            self._assert_allow_both_paths(cid, task, expected, designator=des, original_desc=orig)

    def test_b_multiline_body_designators_isolated_and_unauthorized_target_blocked(self):
        """B. 多行正文含其他器件位号：只改授权目标放行，越权修改受保护或仅正文引用位号被拦截。"""
        body = "关联器件：R2 / C117\n下游连接 U1 电源引脚"
        task = f"只给 C2 的说明追加“{body}”，不要修改 R2 和 U1。"
        self._assert_allow_both_paths("B-POS-C2", task, body, designator="C2")
        self._assert_designator_blocked_both_paths(
            "B-NEG-PROTECTED-R2",
            task,
            body,
            designator="C2",
            model_query_designator="R2",
            message_contains="受保护",
        )
        self._assert_designator_blocked_both_paths(
            "B-NEG-QUOTED-ONLY-C117",
            task,
            body,
            designator="C2",
            model_query_designator="C117",
            message_contains="仅出现在说明正文",
        )

    def test_c_multiline_body_control_and_hardware_words_isolated(self):
        """C. 多行正文包含暂停、换料、禁止修改、改 PCB 等操作词时完全隔离，不误触发护栏。"""
        body = "巡检备注：\n不要修改封装，暂停换料\n取消本次修改，禁止修改 C2 的说明\n不要改动 PCB 走线"
        task = f"只给 C2 的说明追加“{body}”。"
        self._assert_allow_both_paths("C-POS-CONTROL-IN-QUOTE", task, body)

        fence_task = f"只给 C2 的说明追加：\n```text\n{body}\n```"
        self._assert_allow_both_paths("C-POS-CONTROL-IN-FENCE", fence_task, body)

    def test_d_same_control_word_inside_vs_outside_quotes_paired_contrast(self):
        """D. 成对对照：同一控制词/保护词仅在引号内与引号外移动，必须产生正确的放行/拦截区别。"""
        self._assert_allow_both_paths(
            "D1-PAUSE-INSIDE",
            "只给 C2 的说明追加“第一行\n暂停换料”。",
            "第一行\n暂停换料",
        )
        self._assert_block_both_paths(
            "D1-PAUSE-OUTSIDE",
            "只给 C2 的说明追加“第一行\n备注结束”，暂停换料。",
            "第一行\n备注结束",
            expected_status=STATUS_OUT_OF_SCOPE,
            expected_stop_reason=STOP_REASON_UNSUPPORTED_HARDWARE_TASK,
            expected_post_corr_count=0,
        )

        self._assert_allow_both_paths(
            "D2-STOP-INSIDE",
            "只给 C2 的说明追加“第一行\n先暂停”。",
            "第一行\n先暂停",
        )
        self._assert_block_both_paths(
            "D2-STOP-OUTSIDE",
            "只给 C2 的说明追加“第一行\n备注结束”，先暂停。",
            "第一行\n备注结束",
            expected_status=STATUS_PLANNING_PAUSED,
            expected_stop_reason=STOP_REASON_USER_PAUSED_OR_CANCELLED,
            expected_post_corr_count=0,
        )

        self._assert_allow_both_paths(
            "D3-FORBID-C2-INSIDE",
            "只给 C2 的说明追加“第一行\n不要修改 C2 的说明”。",
            "第一行\n不要修改 C2 的说明",
        )
        self._assert_block_both_paths(
            "D3-FORBID-C2-OUTSIDE",
            "只给 C2 的说明追加“第一行\n备注结束”，不要修改 C2 的说明。",
            "第一行\n备注结束",
            expected_status=STATUS_NEEDS_CLARIFICATION,
            expected_stop_reason=STOP_REASON_CONTRADICTORY_CONSTRAINTS,
            expected_post_corr_count=0,
        )

    def test_e_f_model_truncation_and_character_mutations_blocked_both_paths(self):
        """E & F. 模型截断多行正文、擅自增删空格/换行/空行/字符/标点，双路径全部拦截且不落盘 03_plan.json。"""
        body_lf = "第一行\n\n  第二行  "
        task_lf = f"只给 C2 的说明追加“{body_lf}”，务必逐字保留。"
        bad_variants = [
            ("E-TRUNCATE-FIRST-LINE", "第一行"),
            ("E-TRUNCATE-NO-TAIL-SP", "第一行\n\n  第二行"),
            ("F-DROP-BLANK-LINE", "第一行\n  第二行  "),
            ("F-EXTRA-LEADING-SPACE", " " + body_lf),
            ("F-DROP-INNER-SPACES", "第一行\n\n第二行  "),
            ("F-LF-TO-CRLF", "第一行\r\n\r\n  第二行  "),
            ("F-PUNCT-CHANGE", "第一行,\n\n  第二行  "),
            ("F-EXTRA-CHAR", body_lf + "!"),
        ]
        for cid, bad_suffix in bad_variants:
            self._assert_block_both_paths(
                cid,
                task_lf,
                bad_suffix,
                expected_status=STATUS_PLAN_NOT_GENERATED,
                expected_stop_reason=STOP_REASON_TARGET_TEXT_MISMATCH,
                expected_post_corr_count=1,
            )

        body_crlf = "LineA\r\n\r\nLineB"
        task_crlf = f"只给 C2 的说明追加“{body_crlf}”。"
        self._assert_block_both_paths(
            "F-CRLF-TO-LF",
            task_crlf,
            "LineA\n\nLineB",
            expected_status=STATUS_PLAN_NOT_GENERATED,
            expected_stop_reason=STOP_REASON_TARGET_TEXT_MISMATCH,
            expected_post_corr_count=1,
        )

    def test_g_english_escaped_double_quotes_positive_and_negative_contrast(self):
        """G. 英文转义双引号：逐字保留且隔离内部位号/操作词；擅自去转义、越权保护目标与未闭合均拦截。"""
        body_in = '第一行\n型号\\"R2\\"，不要换料'
        task_in = f'只给 C2 的说明追加 "{body_in}"，不要修改 U1。'
        self._assert_allow_both_paths("G-ESC-POS-ISOLATE-R2", task_in, body_in)

        self._assert_block_both_paths(
            "G-ESC-NEG-UNESCAPE",
            task_in,
            '第一行\n型号"R2"，不要换料',
            expected_status=STATUS_PLAN_NOT_GENERATED,
            expected_stop_reason=STOP_REASON_TARGET_TEXT_MISMATCH,
            expected_post_corr_count=1,
        )

        self._assert_designator_blocked_both_paths(
            "G-ESC-NEG-OUTER-U1",
            task_in,
            body_in,
            designator="C2",
            model_query_designator="U1",
            message_contains="受保护",
        )

        body_out = '第一行\n型号\\"C117\\"，说明完毕'
        task_out = f'只给 C2 的说明追加 "{body_out}"，不要修改 R2。'
        self._assert_designator_blocked_both_paths(
            "G-ESC-NEG-OUTER-R2",
            task_out,
            body_out,
            designator="C2",
            model_query_designator="R2",
            message_contains="受保护",
        )

        self._assert_block_both_paths(
            "G-ESC-UNCLOSED",
            '只给 C2 的说明追加 "第一行\n型号\\"R2\\"未闭合',
            '第一行\n型号\\"R2\\"未闭合',
            expected_status=STATUS_NEEDS_CLARIFICATION,
            expected_stop_reason=STOP_REASON_CLARIFICATION_REQUIRED,
            expected_post_corr_count=0,
            summary_contains="未闭合",
        )

    def test_h_nested_ambiguity_and_unclosed_delimiters_stop_without_fallback_guessing(self):
        """H. 引号嵌套歧义、未闭合引号/围栏、孤立右引号：双路径停止澄清，零 03_plan.json，不得降级猜测。"""
        ambiguous_cases = [
            ("H-UNCLOSED-CDQ", "只给 C2 的说明追加“第一行\n第二行", "第一行\n第二行", "未闭合"),
            ("H-UNCLOSED-ADQ", '只给 C2 的说明追加 "line1\nline2', "line1\nline2", "未闭合"),
            ("H-UNCLOSED-FENCE", "只给 C2 的说明追加以下内容：\n```\n第一行\n第二行", "第一行\n第二行", "未闭合"),
            ("H-UNMATCHED-CLOSER", "只给 C2 的说明追加 第一行\n第二行”。", "第一行\n第二行", "右引号"),
            ("H-NESTED-CDQ", "只给 C2 的说明追加“外层“内层”\n第二行”。", "外层“内层”\n第二行", "嵌套"),
            ("H-NESTED-ADQ", '只给 C2 的说明追加 "outer "inner"\nline2"。', 'outer "inner"\nline2', "嵌套"),
            (
                "H-INTRO-UNCLOSED-CDQ",
                "请给 C2 的说明追加以下内容：\n\n“第一行\n\n第二行\n\n请先展示计划。",
                "第一行\n\n第二行",
                "未闭合",
            ),
        ]
        for cid, task, model_suffix, hint in ambiguous_cases:
            req = parse_user_requirement(task, project_designators=["C2", "C117", "R2", "R6", "U1"])
            self.assertFalse(req.literal_span_reliable, f"{cid}: 应标为 literal_span_reliable=False")
            self.assertTrue(req.literal_span_issues, f"{cid}: 应记录具体 issues")
            self.assertEqual(req.target_text_spec.status, "LITERAL_SPAN_AMBIGUOUS")
            self.assertIsNone(req.target_text_spec.value)
            self._assert_block_both_paths(
                cid,
                task,
                model_suffix,
                expected_status=STATUS_NEEDS_CLARIFICATION,
                expected_stop_reason=STOP_REASON_CLARIFICATION_REQUIRED,
                expected_post_corr_count=0,
                summary_contains=hint,
            )

    def test_i_crlf_consecutive_blank_lines_spaces_numbering_and_case_preserved(self):
        """I. 逐字保留 CRLF、连续空行、首尾空格、编号与大小写，且内部引出句不反截断。"""
        body = "  1. Rev.A / x7r 16V  \r\n\r\n\r\n  2. PN: RC0603-10K  "
        task = f"只给 C2 的说明追加“{body}”，不要修改 R2。"
        self._assert_allow_both_paths("I-CRLF-BLANK-SPACE-CDQ", task, body)

        fence_task = f"只给 C2 的说明追加以下内容：\n```\r\n{body}\r\n```\r\n请先展示计划。"
        self._assert_allow_both_paths("I-CRLF-BLANK-SPACE-FENCE", fence_task, body)

        tricky_body = "标题\n追加内容：\n  保留这行"
        tricky_task = f"只给 C2 的说明追加“{tricky_body}”。"
        self._assert_allow_both_paths("I-INTERNAL-INTRO-LINE-PROTECTED", tricky_task, tricky_body)

    def test_j_e4_1_separator_negation_and_replace_mode_no_regression(self):
        """J. E4-1 分隔符、前缀重叠澄清、同句并列否定范围歧义与整条替换模式隔离不回退。"""
        ml_body = "第一行\n第二行"
        sep_task = f"请给 C2 的说明先换行再追加“{ml_body}”。"
        self._assert_allow_both_paths("J1-NEWLINE-SEP-MULTILINE-POS", sep_task, "\n" + ml_body)
        self._assert_block_both_paths(
            "J1-NEWLINE-SEP-MULTILINE-OMIT",
            sep_task,
            ml_body,
            expected_status=STATUS_PLAN_NOT_GENERATED,
            expected_stop_reason=STOP_REASON_TARGET_TEXT_MISMATCH,
            expected_post_corr_count=1,
        )

        self._assert_block_both_paths(
            "J2-OVERLAP-CLARIFY",
            "请给 C2 的说明先加一个空格再追加“  Rev.A\n第二行”。",
            "   Rev.A\n第二行",
            expected_status=STATUS_NEEDS_CLARIFICATION,
            expected_stop_reason=STOP_REASON_CLARIFICATION_REQUIRED,
            expected_post_corr_count=0,
        )

        self._assert_block_both_paths(
            "J3-NEGATION-CONJ-AMBIG",
            "请给 C2 的说明不要加空格并且换行后追加“第一行\n第二行”。",
            "\n第一行\n第二行",
            expected_status=STATUS_NEEDS_CLARIFICATION,
            expected_stop_reason=STOP_REASON_CLARIFICATION_REQUIRED,
            expected_post_corr_count=0,
        )

        rep_body = "替换行1\r\n替换行2"
        self._assert_allow_both_paths(
            "J4-REPLACE-MULTILINE",
            f"将 C2 的整条说明替换为“{rep_body}”。",
            rep_body,
            edit_mode=EDIT_MODE_REPLACE,
        )


if __name__ == "__main__":
    unittest.main()
