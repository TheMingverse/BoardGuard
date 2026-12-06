"""从嘉立创公开电子徽章样例复跑 BoardGuard 独立验收与小型回归检查。"""

import argparse
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from 独立验收 import read_json, resolve_attribute, schematic_issues, write_json
from 运行变更实验 import Client, hashes, inject, only, project_state, source


ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
ARCHIVE = REPO / "阶段零技术验证" / "运行归档"
MANIFEST_PATH = ROOT / "样例清单" / "公开电子徽章样例.json"
RULE_PATH = ROOT / "规则样例" / "U2说明字段验收规则.json"
WRITE_SCRIPT = ROOT / "修改原理图属性.js"
VERIFIER_SCRIPT = ROOT / "独立验收.py"


class SampleError(RuntimeError):
    """公开样例获取或校验失败。"""


def sha256_bytes(data):
    return sha256(data).hexdigest()


def verify_local_sample(sample_dir, expected_files):
    root = sample_dir.resolve()
    if not root.is_dir():
        raise SampleError(f"本地样例目录不存在: {root}")
    loaded = {}
    errors = []
    for rel_path, expected_hash in expected_files.items():
        file_path = root / Path(rel_path)
        if not file_path.is_file() or not file_path.resolve().is_relative_to(root):
            errors.append(f"{rel_path}: 文件缺失")
            continue
        raw = file_path.read_bytes()
        actual_hash = sha256_bytes(raw)
        if actual_hash != expected_hash:
            errors.append(f"{rel_path}: SHA-256 不匹配（期望 {expected_hash}，实际 {actual_hash}）")
            continue
        loaded[rel_path] = raw
    if errors:
        raise SampleError("本地样例校验失败，已在调用嘉立创前停止:\n" + "\n".join(errors))
    return loaded


def download_official_sample(manifest):
    raw_base = manifest["raw_base_url"].rstrip("/")
    loaded = {}
    errors = []
    for rel_path, expected_hash in manifest["files"].items():
        url = f"{raw_base}/{quote(rel_path, safe='/')}"
        request = Request(url, headers={"User-Agent": "BoardGuard/1.0"})
        try:
            with urlopen(request, timeout=30) as response:
                raw = response.read()
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            raise SampleError(
                f"下载公开样例失败 ({rel_path}): {url} -> {exc}\n"
                "可从官方固定提交手动下载这 5 个文件后，使用 --sample-dir 指定本地目录复跑。"
            ) from exc
        actual_hash = sha256_bytes(raw)
        if actual_hash != expected_hash:
            errors.append(f"{rel_path}: SHA-256 不匹配（期望 {expected_hash}，实际 {actual_hash}）")
            continue
        loaded[rel_path] = raw
    if errors:
        raise SampleError("下载的公开样例校验失败，已在调用嘉立创前停止:\n" + "\n".join(errors))
    return loaded


def materialize_sample(target_dir, loaded_files, expected_files):
    for rel_path, raw in loaded_files.items():
        destination = target_dir / Path(rel_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(raw)
    actual_hashes = hashes(target_dir)
    if actual_hashes != expected_files:
        raise SampleError("写入工作基线目录后文件校验不匹配")
    return actual_hashes


def resolve_cli(cli_arg):
    if cli_arg:
        candidate = Path(cli_arg)
        if candidate.is_file():
            return str(candidate.resolve())
        found = shutil.which(cli_arg)
        if found:
            return found
        raise RuntimeError(f"指定的嘉立创 CLI 不可用: {cli_arg}")
    found = shutil.which("lceda-pro")
    if not found:
        raise RuntimeError("未在 PATH 中找到 lceda-pro，请安装嘉立创EDA专业版或通过 --cli 指定 lceda-pro.exe 路径")
    return found


def resolve_component(project, designator):
    _, _, _, _, records = project_state(project, "schematic")
    ref = only(
        body
        for (kind, _), (_, body) in records.items()
        if kind == "ATTR" and body.get("key") == "Designator" and body.get("value") == designator
    )
    parent = ref["parentId"]
    if ("COMPONENT", parent) not in records:
        raise ValueError(f"位号 {designator} 未关联有效器件")
    return "COMPONENT", parent


def native_modify_attribute(cli, project, designator, field, new_value, evidence_dir):
    evidence_dir.mkdir(parents=True, exist_ok=True)
    eprj_path = only(project.glob("*.eprj3"))
    _, _, sheet_uuid = source(project, "schematic")
    _, _, (attr_type, attr_id), old_body = resolve_attribute(project, designator, field)
    before_hashes = hashes(project)
    client = Client(cli, evidence_dir)
    session = client.call("native-edit-open", "open", "--path", eprj_path, "--headless", "true")
    session_id = session["sessionId"]
    if not session.get("headless") or Path(session["path"]).resolve() != eprj_path.resolve():
        raise RuntimeError("嘉立创 CLI 未按预期在隐藏会话打开独立副本")
    args_json = json.dumps(
        {"path": str(eprj_path), "uuid": sheet_uuid, "id": attr_id, "newValue": new_value},
        ensure_ascii=False,
    )
    invoke_result = None
    try:
        for attempt in range(5):
            name = "native-edit-write"
            try:
                invoke_result = client.call(
                    name,
                    "invoke",
                    "--session",
                    session_id,
                    "--code-file",
                    WRITE_SCRIPT,
                    "--args",
                    args_json,
                )
                break
            except RuntimeError as exc:
                if "Project not ready" not in str(exc) or attempt == 4:
                    raise
                for suffix in (".json", ".exit.txt"):
                    (evidence_dir / (name + suffix)).rename(evidence_dir / f"{name}-retry-{attempt + 1}{suffix}")
                sleep(1)
    finally:
        client.call("native-edit-close", "session", "close", "--session", session_id, "--destroy", "true")
    if not isinstance(invoke_result, dict) or invoke_result.get("ok") is not True or invoke_result.get("saved") is not True:
        raise RuntimeError(f"嘉立创原生修改保存未确认成功: {invoke_result}")
    after_hashes = hashes(project)
    changed_files = sorted(
        path for path in before_hashes.keys() | after_hashes.keys() if before_hashes.get(path) != after_hashes.get(path)
    )
    _, _, _, new_body = resolve_attribute(project, designator, field)
    return {
        "designator": designator,
        "field": field,
        "sheet_uuid": sheet_uuid,
        "attribute_key": [attr_type, attr_id],
        "before_z_index": old_body.get("zIndex"),
        "after_z_index": new_body.get("zIndex"),
        "invoke_result": invoke_result,
        "changed_files": changed_files,
        "evidence_dir": evidence_dir.name,
    }


def run_drc_merged_regression():
    """回归检查：同一条告警从只含 Q1 变为含 Q1 和 R6 时，识别 R6 为新增对象。"""
    before_probe = {
        "drc": [
            {
                "type": "warn",
                "rule": "ATTRMATCHCODE",
                "primitives": [{"name": "Q1($1I1)", "primitiveId": "q1-fixture", "sheet": "sheet-fixture"}],
            }
        ]
    }
    after_probe = {
        "drc": [
            {
                "type": "warn",
                "rule": "ATTRMATCHCODE",
                "primitives": [
                    {"name": "R6($1I18)", "primitiveId": "r6-fixture", "sheet": "sheet-fixture"},
                    {"name": "Q1($1I1)", "primitiveId": "q1-fixture", "sheet": "sheet-fixture"},
                ],
            }
        ]
    }
    before_counts = schematic_issues(before_probe)
    after_counts = schematic_issues(after_probe)
    new_issues = [json.loads(row) for row in sorted((after_counts - before_counts).elements())]
    passed = (
        len(before_probe["drc"]) == 1
        and len(after_probe["drc"]) == 1
        and len(new_issues) == 1
        and new_issues[0].get("rule") == "ATTRMATCHCODE"
        and len(new_issues[0].get("primitives", [])) == 1
        and new_issues[0]["primitives"][0].get("name", "").startswith("R6(")
    )
    return {
        "description": "同一条原理图告警从只含 Q1 变为含 Q1 和 R6 时识别 R6 为新增对象",
        "before_record_count": len(before_probe["drc"]),
        "after_record_count": len(after_probe["drc"]),
        "new_issues": new_issues,
        "passed": passed,
    }


def run_checksum_mismatch_regression(verified_baseline, manifest):
    """回归检查：样例校验值不匹配时，必须在调用嘉立创 CLI 之前停止。"""
    target_rel = "panel/Panel1.epan2"
    if target_rel not in manifest["files"]:
        target_rel = sorted(manifest["files"])[0]
    with TemporaryDirectory(prefix="BoardGuard-中文路径校验-") as tmp:
        tmp_dir = Path(tmp)
        tampered = shutil.copytree(verified_baseline, tmp_dir / "tampered-sample")
        target_file = tampered / Path(target_rel)
        target_file.write_bytes(target_file.read_bytes() + b"X")
        flag_file = tmp_dir / "cli-invoked.flag"
        sentinel = tmp_dir / "cli-sentinel.cmd"
        # 由 cmd 在执行时定位脚本所在目录，脚本内容本身只包含 ASCII。
        sentinel.write_bytes(b'@echo called > "%~dp0cli-invoked.flag"\r\n@exit /b 99\r\n')
        control = subprocess.run([str(sentinel)], capture_output=True, timeout=10)
        probe_works = control.returncode == 99 and flag_file.is_file()
        flag_file.unlink(missing_ok=True)
        command = [
            sys.executable,
            "-B",
            "-X",
            "utf8",
            str(Path(__file__).resolve()),
            "--sample-dir",
            str(tampered),
            "--cli",
            str(sentinel),
        ]
        process = subprocess.run(command, capture_output=True, encoding="utf-8", timeout=30)
        cli_invoked = flag_file.exists()
        combined = "\n".join(part for part in (process.stdout.strip(), process.stderr.strip()) if part)
        passed = (
            probe_works
            and process.returncode == 2
            and not cli_invoked
            and target_rel in combined
            and "SHA-256" in combined
        )
        return {
            "description": "在中文临时路径验证探针可用，样例校验不匹配时在调用嘉立创 CLI 之前停止",
            "tampered_file": target_rel,
            "exit_code": process.returncode,
            "probe_works": probe_works,
            "cli_invoked": cli_invoked,
            "message": combined,
            "passed": passed,
        }


def run_verifier(cli, baseline, candidate, rule, output_dir):
    command = [
        sys.executable,
        "-B",
        "-X",
        "utf8",
        str(VERIFIER_SCRIPT),
        "--baseline",
        str(baseline),
        "--candidate",
        str(candidate),
        "--contract",
        str(rule),
        "--output",
        str(output_dir),
        "--cli",
        str(cli),
    ]
    process = subprocess.run(command)
    report = read_json(output_dir / "验收报告.json")
    return process.returncode, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", default=None, help="嘉立创专业版 CLI 路径，默认从 PATH 查找 lceda-pro")
    parser.add_argument("--sample-dir", type=Path, default=None, help="已下载的同版本公开样例目录，省略时从官方来源下载")
    options = parser.parse_args()

    manifest = read_json(MANIFEST_PATH)
    contract = read_json(RULE_PATH)
    expected_files = manifest["files"]

    # 先校验（或下载并校验）公开样例，任何缺失或哈希不匹配都在调用嘉立创之前停止。
    try:
        if options.sample_dir is not None:
            sample_source = "local_sample_dir"
            sample_origin = str(options.sample_dir.resolve())
            loaded_files = verify_local_sample(options.sample_dir, expected_files)
        else:
            sample_source = "official_github_raw"
            sample_origin = manifest["raw_base_url"]
            loaded_files = download_official_sample(manifest)
    except SampleError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    try:
        cli = resolve_cli(options.cli)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    output = ARCHIVE / ("公开样例验收-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    baseline = output / "公开样例基线"
    candidates = output / "测试副本"
    candidates.mkdir(parents=True)
    baseline_hashes_before = materialize_sample(baseline, loaded_files, expected_files)
    print(output, flush=True)

    # 动态解析目标属性和 C1 器件内部 ID（不硬编码内部 ID）。
    _, _, target_attr, _ = resolve_attribute(baseline, contract["designator"], contract["field"])
    c1_component = resolve_component(baseline, "C1")

    # 1. 脚本构造的合规候选
    script_compliant = shutil.copytree(baseline, candidates / "01_脚本构造合规")
    inject(script_compliant, {"kind": "schematic", "edit": [*target_attr, {"value": contract["after"]}]})

    # 2. 嘉立创修改并保存的合规候选（仅操作独立副本，写完立即关闭会话）
    native_compliant = shutil.copytree(baseline, candidates / "02_嘉立创原生保存合规")
    native_write = native_modify_attribute(
        cli,
        native_compliant,
        contract["designator"],
        contract["field"],
        contract["after"],
        output / "02_嘉立创原生写入证据",
    )

    # 3. 完成目标，同时额外删掉 C1（脚本构造）
    overreach_delete_c1 = shutil.copytree(script_compliant, candidates / "03_目标达成但额外删除C1")
    inject(overreach_delete_c1, {"kind": "schematic", "edit": [*c1_component, None], "remove_children": True})

    # 4. 候选仍是基线
    unmodified_baseline = baseline

    # 5. 合规候选另有受保护的 PCB 文件变化（故障注入：向 .epcb2 末尾追加换行）
    pcb_tampered = shutil.copytree(script_compliant, candidates / "05_合规但受保护PCB变化")
    pcb_file = source(pcb_tampered, "pcb")[0]
    pcb_rel = pcb_file.relative_to(pcb_tampered).as_posix()
    pcb_file.write_bytes(pcb_file.read_bytes() + b"\n")

    case_specs = [
        (
            "01_脚本构造合规",
            script_compliant,
            "PASS",
            "script_constructed",
            "由脚本向校验基线副本追加 U2.Description 目标记录构造",
        ),
        (
            "02_嘉立创原生保存合规",
            native_compliant,
            "PASS",
            "easyeda_native_save",
            "由嘉立创EDA专业版在独立副本上执行官方修改并保存接口生成，关闭会话后再由独立验收器重开读回",
        ),
        (
            "03_目标达成但额外删除C1",
            overreach_delete_c1,
            "FAIL",
            "script_constructed",
            "在脚本构造的合规副本上额外注入删除 C1 器件及其子属性故障",
        ),
        (
            "04_候选仍为基线",
            unmodified_baseline,
            "FAIL",
            "unmodified_baseline",
            "直接使用未修改的校验基线作为候选",
        ),
        (
            "05_合规但受保护PCB变化",
            pcb_tampered,
            "FAIL",
            "script_constructed_fault_injection",
            f"在脚本构造的合规副本上向受保护文件 {pcb_rel} 末尾追加一个换行符作故障注入",
        ),
    ]

    reports = {}
    for label, candidate_dir, expected, construction, note in case_specs:
        case_output = output / label
        exit_code, report = run_verifier(cli, baseline, candidate_dir, RULE_PATH, case_output)
        entry = {
            "expected": expected,
            "actual": report.get("status"),
            "exit_code": exit_code,
            "construction": construction,
            "construction_note": note,
            "inputs_preserved": report.get("inputs_preserved"),
            "report": str(Path(label) / "验收报告.json"),
            "detail": report,
        }
        if label == "02_嘉立创原生保存合规":
            entry["native_write"] = native_write
        reports[label] = entry

    regressions = {
        "drc_merged_object_diff": run_drc_merged_regression(),
        "sample_checksum_mismatch_stops_before_cli": run_checksum_mismatch_regression(baseline, manifest),
    }

    baseline_hashes_after = hashes(baseline)
    baseline_preserved = baseline_hashes_after == expected_files
    sample_dir_preserved = None
    if options.sample_dir is not None:
        try:
            verify_local_sample(options.sample_dir, expected_files)
            sample_dir_preserved = True
        except SampleError:
            sample_dir_preserved = False

    expected_field_change = {
        "fields": [[contract["designator"], contract["field"], contract["before"], contract["after"]]]
    }
    expected_z_metadata = (
        {"zIndex": [native_write["before_z_index"], native_write["after_z_index"]]}
        if native_write["before_z_index"] != native_write["after_z_index"]
        else {}
    )

    c1 = reports["01_脚本构造合规"]
    c2 = reports["02_嘉立创原生保存合规"]
    c3 = reports["03_目标达成但额外删除C1"]
    c4 = reports["04_候选仍为基线"]
    c5 = reports["05_合规但受保护PCB变化"]

    case_checks = {
        "01_脚本构造合规": (
            c1["actual"] == "PASS"
            and c1["exit_code"] == 0
            and c1["inputs_preserved"] is True
            and c1["detail"]["target"]["actual"] == contract["after"]
            and c1["detail"]["findings"] == []
            and c1["detail"]["native_changes"] == expected_field_change
            and c1["detail"]["unapproved_native_changes"] == {}
            and c1["detail"]["changed_protected_files"] == []
            and c1["detail"]["new_schematic_drc_issues"] == []
        ),
        "02_嘉立创原生保存合规": (
            c2["actual"] == "PASS"
            and c2["exit_code"] == 0
            and c2["inputs_preserved"] is True
            and native_write["invoke_result"] == {"ok": True, "saved": True}
            and c2["detail"]["target"]["actual"] == contract["after"]
            and c2["detail"]["findings"] == []
            and c2["detail"]["native_changes"] == expected_field_change
            and c2["detail"]["unapproved_native_changes"] == {}
            and c2["detail"]["changed_protected_files"] == []
            and c2["detail"]["new_schematic_drc_issues"] == []
            and c2["detail"]["target_save_metadata"] == expected_z_metadata
        ),
        "03_目标达成但额外删除C1": (
            c3["actual"] == "FAIL"
            and c3["exit_code"] == 1
            and c3["inputs_preserved"] is True
            and c3["detail"]["target"]["actual"] == contract["after"]
            and "发现未授权变更" in c3["detail"]["findings"]
            and c3["detail"]["unapproved_native_changes"] == {"removed": ["C1"]}
        ),
        "04_候选仍为基线": (
            c4["actual"] == "FAIL"
            and c4["exit_code"] == 1
            and c4["inputs_preserved"] is True
            and c4["detail"]["target"]["actual"] == contract["before"]
            and c4["detail"]["target"]["expected"] == contract["after"]
            and "目标未达成" in c4["detail"]["findings"]
        ),
        "05_合规但受保护PCB变化": (
            c5["actual"] == "FAIL"
            and c5["exit_code"] == 1
            and c5["inputs_preserved"] is True
            and c5["detail"]["target"]["actual"] == contract["after"]
            and "发现未授权变更" in c5["detail"]["findings"]
            and c5["detail"]["changed_protected_files"] == [pcb_rel]
        ),
    }

    for label, ok in case_checks.items():
        reports[label]["expectation_met"] = ok

    passed = (
        all(case_checks.values())
        and all(item["passed"] for item in regressions.values())
        and baseline_preserved
        and (sample_dir_preserved is not False)
    )

    summary = {
        "passed": passed,
        "cli": cli,
        "sample_source": sample_source,
        "sample_origin": sample_origin,
        "sample_manifest": manifest,
        "rule_path": str(RULE_PATH.relative_to(REPO).as_posix()),
        "baseline_hashes_before": baseline_hashes_before,
        "baseline_hashes_after": baseline_hashes_after,
        "baseline_preserved": baseline_preserved,
        "sample_dir_preserved": sample_dir_preserved,
        "cases": reports,
        "regressions": regressions,
    }
    summary_path = output / "公开样例验收汇总.json"
    write_json(summary_path, summary)
    print(f"{'PASS' if passed else 'FAIL'}  {summary_path}", flush=True)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
