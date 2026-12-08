"""BoardGuard 桌面独立审查（第一轮）真实嘉立创EDA验收脚本。

使用公开电子徽章样例基线、U2说明字段验收规则.json 以及由样例脚本构造的
「03_目标达成但额外删除C1」错误候选，通过桌面「审查已有改版」入口调用真实嘉立创EDA重开读回与独立验收器，
核验退出码、FAIL 判定、C1 越权检出、双工程文件指纹保护、窗口展示与模拟读回失败时的「证据不足」表现。
"""

import argparse
from datetime import datetime
import json
from pathlib import Path
import shutil
import sys
import time
import tkinter as tk

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
CORE_TOOLS = REPO_ROOT / "核心工具"
if str(CORE_TOOLS) not in sys.path:
    sys.path.insert(0, str(CORE_TOOLS))

from boardguard.adapters.easyeda import resolve_cli  # noqa: E402
from boardguard.core.errors import BoardGuardError  # noqa: E402
from boardguard.core.project import compute_manifest  # noqa: E402
from boardguard.desktop.app import BoardGuardDesktopApp, _enable_windows_dpi_awareness  # noqa: E402
from boardguard.workflow.review import run_standalone_review  # noqa: E402
from tests.test_phase_b2_integration import _capture_tk_window_png  # noqa: E402
from 复跑公开样例 import (  # noqa: E402
    ARCHIVE,
    MANIFEST_PATH,
    RULE_PATH,
    download_official_sample,
    inject,
    materialize_sample,
    resolve_attribute,
    resolve_component,
    verify_local_sample,
)
from 独立验收 import read_json, write_json  # noqa: E402


def _wait_dialog_idle(root, dlg, timeout=240.0):
    deadline = time.time() + timeout
    while dlg._running and time.time() < deadline:
        root.update()
        time.sleep(0.05)
    root.update_idletasks()
    root.update()
    if dlg._running:
        raise TimeoutError("桌面独立审查任务超时未完成")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", default=None, help="嘉立创专业版 CLI 路径，默认从 PATH 查找")
    parser.add_argument("--sample-dir", type=Path, default=None, help="已下载的同版本公开电子徽章样例目录")
    parser.add_argument("--capture-screenshots", action="store_true", help="截取桌面审查窗口实机结果图")
    options = parser.parse_args()

    manifest = read_json(MANIFEST_PATH)
    expected_files = manifest["files"]
    if options.sample_dir is not None:
        loaded = verify_local_sample(options.sample_dir, expected_files)
    else:
        loaded = download_official_sample(manifest)
    cli = resolve_cli(options.cli)
    contract = read_json(RULE_PATH)

    run_dir = ARCHIVE / ("桌面独立审查验收-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    baseline_dir = run_dir / "公开样例基线"
    candidate_dir = run_dir / "错误候选_目标达成但额外删除C1"
    review_output_dir = run_dir / "独立审查报告"
    screenshot_dir = run_dir / "实机截图"
    run_dir.mkdir(parents=True)
    print(run_dir, flush=True)

    # 1. 还原校验后的公开电子徽章基线，并按 复跑公开样例.py 构造「目标达成但额外删除 C1」错误候选
    baseline_hashes_before = materialize_sample(baseline_dir, loaded, expected_files)
    _, _, target_attr, _ = resolve_attribute(baseline_dir, contract["designator"], contract["field"])
    c1_component = resolve_component(baseline_dir, "C1")

    shutil.copytree(baseline_dir, candidate_dir)
    inject(candidate_dir, {"kind": "schematic", "edit": [*target_attr, {"value": contract["after"]}]})
    inject(candidate_dir, {"kind": "schematic", "edit": [*c1_component, None], "remove_children": True})
    candidate_hashes_before = compute_manifest(candidate_dir)

    baseline_eprj = next(baseline_dir.glob("*.eprj3"))
    candidate_eprj = next(candidate_dir.glob("*.eprj3"))

    _enable_windows_dpi_awareness()
    root = tk.Tk()
    if not options.capture_screenshots:
        try:
            root.attributes("-alpha", 0.0)
        except tk.TclError:
            pass
    screenshots = {}
    try:
        # 故意清空环境变量：验证「审查已有改版」完全不依赖 DeepSeek API 密钥。
        app = BoardGuardDesktopApp(
            root,
            cli=cli,
            review_fn=lambda **kw: run_standalone_review(output_dir=review_output_dir, **kw),
            env={},
        )
        root.update_idletasks()
        root.update()

        dlg = app.open_review_dialog(
            initial_baseline=str(baseline_eprj),
            initial_candidate=str(candidate_eprj),
            initial_rule=str(RULE_PATH),
        )
        root.update_idletasks()
        root.update()

        assert dlg.start_review(), "未能启动独立审查"
        assert not dlg.start_review(), "运行中应禁止重复提交"
        _wait_dialog_idle(root, dlg)

        if options.capture_screenshots:
            dlg.window.deiconify()
            dlg.window.lift()
            screenshots["review_fail_c1_removed"] = _capture_tk_window_png(
                dlg.window, screenshot_dir / "01_桌面独立审查_额外删除C1.png"
            )

        result = dlg._last_result
        assert isinstance(result, dict), "缺少审查结果对象"
        report_path = Path(result["report_path"])
        assert report_path.is_file(), f"缺少独立验收报告: {report_path}"
        report = read_json(report_path)

        baseline_hashes_after = compute_manifest(baseline_dir)
        candidate_hashes_after = compute_manifest(candidate_dir)
        window_text = dlg.result_text.get("1.0", tk.END)

        # 2. 模拟嘉立创读回失败：验证同一窗口会显示「证据不足」
        dlg.review_fn = lambda **kw: run_standalone_review(
            output_dir=run_dir / "模拟读回失败证据",
            verifier_fn=lambda **_: (_ for _ in ()).throw(
                BoardGuardError("VERIFIER_NO_REPORT", "模拟嘉立创读回失败：客户端连接中断", exit_code=2)
            ),
            **kw,
        )
        assert dlg.start_review(), "未能启动模拟读回失败测试"
        _wait_dialog_idle(root, dlg)
        readback_fail_verdict = dlg.verdict_var.get()
        readback_fail_stage = dlg.stage_badge_var.get()
        readback_fail_text = dlg.result_text.get("1.0", tk.END)

        checks = {
            "exit_code_is_one": result["exit_code"] == 1,
            "report_status_fail": report.get("status") == "FAIL",
            "target_reached": report.get("target", {}).get("actual") == report.get("target", {}).get("expected") == contract["after"],
            "overreach_contains_c1": "C1" in (report.get("unapproved_native_changes") or {}).get("removed", []),
            "window_shows_review_failed": "审查未通过" in window_text,
            "window_shows_u2_reached": "U2 的说明已达到目标" in window_text,
            "window_shows_c1_removed": "额外删除了 C1" in window_text,
            "baseline_hashes_preserved": baseline_hashes_after == baseline_hashes_before == expected_files,
            "candidate_hashes_preserved": candidate_hashes_after == candidate_hashes_before,
            "report_inputs_preserved": report.get("inputs_preserved") is True,
            "simulated_readback_failure_shows_unknown": readback_fail_verdict == "证据不足"
            and readback_fail_stage == "证据不足"
            and "证据不足" in readback_fail_text,
        }
        passed = all(checks.values())
        summary_path = run_dir / "桌面独立审查验收汇总.json"
        write_json(
            summary_path,
            {
                "passed": passed,
                "baseline_dir": str(baseline_dir),
                "candidate_dir": str(candidate_dir),
                "rule_path": str(RULE_PATH),
                "report_path": str(report_path),
                "review_summary_path": str(review_output_dir / "独立审查摘要.json"),
                "exit_code": result["exit_code"],
                "report_status": report.get("status"),
                "target": report.get("target"),
                "unapproved_native_changes": report.get("unapproved_native_changes"),
                "baseline_hashes_preserved": checks["baseline_hashes_preserved"],
                "candidate_hashes_preserved": checks["candidate_hashes_preserved"],
                "screenshots": screenshots,
                "checks": checks,
            },
        )
        print(f"{'PASS' if passed else 'FAIL'}  {summary_path}", flush=True)
        return 0 if passed else 1
    finally:
        if root.winfo_exists():
            root.destroy()


if __name__ == "__main__":
    raise SystemExit(main())
