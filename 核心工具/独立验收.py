"""验收本地单页嘉立创工程的一项原理图实例属性修改。"""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


# 复用 Phase 0 已验证的编辑器会话和工程读取。候选判断在本模块实现。
_PHASE0_SCRIPTS = Path(__file__).resolve().parent.parent / "阶段零技术验证" / "实验脚本"
if _PHASE0_SCRIPTS.is_dir() and str(_PHASE0_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_PHASE0_SCRIPTS))
from 运行变更实验 import Client, compare, hashes, only, part_info, project_state, read_json, write_json


RESULT_CODES = {"PASS": 0, "FAIL": 1, "UNKNOWN": 2}
SUPPORTED_FIELDS = {"Value", "Description"}


def resolve_attribute(project, designator, field):
    path, lines, _, _, records = project_state(project, "schematic")
    ref = only(body for (kind, _), (_, body) in records.items()
               if kind == "ATTR" and body.get("key") == "Designator" and body.get("value") == designator)
    parent = ref["parentId"]
    if ("COMPONENT", parent) not in records:
        raise ValueError("位号未关联有效器件")
    key, body = only((key, body) for key, (_, body) in records.items()
                     if key[0] == "ATTR" and body.get("parentId") == parent and body.get("key") == field)
    return path, lines, key, body


def protected_documents(lines, sheet, attribute):
    """按文档身份比较，保留每段内的记录顺序、历史和有效载荷。"""
    documents = {}
    identity = None
    for data in map(str.rstrip, lines):
        if not data:
            continue
        header, payload = data.removesuffix("|").split("||", 1)
        meta = json.loads(header)
        if meta["type"] == "DOCHEAD":
            body = json.loads(payload)
            identity = (body["docType"], body["uuid"])
            if identity in documents:
                raise ValueError("原理图含重名文档段，当前验收器无法安全合并")
            ignored = set()
            if identity == ("SCH_PAGE", sheet):
                ignored = {"client", "updateTime", "version"}
            elif identity[0] in {"DEVICE", "SYMBOL", "FOOTPRINT"}:
                # 原生保存会重排库段并刷新写入方和时间，库版本及全部内容仍受保护。
                ignored = {"client", "updateTime"}
                # 这里只去掉段头的日志时钟。段内记录的票据仍保留。
                meta.pop("ticket", None)
            documents[identity] = [(meta, {key: val for key, val in body.items() if key not in ignored})]
            continue
        if identity is None:
            raise ValueError("遇到未归入文档段的原理图记录")
        if identity != ("SCH_PAGE", sheet) or (meta["type"], meta.get("id")) != attribute:
            documents[identity].append((meta, json.loads(payload) if payload else None))
    return documents


def target_presentation_change(old_body, new_body):
    """记录目标隐藏属性在原生保存时已验证的元数据变化。"""
    bodies = (old_body, new_body)
    if not all("x" in body and "y" in body and body["x"] is None and body["y"] is None
               and body.get("positionX") is None and body.get("positionY") is None for body in bodies):
        return {}

    display_keys = ("rotation", "keyVisible", "valueVisible")
    hidden = all(key in body and body[key] is None for body in bodies for key in display_keys)
    # 旧版工程的隐藏说明由嘉立创保存时转换，实测同时移除了版本标记与空分组字段。
    legacy_description = all(
        body.get("key") == "Description"
        and type(body.get("rotation")) is int and body["rotation"] == 0
        and body.get("keyVisible") is False and body.get("valueVisible") is False
        for body in bodies
    )
    legacy_fields = {"version": "2.0", "groupId": ""}
    removed_defaults = legacy_description and all(
        old_body.get(key) == value and key not in new_body for key, value in legacy_fields.items()
    )
    if not (hidden or removed_defaults):
        return {}

    changes = {key: [value, None] for key, value in legacy_fields.items()} if removed_defaults else {}
    old_z, new_z = old_body.get("zIndex"), new_body.get("zIndex")
    if type(old_z) is int and type(new_z) is int and old_z != new_z:
        changes["zIndex"] = [old_z, new_z]
    return changes


def normalized_index(path):
    index = read_json(path)
    profile = index["profile"]
    for section in ("boards", "sheets", "schematics", "pcbs"):
        only(profile[section])
    for section in ("sheets", "schematics"):
        for document in profile[section].values():
            document.pop("version", None)
            document.pop("updateTime", None)
    return index


def read_contract(raw):
    contract = json.loads(raw.decode("utf-8-sig"))
    if (not isinstance(contract, dict) or contract.keys() != {"version", "designator", "field", "before", "after"}
            or type(contract["version"]) is not int or contract["version"] != 1
            or contract["field"] not in SUPPORTED_FIELDS
            or any(not isinstance(contract[key], str) or not contract[key].strip()
                   for key in ("designator", "field", "after"))
            or not isinstance(contract["before"], str)
            or (not contract["before"].strip()
                and not (contract["field"] == "Description" and contract["before"] == ""))
            or contract["before"] == contract["after"]):
        raise ValueError("验收规则须指定 version=1、位号、Value 或 Description 字段，以及不同的原值和目标值（仅 Description 允许明确空字符串原值）")
    return contract


def schematic_issues(probe):
    """嘉立创可把同一条规则命中的多个对象放在一条记录内。"""
    return Counter(json.dumps({**row, "primitives": [item]} if item is not None else row, sort_keys=True)
                   for row in probe["drc"] for item in (row.get("primitives") or [None]))


def judge(baseline, candidate, probes, manifests, contract):
    before_probe, after_probe = probes
    before_manifest, after_manifest = manifests
    ref, field, old, requested = (contract[key] for key in ("designator", "field", "before", "after"))
    native_parts = [part_info(probe["netlist"]) for probe in probes]
    before_fields = native_parts[0].get(ref, {}).get("fields", {})
    if ref not in native_parts[0] or field not in before_fields:
        raise ValueError(f"基线嘉立创原生网表中缺少器件 {ref} 的 {field} 字段")
    values = [parts.get(ref, {}).get("fields", {}).get(field) for parts in native_parts]
    indices = [only(project.glob("*.eprj3")) for project in (baseline, candidate)]
    old_index, new_index = map(normalized_index, indices)
    sheet = only(old_index["profile"]["sheets"])
    document, lines, attribute, old_body = resolve_attribute(baseline, ref, field)
    if old == "":
        if (field != "Description"
                or "value" not in old_body
                or not isinstance(old_body["value"], str)
                or old_body["value"] != ""
                or not isinstance(values[0], str)
                or values[0] != ""):
            raise ValueError(f"基线 {ref}.{field} 不满足明确空字符串原值条件")
    else:
        if "value" not in old_body or old_body["value"] not in (None, "", old) or values[0] != old:
            raise ValueError(f"基线读回的 {field} 与契约原值不同")

    changes = compare(before_probe, after_probe)
    allowed_change = [ref, field, old, requested]
    extra_fields = [row for row in changes.get("fields", []) if row != allowed_change]
    extra = {key: val for key, val in changes.items() if key != "fields"}
    if extra_fields:
        extra["fields"] = extra_fields
    schematic_path = document.relative_to(baseline).as_posix()
    index_path = indices[0].relative_to(baseline).as_posix()
    changed_paths = sorted(path for path in before_manifest.keys() | after_manifest.keys()
                           if before_manifest.get(path) != after_manifest.get(path))
    protected_paths = sorted(set(changed_paths) - {schematic_path, index_path})
    findings = []
    if values[1] != requested:
        findings.append("目标未达成")
    if extra or protected_paths or old_index != new_index:
        findings.append("发现未授权变更")
    presentation_change = {}
    if ref in native_parts[1] and values[1] is not None:
        new_doc, new_lines, new_key, new_body = resolve_attribute(candidate, ref, field)
        if "value" not in new_body:
            scope_matches = False
        else:
            source_value = new_body["value"]
            # 实例值为空时，原生网表可以从元件库解析出继承值。
            value_matches = source_value == values[1] or (
                old != "" and values[1] == old and source_value == old_body["value"]
            )
            allowed_body = old_body | {"value": source_value}
            if new_key == attribute and new_doc.relative_to(candidate).as_posix() == schematic_path:
                presentation_change = target_presentation_change(old_body, new_body)
                for key in presentation_change:
                    if key in new_body:
                        allowed_body[key] = new_body[key]
                    else:
                        del allowed_body[key]
            scope_matches = (new_doc.relative_to(candidate).as_posix() == schematic_path
                             and new_key == attribute
                             and value_matches
                             and new_body == allowed_body
                             and protected_documents(lines, sheet, attribute) == protected_documents(new_lines, sheet, attribute))
        if not scope_matches and "发现未授权变更" not in findings:
            findings.append("发现未授权的工程源记录变更")

    drc = [schematic_issues(probe) for probe in probes]
    new_issues = [json.loads(row) for row in sorted((drc[1] - drc[0]).elements())]
    if new_issues:
        findings.append("出现新增原理图规则问题")
    return {"status": "FAIL" if findings else "PASS", "findings": findings,
            "target": {"designator": ref, "field": field, "before": values[0],
                       "expected": requested, "actual": values[1]},
            "native_changes": changes, "unapproved_native_changes": extra,
            "changed_files": changed_paths, "changed_protected_files": protected_paths,
            "target_save_metadata": presentation_change,
            "new_schematic_drc_issues": new_issues}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True, help="基线工程目录")
    parser.add_argument("--candidate", type=Path, required=True, help="候选工程目录")
    parser.add_argument("--contract", type=Path, required=True, help="一项原理图实例属性的验收规则")
    parser.add_argument("--output", type=Path, required=True, help="新的报告目录")
    parser.add_argument("--cli", default=shutil.which("lceda-pro"), help="嘉立创专业版 CLI 路径")
    options = parser.parse_args(argv)
    projects = [options.baseline.resolve(), options.candidate.resolve()]
    output = options.output.resolve()
    if any(output.is_relative_to(project) for project in projects):
        parser.error("报告目录必须位于输入工程之外")
    output.mkdir(parents=True)
    report = {}
    try:
        contract_bytes = options.contract.read_bytes()
        contract = read_contract(contract_bytes)
        report.update({"contract": contract, "contract_sha256": sha256(contract_bytes).hexdigest(),
                       "baseline_path": str(projects[0]), "candidate_path": str(projects[1])})
        if not options.cli or not all(project.is_dir() for project in projects):
            raise ValueError("需要嘉立创 CLI 和两个本地工程目录")
        manifests = [hashes(project) for project in projects]
        report.update(baseline_files=manifests[0], candidate_files=manifests[1])
        client = Client(options.cli, output)
        with TemporaryDirectory(prefix="BoardGuard-") as work:
            copies = [shutil.copytree(project, Path(work) / label)
                      for project, label in zip(projects, ("baseline", "candidate"))]
            if [hashes(copy) for copy in copies] != manifests:
                raise RuntimeError("输入工程在复制期间发生变化")
            probes = [client.read_project(label, copy, ["schematic"])["schematic"]
                      for copy, label in zip(copies, ("baseline", "candidate"))]
            if [hashes(copy) for copy in copies] != manifests:
                raise RuntimeError("读回时工程副本发生变化")
            report.update(judge(*copies, probes, manifests, contract))
        report["inputs_preserved"] = [hashes(project) for project in projects] == manifests
        if not report["inputs_preserved"]:
            raise RuntimeError("输入工程在取证期间发生变化")
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
        report.update(status="UNKNOWN", error=str(exc))
    destination = output / "验收报告.json"
    write_json(destination, report)
    if sys.stdout is not None:
        print(f"{report['status']}  {destination}", flush=True)
    return RESULT_CODES[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
