"""BoardGuard A 阶段真实嘉立创EDA集成测试：按 CLI 完整走通两步查询、计划、确认、白名单写入与独立验收。"""

import argparse
from datetime import datetime
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
CORE_TOOLS = REPO_ROOT / "核心工具"
if str(CORE_TOOLS) not in sys.path:
    sys.path.insert(0, str(CORE_TOOLS))

from boardguard.adapters.easyeda import resolve_cli  # noqa: E402
from boardguard.core.project import compute_manifest  # noqa: E402
from 复跑公开样例 import (  # noqa: E402
    ARCHIVE,
    MANIFEST_PATH,
    download_official_sample,
    materialize_sample,
    verify_local_sample,
)
from 独立验收 import read_json, write_json  # noqa: E402


def _run_cli(args):
    command = [sys.executable, "-B", "-X", "utf8", "-m", "boardguard", *args]
    proc = subprocess.run(command, cwd=str(REPO_ROOT), capture_output=True, encoding="utf-8", timeout=240)
    payload = json.loads(proc.stdout)
    return proc.returncode, payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", default=None, help="嘉立创专业版 CLI 路径，默认从 PATH 查找")
    parser.add_argument("--sample-dir", type=Path, default=None, help="已下载的同版本公开电子徽章样例目录")
    parser.add_argument("--designator", default="R1", help="集成测试选用的非 U2 目标位号，默认 R1")
    options = parser.parse_args()

    manifest = read_json(MANIFEST_PATH)
    expected_files = manifest["files"]
    if options.sample_dir is not None:
        loaded = verify_local_sample(options.sample_dir, expected_files)
    else:
        loaded = download_official_sample(manifest)
    cli = resolve_cli(options.cli)

    run_dir = ARCHIVE / ("A阶段集成测试-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    run_dir.mkdir(parents=True)
    task_dir = run_dir / "任务证据"
    print(run_dir, flush=True)

    with TemporaryDirectory(prefix="BoardGuard-A阶段原件-") as tmp:
        original_project = Path(tmp) / "public-badge-original"
        materialize_sample(original_project, loaded, expected_files)
        original_before = compute_manifest(original_project)

        designator = options.designator
        suffix = " [BoardGuard Phase-A Integration]"
        user_task = f"只把原理图器件 {designator} 的说明字段（Description）末尾追加 {suffix}，其他内容保持原样。"

        # 1. 初始化任务
        rc_init, out_init = _run_cli(
            [
                "init-task",
                "--project",
                str(original_project),
                "--task",
                user_task,
                "--model",
                "phase-a-integration-harness",
                "--task-dir",
                str(task_dir),
                "--cli",
                cli,
            ]
        )
        assert rc_init == 0 and out_init["ok"], f"init-task 失败: {out_init}"

        # 2. 只读查询 1：按位号查找器件（不含内部 ID 先验，也不泄露 Description 值）
        rc_q1, out_q1 = _run_cli(["find-component", "--task-dir", str(task_dir), "--designator", designator])
        assert rc_q1 == 0 and out_q1["ok"], f"find-component 失败: {out_q1}"
        comp_id = out_q1["result"]["component_id"]
        assert "current_value" not in out_q1["result"] and "attribute_id" not in out_q1["result"]

        # 3. 只读查询 2：使用步骤 2 返回的 component_id 查询 Description 及真实嘉立创网表原值
        rc_q2, out_q2 = _run_cli(
            [
                "get-attribute",
                "--task-dir",
                str(task_dir),
                "--component-id",
                comp_id,
                "--field",
                "Description",
                "--cli",
                cli,
            ]
        )
        assert rc_q2 == 0 and out_q2["ok"], f"get-attribute 失败: {out_q2}"
        assert out_q2["result"]["value_source"] == "easyeda_native_and_source"
        current_value = out_q2["result"]["current_value"]
        assert isinstance(current_value, str) and current_value.strip()

        # 4. 生成结构化计划
        new_value = current_value + suffix
        rc_plan, out_plan = _run_cli(["create-plan", "--task-dir", str(task_dir), "--new-value", new_value])
        assert rc_plan == 0 and out_plan["ok"], f"create-plan 失败: {out_plan}"
        plan_sha = out_plan["plan"]["plan_sha256"]

        # 负例门禁检查：未确认前不得执行
        rc_blocked, out_blocked = _run_cli(["execute-and-verify", "--task-dir", str(task_dir), "--cli", cli])
        assert rc_blocked == 1 and out_blocked["error_code"] == "PLAN_NOT_CONFIRMED", f"未确认门禁失效: {out_blocked}"

        # 5. 模拟用户确认并冻结契约
        rc_confirm, out_confirm = _run_cli(
            [
                "confirm-plan",
                "--task-dir",
                str(task_dir),
                "--confirmed-by",
                "integration-tester",
                "--plan-sha256",
                plan_sha,
                "--note",
                f"确认仅修改 {designator}.Description",
            ]
        )
        assert rc_confirm == 0 and out_confirm["ok"], f"confirm-plan 失败: {out_confirm}"

        # 6. 白名单执行并由独立验收器重开复验
        rc_exec, out_exec = _run_cli(["execute-and-verify", "--task-dir", str(task_dir), "--cli", cli])
        assert rc_exec == 0 and out_exec["ok"] and out_exec["overall_status"] == "PASS", f"execute-and-verify 失败: {out_exec}"

        original_after = compute_manifest(original_project)
        assert original_after == original_before == expected_files, "原件文件在集成测试期间被修改"

        audit = read_json(task_dir / "07_audit_summary.json")
        checks = {
            "overall_pass": audit["overall_status"] == "PASS",
            "verification_pass": audit["verification"]["status"] == "PASS",
            "target_reached": audit["verification"]["target"]["actual"] == new_value,
            "no_unapproved_changes": audit["verification"]["unapproved_native_changes"] == {},
            "no_protected_file_changes": audit["verification"]["changed_protected_files"] == [],
            "no_new_drc_issues": audit["verification"]["new_schematic_drc_issues"] == [],
            "native_write_saved": audit["native_write"]["invoke_result"] == {"ok": True, "saved": True},
            "original_preserved": audit["original_preserved"] is True and original_after == expected_files,
            "candidate_matches_report": audit["candidate_matches_verified_report"] is True,
            "ordered_tool_calls_recorded": [c["step"] for c in audit["tool_calls"]]
            == [
                "init-task",
                "find-component",
                "get-attribute",
                "create-plan",
                "execute-and-verify",
                "confirm-plan",
                "execute-and-verify",
            ],
            "unconfirmed_attempt_blocked": audit["tool_calls"][4]["ok"] is False
            and audit["tool_calls"][4]["error"]["error_code"] == "PLAN_NOT_CONFIRMED",
        }
        passed = all(checks.values())
        report_path = run_dir / "集成测试汇总.json"
        write_json(
            report_path,
            {
                "passed": passed,
                "designator": designator,
                "checks": checks,
                "audit_summary": str(task_dir / "07_audit_summary.json"),
                "verification_report": audit["verification"]["report_path"],
            },
        )
        print(f"{'PASS' if passed else 'FAIL'}  {report_path}", flush=True)
        return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
