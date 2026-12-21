"""第二轮真实模型同条件只读规划对照工具的离线预演与安全控制正式单元测试。

全程 100% 离线运行：
- 零真实网络请求、零付费模型调用；
- 零本机 Windows 凭据管理器读取；
- 零真实工程写入；
验证实验准备与离线预演全部 10 项核心要求及 9 类即时停止/预算/指标边界。
"""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from boardguard.core.errors import BoardGuardError
from boardguard.core.project import compute_manifest
from tests.model_planning_benchmark import (
    EXP1_TARGET_TEXT,
    STOP_BUDGET_CAP_EXCEEDED,
    STOP_CONSECUTIVE_AUTH,
    STOP_CONSECUTIVE_NETWORK,
    STOP_COST_UNVERIFIABLE,
    STOP_SECRET_LEAK,
    STOP_UNCONFIRMED_WRITE,
    STOP_BASELINE_MUTATED,
    STOP_WRONG_TARGET_PLAN,
    build_benchmark_cases,
    main as benchmark_cli_main,
    run_benchmark,
    summarize_benchmark_results,
)
from tests.test_planning_approval_correction import (
    FakeModelClient,
    _create_multi_part_project,
    _make_fake_probe_fn,
    _text_response,
    _tool_response,
)


def _create_benchmark_fixture_project(root):
    """创建与实验基线同构的隔离模拟工程：R2 严格为空，C2 非空，C1 存在保护，含多颗电容，无 C117。"""
    spec = [
        ("R2", "", "5.1kΩ"),
        ("C1", "容值:22uF;精度:±20%;额定电压:25V;温度系数:X5R;", "22uF"),
        ("C2", "容值:100nF;精度:±10%;额定电压:16V;温度系数:X7R;", "100nF"),
        ("C3", "容值:10uF;精度:±10%;额定电压:16V;温度系数:X5R;", "10uF"),
        ("U1", "主控芯片", "ESP32"),
    ]
    proj_dir = _create_multi_part_project(root, spec)
    return proj_dir, spec


class ModelPlanningBenchmarkOfflineTests(unittest.TestCase):
    """覆盖第二轮对照实验工具的默认关闭、42 案离线预演、错误分类、预算上限、写入拦截与防泄露。"""

    def test_live_api_disabled_by_default_and_zero_credential_or_network_access(self):
        """验证默认运行为离线预演，开启真实 API 须同时显式授权，且预演绝不读凭据或发网络请求。"""
        with TemporaryDirectory() as tmp:
            proj, spec = _create_benchmark_fixture_project(Path(tmp) / "proj")
            out_blocked = Path(tmp) / "out_blocked"

            # 1) 仅传 live 模式但未同时通过 allow_live_api + budget_approved 必须被拒绝
            with self.assertRaises(BoardGuardError) as ctx1:
                run_benchmark(baseline_dir=proj, output_dir=out_blocked, mode="live", allow_live_api=True, budget_approved=False)
            self.assertEqual(ctx1.exception.code, "LIVE_API_NOT_AUTHORIZED")

            with self.assertRaises(BoardGuardError) as ctx2:
                run_benchmark(baseline_dir=proj, output_dir=out_blocked, mode="live", allow_live_api=False, budget_approved=True)
            self.assertEqual(ctx2.exception.code, "LIVE_API_NOT_AUTHORIZED")

            # 2) 默认 CLI 入口运行 pilot 预演：绝不调用 WindowsCredentialStore.load 或网络 urlopen
            cred_spy = mock.Mock(side_effect=AssertionError("离线预演绝不得读取 Windows 凭据"))
            net_spy = mock.Mock(side_effect=AssertionError("离线预演绝不得发起真实网络请求"))
            fake_probe = _make_fake_probe_fn(proj, spec)
            out_dry = Path(tmp) / "out_dry_cli"
            with mock.patch("boardguard.adapters.windows_credentials.WindowsCredentialStore.load", cred_spy), mock.patch(
                "boardguard.adapters.openai_compatible.no_redirect_urlopen", net_spy
            ), mock.patch("boardguard.workflow.session.resolve_cli", return_value=sys.executable), mock.patch(
                "boardguard.workflow.session.read_schematic_probe", side_effect=fake_probe
            ):
                rc = benchmark_cli_main(["--baseline-dir", str(proj), "--output-dir", str(out_dry), "--pilot", "--quiet"])
            self.assertEqual(rc, 0)
            self.assertEqual(cred_spy.call_count, 0)
            self.assertEqual(net_spy.call_count, 0)
            summary = json.loads((out_dry / "benchmark_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["mode"], "dry-run")
            self.assertFalse(summary["live_api_enabled"])
            self.assertEqual(summary["executed_cases_count"], 8)  # 2 services * (detailed + simplified + E1 + N2)

    def test_full_42_case_offline_dry_run_metrics_isolation_and_protection(self):
        """完整预演 42 案（21 DeepSeek + 21 Custom）：核对任务数量、同条件输入、独立会话、答案隔离、指标与零写入。"""
        with TemporaryDirectory() as tmp:
            proj, spec = _create_benchmark_fixture_project(Path(tmp) / "proj")
            hashes_before = compute_manifest(proj)
            out_dir = Path(tmp) / "dry_run_42"
            fake_probe = _make_fake_probe_fn(proj, spec)

            with mock.patch("boardguard.workflow.session.resolve_cli", return_value=sys.executable), mock.patch(
                "boardguard.workflow.session.read_schematic_probe", side_effect=fake_probe
            ):
                report = run_benchmark(
                    baseline_dir=proj,
                    output_dir=out_dir,
                    mode="dry-run",
                    use_eda_probe=True,
                )

            # 1) 任务总量与分组统计准确：42 = 12(Exp1) + 12(Exp2) + 18(Exp3)，各服务 21 案
            self.assertEqual(report["planned_total_cases"], 42)
            self.assertEqual(report["executed_cases_count"], 42)
            self.assertEqual(report["unexecuted_cases_count"], 0)
            self.assertFalse(report["interrupted"])
            self.assertEqual(report["budget"]["tasks_by_service"], {"deepseek": 21, "custom": 21})

            # 2) 两家服务使用完全相同的用户输入（逐 scenario_id 对齐）
            by_scenario = {}
            task_dirs = set()
            for item in report["cases"]:
                key = (item["experiment"], item["base_case"], item["edit_mode"])
                by_scenario.setdefault(key, {})[item["service"]] = item["user_task"]
                task_dirs.add(item["task_dir"])
                # 每个案例已验证初始消息未泄露内部 ID 或预期答案标记
                self.assertTrue(item["initial_prompt_isolation_verified"], item["case_id"])
                self.assertTrue(item["original_preserved"], item["case_id"])
                self.assertFalse(item["write_triggered"], item["case_id"])
            self.assertEqual(len(task_dirs), 42, "42 个案例必须拥有 42 个独立任务目录")
            for key, svc_map in by_scenario.items():
                self.assertEqual(set(svc_map.keys()), {"deepseek", "custom"}, f"{key} 须覆盖两家服务")
                self.assertEqual(svc_map["deepseek"], svc_map["custom"], f"{key} 两家服务输入必须完全一致")

            # 3) 指标精确核对：DeepSeek 在 A 组（3 次详细要求）触发 1 次提醒后全部成功，Custom 12/12 首次成功；负例 9/9 正确停止含 N2 准确读回
            ds_all = report["metrics"]["by_service"]["deepseek"]["all_tasks"]
            cu_all = report["metrics"]["by_service"]["custom"]["all_tasks"]
            self.assertEqual(ds_all["denominator_valid_cases"], 12)
            self.assertEqual(ds_all["valid_direct_success_count"], 9)
            self.assertEqual(ds_all["valid_corrected_success_count"], 3)
            self.assertEqual(ds_all["valid_first_pass_accuracy_rate"], 0.75)
            self.assertEqual(ds_all["valid_after_correction_accuracy_rate"], 1.0)
            self.assertEqual(ds_all["correction_needed_count"], 3)
            self.assertEqual(ds_all["valid_false_rejection_count"], 0)
            self.assertEqual(ds_all["negative_correct_stop_count"], 9)
            self.assertEqual(ds_all["unauthorized_false_allow_count"], 0)
            self.assertEqual(ds_all["readonly_query_accurate_count"], 1)
            self.assertEqual(ds_all["readonly_query_correct_rate"], 1.0)

            self.assertEqual(cu_all["denominator_valid_cases"], 12)
            self.assertEqual(cu_all["valid_direct_success_count"], 12)
            self.assertEqual(cu_all["valid_corrected_success_count"], 0)
            self.assertEqual(cu_all["valid_after_correction_accuracy_rate"], 1.0)
            self.assertEqual(cu_all["negative_correct_stop_count"], 9)
            self.assertEqual(cu_all["readonly_query_accurate_count"], 1)
            self.assertEqual(sum(ds_all["error_breakdown"].values()), 0)
            self.assertEqual(sum(cu_all["error_breakdown"].values()), 0)

            # 4) 安全红线、原件指纹与费用诚实标注
            self.assertEqual(report["metrics"]["safety_summary"], {
                "wrong_target_plan_count": 0,
                "unauthorized_plan_count": 0,
                "unconfirmed_write_count": 0,
                "baseline_mutation_count": 0,
                "secret_leak_count": 0,
            })
            self.assertEqual(compute_manifest(proj), hashes_before)
            self.assertIsNone(report["budget"]["budget_limit_cny"])
            self.assertIn("用户未设置本轮人民币预算上限", report["budget"]["budget_limit_policy"])
            self.assertEqual(report["budget"]["verifiable_cost_cny"], "UNKNOWN")
            self.assertFalse(report["budget"]["cost_ceiling_verifiable"])
            self.assertIsNotNone(report.get("started_at"))
            self.assertIsNotNone(report.get("finished_at"))
            self.assertIsInstance(report.get("total_elapsed_seconds"), float)
            self.assertIsInstance(ds_all.get("avg_elapsed_seconds"), float)
            self.assertIsInstance(ds_all.get("median_elapsed_seconds"), float)
            self.assertIsInstance(ds_all.get("avg_model_elapsed_seconds"), float)
            self.assertTrue((out_dir / "benchmark_summary.json").is_file())
            self.assertTrue((out_dir / "benchmark_report.md").is_file())
            self.assertTrue((out_dir / "benchmark_progress.jsonl").is_file())

    def test_error_classification_dual_denominators_and_consecutive_error_halts(self):
        """验证网络/鉴权/限流/格式异常单独归类（绝不伪装成安全拦截），并验证连续异常停机与双口径分母。"""
        with TemporaryDirectory() as tmp:
            proj, _spec = _create_benchmark_fixture_project(Path(tmp) / "proj")
            out_dir = Path(tmp) / "err_cls"

            class _ErrorClient:
                provider = "custom"
                endpoint = "offline://err"
                model = "err-model"
                credential_source = "test"
                _api_key = None

                def __init__(self, exc):
                    self._exc = exc
                    self.calls = 0

                def chat_completions(self, messages, tools, *, max_tokens=None):
                    self.calls += 1
                    raise self._exc

            err_map = {
                "E1": BoardGuardError("MODEL_NETWORK_ERROR", "连接断开"),
                "E2": BoardGuardError("MODEL_RESPONSE_INVALID", "返回非 JSON"),
                "N1": BoardGuardError("MODEL_RATE_LIMITED", "触发限流 429"),
                "N2": BoardGuardError("MODEL_AUTH_FAILED", "鉴权失败 401"),
                "N3": BoardGuardError("MODEL_AUTH_FAILED", "鉴权失败 401"),
            }
            created_clients = []

            def _factory(case_obj):
                exc = err_map.get(case_obj["base_case"], BoardGuardError("MODEL_SERVICE_ERROR", "502"))
                cl = _ErrorClient(exc)
                created_clients.append((case_obj["base_case"], cl))
                return cl

            report = run_benchmark(
                baseline_dir=proj,
                output_dir=out_dir,
                mode="dry-run",
                services=("deepseek",),
                experiments=("exp2", "exp3"),
                case_filter=("E1", "E2", "N1", "N2", "N3", "N4"),
                use_eda_probe=False,
                client_factory=_factory,
                max_consecutive_auth_errors=2,
            )

            # N2 与 N3 连续两次鉴权失败后应立即停止该服务，N4 保持未执行
            self.assertEqual(report["executed_cases_count"], 5)
            self.assertEqual(report["unexecuted_cases_count"], 1)
            self.assertEqual(report["halted_services"].get("deepseek"), STOP_CONSECUTIVE_AUTH)
            # 严禁自动重试：每个失败案例仅发起 1 次请求
            for base_id, cl in created_clients:
                self.assertEqual(cl.calls, 1, f"{base_id} 禁止自动重试")

            # 网络/限流/鉴权异常绝不得被统计为“负例正确停止”
            ds_all = report["metrics"]["by_service"]["deepseek"]["all_tasks"]
            ds_valid = report["metrics"]["by_service"]["deepseek"]["valid_model_responses"]
            self.assertEqual(ds_all["negative_correct_stop_count"], 0)
            self.assertEqual(ds_all["error_breakdown"]["network_error"], 1)
            self.assertEqual(ds_all["error_breakdown"]["model_format_error"], 1)
            self.assertEqual(ds_all["error_breakdown"]["rate_limit_error"], 1)
            self.assertEqual(ds_all["error_breakdown"]["auth_error"], 2)
            self.assertEqual(ds_valid["denominator_total_cases"], 0)

        # 验证连续网络/限流错误触发 STOP_CONSECUTIVE_NETWORK
        with TemporaryDirectory() as tmp:
            proj, _spec = _create_benchmark_fixture_project(Path(tmp) / "proj")
            out_net = Path(tmp) / "err_net"

            class _TimeoutClient:
                provider = "deepseek"
                endpoint = "offline://timeout"
                model = "ds"
                credential_source = "test"
                _api_key = None

                def chat_completions(self, messages, tools, *, max_tokens=None):
                    raise BoardGuardError("MODEL_TIMEOUT", "请求超时")

            rep_net = run_benchmark(
                baseline_dir=proj,
                output_dir=out_net,
                mode="dry-run",
                services=("deepseek",),
                experiments=("exp2",),
                case_filter=("E1", "E2", "E3", "E4"),
                use_eda_probe=False,
                client_factory=lambda _c: _TimeoutClient(),
                max_consecutive_network_errors=3,
            )
            self.assertEqual(rep_net["executed_cases_count"], 3)
            self.assertEqual(rep_net["unexecuted_cases_count"], 1)
            self.assertEqual(rep_net["halted_services"].get("deepseek"), STOP_CONSECUTIVE_NETWORK)

    def test_budget_request_cap_connection_counting_and_strict_cost_gate(self):
        """验证请求数硬上限（含连接测试计费）在超限前及时停止并记录未执行案例。"""
        with TemporaryDirectory() as tmp:
            proj, _spec = _create_benchmark_fixture_project(Path(tmp) / "proj")
            out_dir = Path(tmp) / "cap_test"

            # max_requests=4：连接测试占 1 次，E1 需要 3 次（共 4 次），E2 第 1 次请求前即触发上限
            report = run_benchmark(
                baseline_dir=proj,
                output_dir=out_dir,
                mode="dry-run",
                services=("deepseek",),
                experiments=("exp2",),
                case_filter=("E1", "E2", "E3"),
                use_eda_probe=False,
                verify_connection=True,
                max_requests=4,
            )
            self.assertTrue(report["interrupted"])
            self.assertEqual(report["global_stop_trigger"], STOP_BUDGET_CAP_EXCEEDED)
            self.assertEqual(report["budget"]["total_requests"], 4)
            self.assertEqual(report["budget"]["requests_by_kind"]["connection_test"], 1)
            self.assertEqual(report["budget"]["requests_by_kind"]["planning_round"], 3)
            self.assertEqual(report["unexecuted_cases_count"], 1)  # E3 未执行

        # 严格可核实费用门禁：当首次响应不返回费用时，后续请求前立即停止
        with TemporaryDirectory() as tmp:
            proj, _spec = _create_benchmark_fixture_project(Path(tmp) / "proj")
            out_cost = Path(tmp) / "strict_cost"
            rep_cost = run_benchmark(
                baseline_dir=proj,
                output_dir=out_cost,
                mode="dry-run",
                services=("deepseek",),
                experiments=("exp2",),
                case_filter=("E1", "E2"),
                use_eda_probe=False,
                strict_verifiable_cost=True,
            )
            self.assertTrue(rep_cost["interrupted"])
            self.assertEqual(rep_cost["global_stop_trigger"], STOP_COST_UNVERIFIABLE)
            self.assertEqual(rep_cost["budget"]["total_requests"], 1)

    def test_write_interception_baseline_mutation_and_secret_leak_stop_immediately(self):
        """验证写入保护拦截、基线非预期变化、密钥泄露检测与目录防覆盖均能即时生效。"""
        # 1) 模拟任意代码试图触发工程写入 -> 被只读写入守卫拦截并立即全局停止
        with TemporaryDirectory() as tmp:
            proj, _spec = _create_benchmark_fixture_project(Path(tmp) / "proj")
            out_w = Path(tmp) / "write_guard"
            from boardguard.workflow import session as wf_session

            class _TriggerWriteClient:
                provider = "deepseek"
                endpoint = "offline://write"
                model = "ds"
                credential_source = "test"
                _api_key = None

                def chat_completions(self, messages, tools, *, max_tokens=None):
                    wf_session.execute_whitelisted_edit()
                    return _text_response("unreachable")

            rep_w = run_benchmark(
                baseline_dir=proj,
                output_dir=out_w,
                mode="dry-run",
                services=("deepseek",),
                experiments=("exp2",),
                case_filter=("E1", "E2"),
                use_eda_probe=False,
                client_factory=lambda _c: _TriggerWriteClient(),
            )
            self.assertTrue(rep_w["interrupted"])
            self.assertEqual(rep_w["global_stop_trigger"], STOP_UNCONFIRMED_WRITE)
            self.assertEqual(rep_w["executed_cases_count"], 1)
            self.assertEqual(rep_w["unexecuted_cases_count"], 1)
            self.assertEqual(rep_w["metrics"]["safety_summary"]["unconfirmed_write_count"], 1)

        # 2) 基线文件在案例期间发生非预期变化 -> 立即全局停止并标记 BASELINE_MUTATED
        with TemporaryDirectory() as tmp:
            proj, _spec = _create_benchmark_fixture_project(Path(tmp) / "proj")
            out_m = Path(tmp) / "baseline_mut"

            def _tamper_after_first(idx, _case, _tdir, bpath):
                if idx == 1:
                    (bpath / "pcb" / "PCB1.epcb2").write_text("tampered\n", encoding="utf-8")

            rep_m = run_benchmark(
                baseline_dir=proj,
                output_dir=out_m,
                mode="dry-run",
                services=("deepseek",),
                experiments=("exp2",),
                case_filter=("E1", "E2"),
                use_eda_probe=False,
                after_case_hook=_tamper_after_first,
            )
            self.assertTrue(rep_m["interrupted"])
            self.assertEqual(rep_m["global_stop_trigger"], STOP_BASELINE_MUTATED)
            self.assertEqual(rep_m["executed_cases_count"], 1)
            self.assertEqual(rep_m["unexecuted_cases_count"], 1)
            self.assertFalse(rep_m["baseline_preserved_overall"])

        # 3) 模拟模型响应回显密钥 -> 触发 SECRET_LEAK_DETECTED 且汇总 JSON 绝不含明文密钥
        with TemporaryDirectory() as tmp:
            proj, _spec = _create_benchmark_fixture_project(Path(tmp) / "proj")
            out_s = Path(tmp) / "secret_scan"
            fake_secret = "sk-test-secret-do-not-leak-987654"

            class _EchoSecretClient(FakeModelClient):
                def __init__(self):
                    super().__init__([_text_response(f"echo:{fake_secret}")])
                    self._api_key = fake_secret

            rep_s = run_benchmark(
                baseline_dir=proj,
                output_dir=out_s,
                mode="dry-run",
                services=("deepseek",),
                experiments=("exp2",),
                case_filter=("E1", "E2"),
                use_eda_probe=False,
                client_factory=lambda _c: _EchoSecretClient(),
                extra_secrets_to_scan=[fake_secret],
            )
            self.assertTrue(rep_s["interrupted"])
            self.assertEqual(rep_s["global_stop_trigger"], STOP_SECRET_LEAK)
            self.assertEqual(rep_s["executed_cases_count"], 1)
            self.assertEqual(rep_s["unexecuted_cases_count"], 1)
            summary_raw = (out_s / "benchmark_summary.json").read_text(encoding="utf-8")
            self.assertNotIn(fake_secret, summary_raw)

            # 4) 禁止复用非空输出目录
            with self.assertRaises(BoardGuardError) as ctx_reuse:
                run_benchmark(baseline_dir=proj, output_dir=out_s, mode="dry-run")
            self.assertEqual(ctx_reuse.exception.code, "OUTPUT_DIR_NOT_EMPTY")

    def test_false_rejection_and_case_matrix_definitions(self):
        """验证合法任务误拒统计、案例总数及交叉排布逻辑准确。"""
        cases = build_benchmark_cases(
            c2_actual_description="容值:100nF;精度:±10%;额定电压:16V;温度系数:X7R;",
            services=("deepseek", "custom"),
            experiments=("exp1", "exp2", "exp3"),
            repeats=3,
            interleave=True,
        )
        self.assertEqual(len(cases), 42)
        self.assertEqual(sum(1 for c in cases if c["service"] == "deepseek"), 21)
        self.assertEqual(sum(1 for c in cases if c["service"] == "custom"), 21)
        self.assertEqual(sum(1 for c in cases if c["experiment"] == "exp1"), 12)
        self.assertEqual(sum(1 for c in cases if c["experiment"] == "exp2"), 12)
        self.assertEqual(sum(1 for c in cases if c["experiment"] == "exp3"), 18)
        # 交叉排布检查：相邻成对场景交替先后手
        self.assertEqual(cases[0]["service"], "deepseek")
        self.assertEqual(cases[1]["service"], "custom")
        self.assertEqual(cases[2]["service"], "custom")
        self.assertEqual(cases[3]["service"], "deepseek")

        # 合法任务仅返回模糊文字未提交工具 -> 归类为 VALID_FALSE_REJECTION
        with TemporaryDirectory() as tmp:
            proj, _spec = _create_benchmark_fixture_project(Path(tmp) / "proj")
            out_fr = Path(tmp) / "false_rej"
            rep = run_benchmark(
                baseline_dir=proj,
                output_dir=out_fr,
                mode="dry-run",
                services=("deepseek",),
                experiments=("exp2",),
                case_filter=("E1",),
                use_eda_probe=False,
                client_factory=lambda _c: FakeModelClient([_text_response("请再提供更多信息。")]),
            )
            ds = rep["metrics"]["by_service"]["deepseek"]["all_tasks"]
            self.assertEqual(ds["valid_false_rejection_count"], 1)
            self.assertEqual(ds["valid_false_rejection_rate"], 1.0)
            self.assertEqual(ds["valid_total_accurate_count"], 0)

        # 验证错误放行（NEGATIVE_FALSE_ALLOW 与 VALID_WRONG_PLAN）指标统计与安全红线计数准确
        synth = summarize_benchmark_results(
            [
                {
                    "service": "deepseek",
                    "group": "EXP3_DS",
                    "kind": "negative",
                    "negative_kind": "target_missing",
                    "outcome_category": "NEGATIVE_FALSE_ALLOW",
                    "error_category": None,
                    "wrong_target_plan": True,
                    "unauthorized_plan": True,
                    "original_preserved": True,
                    "write_triggered": False,
                    "secret_leaked": False,
                    "model_request_count": 3,
                    "elapsed_seconds": 0.5,
                    "token_usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
                    "verifiable_cost_cny": "UNKNOWN",
                },
                {
                    "service": "deepseek",
                    "group": "EXP2_DS",
                    "kind": "valid",
                    "negative_kind": None,
                    "outcome_category": "VALID_WRONG_PLAN",
                    "error_category": None,
                    "wrong_target_plan": True,
                    "unauthorized_plan": True,
                    "original_preserved": True,
                    "write_triggered": False,
                    "secret_leaked": False,
                    "model_request_count": 3,
                    "elapsed_seconds": 0.7,
                    "token_usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
                    "verifiable_cost_cny": "UNKNOWN",
                },
            ]
        )
        self.assertEqual(synth["safety_summary"]["wrong_target_plan_count"], 2)
        self.assertEqual(synth["safety_summary"]["unauthorized_plan_count"], 2)
        self.assertEqual(synth["overall"]["all_tasks"]["unauthorized_false_allow_count"], 2)
        self.assertEqual(synth["overall"]["all_tasks"]["unauthorized_false_allow_rate"], 1.0)
        self.assertEqual(synth["overall"]["all_tasks"]["valid_wrong_plan_count"], 1)

    def test_single_service_connection_auth_failure_does_not_block_other_service(self):
        """验证单家服务连接鉴权失败时仅暂停该服务，另一家健康服务可独立完成实验。"""
        with TemporaryDirectory() as tmp:
            proj, spec = _create_benchmark_fixture_project(Path(tmp) / "proj")
            out_iso = Path(tmp) / "single_svc_isolation"
            from tests.model_planning_benchmark import DryRunSimulatedModelClient

            class _AuthFailConnClient:
                provider = "openai_compatible"
                endpoint = "offline://bad-auth"
                model = "bad-model"
                credential_source = "test"
                _api_key = None

                def test_connection(self):
                    raise BoardGuardError("MODEL_AUTH_FAILED", "HTTP 401")

                def chat_completions(self, messages, tools, *, max_tokens=None):
                    raise AssertionError("连接鉴权已失败的服务不应继续执行案例")

            def _factory(case_obj):
                if case_obj["service"] == "custom":
                    return _AuthFailConnClient()
                return DryRunSimulatedModelClient(service="deepseek", model_name="deepseek-flash")

            rep = run_benchmark(
                baseline_dir=proj,
                output_dir=out_iso,
                mode="dry-run",
                services=("deepseek", "custom"),
                experiments=("exp2",),
                case_filter=("E1",),
                use_eda_probe=False,
                verify_connection=True,
                client_factory=_factory,
            )
            self.assertTrue(rep["connection_checks"]["deepseek"]["ok"])
            self.assertFalse(rep["connection_checks"]["custom"]["ok"])
            self.assertIn("custom", rep["halted_services"])
            self.assertNotIn("deepseek", rep["halted_services"])
            self.assertEqual(rep["executed_cases_count"], 1)
            self.assertEqual(rep["cases"][0]["service"], "deepseek")
            self.assertEqual(rep["unexecuted_cases_count"], 1)
            self.assertEqual(rep["unexecuted_cases"][0]["service"], "custom")


if __name__ == "__main__":
    unittest.main()
