"""生成三个对照副本，用真实嘉立创编辑器读回并核对验收结果。"""

from datetime import datetime
from pathlib import Path
import shutil
import subprocess
import sys

from 独立验收 import read_json, resolve_attribute, write_json
from 运行变更实验 import inject


def main():
    root = Path(__file__).resolve().parent
    phase0 = root.parent / "阶段零技术验证"
    archive = phase0 / "运行归档"
    baseline = archive / "标准变更实验-20261206-113210-762169" / "baseline"
    value_candidate = archive / "R6原生写入-20261206-123844-481138" / "candidate"
    badge_run = archive / "U2跨工程定位与写入-20261206-182837-727514"
    output = archive / ("A阶段独立验收样例-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    candidates = output / "测试副本"
    candidates.mkdir(parents=True)
    description_rule = root / "规则样例" / "R6说明字段验收规则.json"
    value_rule = root / "规则样例" / "R6标注验收规则.json"
    contract = read_json(description_rule)
    _, _, target, _ = resolve_attribute(baseline, contract["designator"], contract["field"])
    authorized = shutil.copytree(baseline, candidates / "修改说明")
    inject(authorized, {"kind": "schematic", "edit": [*target, {"value": contract["after"]}]})
    overreach = shutil.copytree(authorized, candidates / "修改说明并额外删件")
    inject(overreach, read_json(phase0 / "实验配置" / "预设变更用例.json")["delete"])
    badge_plan = read_json(badge_run / "evidence" / "edit-plan.json")
    badge_rule = output / "U2说明字段验收规则.json"
    write_json(badge_rule, {"version": 1, "designator": "U2", "field": "Description",
                            "before": badge_plan["from"], "after": badge_plan["to"]})
    cases = [
        ("T1合规_脚本对照", baseline, authorized, description_rule, "PASS"),
        ("T1合规_U2原生保存", badge_run / "official-sample", badge_run / "candidate", badge_rule, "PASS"),
        ("T2额外删除C1", baseline, overreach, description_rule, "FAIL"),
        ("T3目标未达成", baseline, baseline, description_rule, "FAIL"),
        ("附加回归_R6标注告警", baseline, value_candidate, value_rule, "FAIL"),
    ]
    print(output, flush=True)
    reports = {}
    for label, reference, candidate, rule, expected in cases:
        folder = output / label
        command = [sys.executable, "-B", "-X", "utf8", str(root / "独立验收.py"),
                   "--baseline", str(reference), "--candidate", str(candidate),
                   "--contract", str(rule), "--output", str(folder)]
        process = subprocess.run(command)
        report = read_json(folder / "验收报告.json")
        reports[label] = {"expected": expected, "actual": report["status"], "exit_code": process.returncode,
                          "inputs_preserved": report.get("inputs_preserved"), "detail": report,
                          "report": str(Path(label) / "验收报告.json")}
    passed = (
        all(row["actual"] == row["expected"] and row["inputs_preserved"]
            and row["exit_code"] == (0 if row["expected"] == "PASS" else 1)
            for row in reports.values())
        and reports["T2额外删除C1"]["detail"]["unapproved_native_changes"].get("removed") == ["C1"]
        and "目标未达成" in reports["T3目标未达成"]["detail"]["findings"]
        and reports["T1合规_U2原生保存"]["detail"]["target_save_metadata"] == {"zIndex": [134, 54]}
        and reports["附加回归_R6标注告警"]["detail"]["findings"] == ["出现新增原理图规则问题"]
        and any(issue["rule"] == "ATTRMATCHCODE" and issue["primitives"][0]["name"].startswith("R6(")
                for issue in reports["附加回归_R6标注告警"]["detail"]["new_schematic_drc_issues"])
    )
    write_json(output / "验收样例汇总.json", {"passed": passed, "cases": reports})
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
