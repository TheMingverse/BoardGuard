"""复用 Phase 0 已验证的嘉立创EDA专业版 CLI 会话、受限写入与独立验收器。"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import sleep

from boardguard.core.contract import OPERATION_WHITELIST
from boardguard.core.errors import BoardGuardError
from boardguard.core.project import validate_schematic_probe_payload
from boardguard.core.paths import (
    INTERNAL_VERIFY_FLAG,
    ensure_runtime_import_paths,
    get_resource_root,
    get_verifier_script,
    get_write_script,
    is_frozen,
    subprocess_no_window_kwargs,
    subprocess_utf8_env,
)

REPO_ROOT = get_resource_root()
ensure_runtime_import_paths()

from 独立验收 import read_json, resolve_attribute  # noqa: E402
from 运行变更实验 import Client, hashes, only, source  # noqa: E402

WRITE_SCRIPT = get_write_script()
VERIFIER_SCRIPT = get_verifier_script()

# 严格映射白名单操作到仓库内固定脚本，绝不接受模型生成的脚本或命令。
_WHITELIST_SCRIPTS = {
    "update_schematic_description": get_write_script,
}


def resolve_cli(cli_arg=None):
    """查找并返回可用的嘉立创EDA专业版 CLI 路径。"""
    if cli_arg:
        candidate = Path(cli_arg)
        if candidate.is_file():
            return str(candidate.resolve())
        found = shutil.which(cli_arg)
        if found:
            return found
        raise BoardGuardError("CLI_NOT_FOUND", f"指定的嘉立创 CLI 不可用: {cli_arg}", exit_code=2)
    found = shutil.which("lceda-pro")
    if not found:
        raise BoardGuardError(
            "CLI_NOT_FOUND",
            "未在 PATH 中找到 lceda-pro，请安装嘉立创EDA专业版或通过 --cli 指定 lceda-pro.exe 路径",
            exit_code=2,
        )
    return found


def query_doctor(cli, evidence_dir):
    """查询并留存本机嘉立创EDA CLI 的版本与连接诊断。"""
    evidence_dir = Path(evidence_dir)
    evidence_dir.mkdir(parents=True, exist_ok=True)
    client = Client(cli, evidence_dir)
    try:
        return client.call("eda-doctor", "doctor")
    except Exception as exc:
        raise BoardGuardError("EDA_CONNECTION_ERROR", f"嘉立创 CLI 诊断失败: {exc}", exit_code=2) from exc


def read_schematic_probe(cli, project_path, evidence_dir, label="baseline"):
    """复制工程到临时目录并用隐藏会话读取原理图网表与 DRC，确保不触碰原工程。"""
    source_root = Path(project_path).resolve()
    evidence_dir = Path(evidence_dir)
    evidence_dir.mkdir(parents=True, exist_ok=True)
    before_hashes = hashes(source_root)
    client = Client(cli, evidence_dir)
    try:
        with TemporaryDirectory(prefix="BoardGuard-probe-") as work:
            copy_dir = shutil.copytree(source_root, Path(work) / label)
            if hashes(copy_dir) != before_hashes:
                raise BoardGuardError("INPUT_CHANGED", "工程在复制期间发生变化", exit_code=2)
            probe = client.read_project(label, copy_dir, ["schematic"])["schematic"]
            _, _, expected_sheet_uuid = source(copy_dir, "schematic")
            validate_schematic_probe_payload(
                probe,
                expected_sheet_uuid=expected_sheet_uuid,
                source_label="嘉立创原生原理图读回",
            )
            if hashes(copy_dir) != before_hashes:
                raise BoardGuardError("PROBE_MUTATED_COPY", "只读探针执行期间工程副本发生变化", exit_code=2)
    except BoardGuardError:
        raise
    except Exception as exc:
        raise BoardGuardError("EDA_READ_FAILED", f"嘉立创读取原理图失败: {exc}", exit_code=2) from exc
    if hashes(source_root) != before_hashes:
        raise BoardGuardError("INPUT_CHANGED", "只读查询期间原工程发生变化", exit_code=2)
    return probe


def native_modify_attribute(cli, project_path, designator, field, new_value, evidence_dir, script_path=None):
    """在指定独立副本上调用嘉立创EDA修改单个原理图属性并保存，随后关闭并销毁会话。"""
    resolved_script = Path(script_path) if script_path is not None else get_write_script()
    project = Path(project_path).resolve()
    evidence_dir = Path(evidence_dir)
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
                    resolved_script,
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


def execute_whitelisted_edit(cli, candidate_copy, operation, target, evidence_dir):
    """白名单受限执行器：核对操作类型与副本目标对象后，仅调用内置固定脚本。"""
    if not isinstance(operation, str) or operation not in OPERATION_WHITELIST or operation not in _WHITELIST_SCRIPTS:
        raise BoardGuardError(
            "UNSUPPORTED_OPERATION",
            f"受限执行器拒绝未在白名单内的操作: {operation}",
            details={"operation": operation, "allowed_operations": sorted(_WHITELIST_SCRIPTS)},
        )
    if not isinstance(target, dict):
        raise BoardGuardError("PLAN_TARGET_MISMATCH", "冻结计划中的目标结构无效，本次尚未写入。")
    expected_field = OPERATION_WHITELIST[operation]["field"]
    field = target.get("field")
    if not isinstance(field, str) or field != expected_field:
        raise BoardGuardError(
            "UNSUPPORTED_WRITE_FIELD",
            f"受限执行器拒绝字段 {field}；操作 {operation} 仅允许 {expected_field}",
        )
    for req_key in ("designator", "component_id", "sheet_uuid", "attribute_id"):
        val = target.get(req_key)
        if not isinstance(val, str) or not val.strip():
            raise BoardGuardError(
                "PLAN_TARGET_MISMATCH",
                f"冻结计划目标缺少或包含无效字段 {req_key}，本次尚未写入。",
                details={"invalid_field": req_key},
            )
    target_attr_key = target.get("attribute_key")
    if (
        not isinstance(target_attr_key, (list, tuple))
        or len(target_attr_key) != 2
        or target_attr_key[0] != "ATTR"
        or target_attr_key[1] != target["attribute_id"]
    ):
        raise BoardGuardError(
            "PLAN_TARGET_MISMATCH",
            f"目标器件 {target['designator']} 的属性编号（attribute_id={target['attribute_id']}）与属性记录编号（attribute_key={target_attr_key!r}）不一致，本次尚未写入。",
            details={"attribute_id": target["attribute_id"], "attribute_key": target_attr_key},
        )
    if "current_value" not in target or "new_value" not in target:
        raise BoardGuardError("PLAN_TARGET_MISMATCH", "冻结计划目标缺少原值或目标新值，本次尚未写入。")

    copy_root = Path(candidate_copy).resolve()
    try:
        live_sch_path, _, live_sheet_uuid = source(copy_root, "schematic")
        _, _, live_attr_key, live_body = resolve_attribute(copy_root, target["designator"], field, role="候选副本")
    except (ValueError, KeyError, OSError) as exc:
        raise BoardGuardError(
            "PLAN_TARGET_MISMATCH",
            f"副本中目标器件 {target.get('designator')} 的 {field} 属性缺失或无法唯一定位：{exc}",
            details={"designator": target.get("designator"), "field": field},
        ) from exc

    if live_sheet_uuid != target["sheet_uuid"]:
        raise BoardGuardError(
            "PLAN_TARGET_MISMATCH",
            "副本原理图页 UUID 与冻结计划不匹配",
            details={"expected": target["sheet_uuid"], "actual": live_sheet_uuid},
        )
    if isinstance(target.get("schematic_path"), str) and target["schematic_path"].strip():
        live_rel_sch = live_sch_path.relative_to(copy_root).as_posix()
        if target["schematic_path"].strip().replace("\\", "/") != live_rel_sch:
            raise BoardGuardError(
                "PLAN_TARGET_MISMATCH",
                "副本原理图路径与冻结计划不匹配",
                details={"expected": target["schematic_path"], "actual": live_rel_sch},
            )
    if list(live_attr_key) != list(target_attr_key) or live_attr_key[1] != target["attribute_id"]:
        raise BoardGuardError(
            "PLAN_TARGET_MISMATCH",
            "副本目标属性 ID 与冻结计划不匹配",
            details={
                "expected_key": list(target_attr_key),
                "expected_id": target["attribute_id"],
                "actual": list(live_attr_key),
            },
        )
    if live_body.get("parentId") != target["component_id"]:
        raise BoardGuardError(
            "PLAN_TARGET_MISMATCH",
            "副本目标器件 ID 与冻结计划不匹配",
            details={"expected": target["component_id"], "actual": live_body.get("parentId")},
        )
    # 无论首次填写还是非空更新，源属性记录完全缺少 value 键时均禁止进入嘉立创原生写入。
    if "value" not in live_body:
        raise BoardGuardError(
            "PLAN_TARGET_MISMATCH",
            f"副本中器件 {target['designator']} 的 {field} 源属性记录缺少 value 键，本次尚未写入，请检查工程属性结构。",
            details={
                "expected": target["current_value"],
                "has_value_key": False,
                "actual": None,
            },
        )
    if target["current_value"] == "":
        # 首次填写分支：不得将 None 或空白字符与严格空字符串 "" 视为等价。
        if target.get("value_source") != "easyeda_native_and_source":
            raise BoardGuardError(
                "EMPTY_VALUE_EVIDENCE_INVALID",
                "首次填写空白说明缺少嘉立创原生读回证据，禁止写入",
                details={"value_source": target.get("value_source")},
                exit_code=2,
            )
        if not isinstance(live_body["value"], str) or live_body["value"] != "":
            raise BoardGuardError(
                "PLAN_TARGET_MISMATCH",
                "副本当前属性值不满足已批准的明确空字符串条件（为 null 或已发生变化）",
                details={
                    "expected": "",
                    "has_value_key": True,
                    "actual": live_body.get("value"),
                },
            )
    elif live_body["value"] not in (None, "", target["current_value"]):
        raise BoardGuardError(
            "PLAN_TARGET_MISMATCH",
            "副本当前属性值与冻结计划原值不匹配",
            details={"expected": target["current_value"], "actual": live_body.get("value")},
        )

    try:
        return native_modify_attribute(
            cli=cli,
            project_path=copy_root,
            designator=target["designator"],
            field=field,
            new_value=target["new_value"],
            evidence_dir=evidence_dir,
            script_path=_WHITELIST_SCRIPTS[operation](),
        )
    except BoardGuardError:
        raise
    except Exception as exc:
        raise BoardGuardError("EDA_WRITE_FAILED", f"嘉立创白名单写入失败: {exc}", exit_code=2) from exc


def build_verifier_command(cli, baseline_dir, candidate_dir, contract_path, output_dir):
    """构造独立验收子进程命令：源码模式调用脚本，打包模式经 BoardGuard.exe 内部参数分发。"""
    common_args = [
        "--baseline",
        str(Path(baseline_dir).resolve()),
        "--candidate",
        str(Path(candidate_dir).resolve()),
        "--contract",
        str(Path(contract_path).resolve()),
        "--output",
        str(Path(output_dir).resolve()),
        "--cli",
        str(cli),
    ]
    if is_frozen():
        return [sys.executable, INTERNAL_VERIFY_FLAG, *common_args]
    return [
        sys.executable,
        "-B",
        "-X",
        "utf8",
        str(get_verifier_script()),
        *common_args,
    ]


def run_independent_verifier(cli, baseline_dir, candidate_dir, contract_path, output_dir):
    """调用现有独立验收器（核心工具/独立验收.py 或打包内置验收入口）重新打开并核验候选工程。"""
    output_dir = Path(output_dir).resolve()
    command = build_verifier_command(cli, baseline_dir, candidate_dir, contract_path, output_dir)
    process = subprocess.run(
        command,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=subprocess_utf8_env(),
        **subprocess_no_window_kwargs(),
    )
    report_path = output_dir / "验收报告.json"
    if not report_path.is_file():
        raise BoardGuardError(
            "VERIFIER_NO_REPORT",
            f"独立验收器未生成报告（退出码 {process.returncode}）: {process.stderr.strip() or process.stdout.strip()}",
            exit_code=2,
        )
    report = read_json(report_path)
    return process.returncode, report, report_path


def open_project_in_gui(cli, project_dir, evidence_dir=None):
    """使用本机嘉立创EDA专业版 CLI 以可视窗口方式打开指定工程（--headless false）。"""
    resolved_cli = resolve_cli(cli)
    root = Path(project_dir).resolve()
    if not root.is_dir():
        raise BoardGuardError("CANDIDATE_PROJECT_INVALID", f"候选工程目录不存在：{root}", exit_code=2)
    indices = sorted(root.glob("*.eprj3"))
    if len(indices) != 1:
        raise BoardGuardError(
            "CANDIDATE_PROJECT_INVALID",
            f"候选目录须包含且仅包含一个 .eprj3 文件，当前找到 {len(indices)} 个",
            details={"candidate_path": str(root), "index_count": len(indices)},
            exit_code=2,
        )
    eprj_path = indices[0]
    command = [resolved_cli, "open", "--path", str(eprj_path), "--headless", "false"]
    try:
        process = subprocess.run(
            command,
            capture_output=True,
            encoding="utf-8",
            timeout=95,
            **subprocess_no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BoardGuardError("EDA_OPEN_FAILED", f"调用嘉立创打开候选工程失败：{exc}", exit_code=2) from exc

    evidence_log = ""
    if evidence_dir is not None:
        ev = Path(evidence_dir)
        ev.mkdir(parents=True, exist_ok=True)
        log_path = ev / "open-candidate.json"
        log_path.write_text(process.stdout or "", encoding="utf-8")
        (ev / "open-candidate.exit.txt").write_text(f"{process.returncode}\n{process.stderr or ''}", encoding="utf-8")
        evidence_log = str(log_path)

    raw_stdout = (process.stdout or "").strip()
    parsed = None
    if raw_stdout:
        try:
            parsed = json.loads(raw_stdout)
        except json.JSONDecodeError:
            parsed = None

    base_details = {
        "exit_code": process.returncode,
        "eprj_path": str(eprj_path),
        "evidence_log": evidence_log,
    }

    if process.returncode != 0:
        err_detail = parsed.get("error") if isinstance(parsed, dict) else (process.stderr or raw_stdout)
        raise BoardGuardError(
            "EDA_OPEN_FAILED",
            f"嘉立创打开候选工程失败（退出码 {process.returncode}）" + (f"：{err_detail}" if err_detail else ""),
            details=base_details,
            exit_code=2,
        )

    if not raw_stdout:
        raise BoardGuardError(
            "EDA_OPEN_FAILED",
            "嘉立创打开候选工程未返回有效响应（输出为空）",
            details=base_details,
            exit_code=2,
        )

    if not isinstance(parsed, dict):
        raise BoardGuardError(
            "EDA_OPEN_FAILED",
            "嘉立创打开候选工程返回内容不是有效的 JSON 对象",
            details=base_details,
            exit_code=2,
        )

    if parsed.get("ok") is not True:
        err_detail = parsed.get("error") or f"ok={parsed.get('ok')!r}"
        raise BoardGuardError(
            "EDA_OPEN_FAILED",
            f"嘉立创打开候选工程未确认成功（{err_detail}）",
            details={**base_details, "ok": parsed.get("ok")},
            exit_code=2,
        )

    value = parsed.get("value")
    if not isinstance(value, dict):
        raise BoardGuardError(
            "EDA_OPEN_FAILED",
            "嘉立创打开候选工程响应缺少有效 value 对象",
            details=base_details,
            exit_code=2,
        )

    session_id = value.get("sessionId")
    if not isinstance(session_id, str) or not session_id.strip():
        raise BoardGuardError(
            "EDA_OPEN_FAILED",
            "嘉立创打开候选工程响应缺少有效会话标识（value.sessionId）",
            details=base_details,
            exit_code=2,
        )

    returned_path_raw = value.get("path")
    if not isinstance(returned_path_raw, str) or not returned_path_raw.strip():
        raise BoardGuardError(
            "EDA_OPEN_FAILED",
            "嘉立创打开候选工程响应缺少已打开工程路径（value.path）",
            details=base_details,
            exit_code=2,
        )
    try:
        resolved_returned_path = Path(returned_path_raw).resolve()
    except (OSError, ValueError) as exc:
        raise BoardGuardError(
            "EDA_OPEN_FAILED",
            f"嘉立创打开候选工程返回的工程路径无效：{returned_path_raw!r}",
            details={**base_details, "returned_path": returned_path_raw},
            exit_code=2,
        ) from exc

    expected_norm = os.path.normcase(str(eprj_path.resolve()))
    actual_norm = os.path.normcase(str(resolved_returned_path))
    if actual_norm != expected_norm:
        raise BoardGuardError(
            "EDA_OPEN_FAILED",
            f"嘉立创打开的工程路径与目标候选不符（期望 {eprj_path.resolve()}，实际 {resolved_returned_path}）",
            details={**base_details, "returned_path": str(resolved_returned_path)},
            exit_code=2,
        )

    headless = value.get("headless")
    if headless is not False:
        raise BoardGuardError(
            "EDA_OPEN_FAILED",
            f"嘉立创未以可视窗口会话打开候选工程（期望 value.headless=false，实际 {headless!r}）",
            details={**base_details, "headless": headless, "session_id": session_id.strip()},
            exit_code=2,
        )

    return {
        "ok": True,
        "cli": resolved_cli,
        "candidate_path": str(root),
        "eprj_path": str(eprj_path.resolve()),
        "session_id": session_id.strip(),
        "opened_path": str(resolved_returned_path),
        "headless": False,
        "evidence_log": evidence_log,
        "command": command,
        "response": parsed,
    }
