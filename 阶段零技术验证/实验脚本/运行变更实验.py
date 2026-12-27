"""Reproduce the BoardGuard Phase 0 fixture experiment on a local EasyEDA client."""

import argparse
from collections import Counter
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
from time import sleep


def _resolve_lab_root():
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", None)
        root = Path(base).resolve() if base else Path(sys.executable).resolve().parent
        return root / "阶段零技术验证"
    return Path(__file__).resolve().parent.parent


LAB = _resolve_lab_root()
DOCUMENTS = {"schematic": ("sheets", "SCH_PAGE", "*.esch2"), "pcb": ("pcbs", "PCB", "*.epcb2")}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def hashes(folder):
    return {p.relative_to(folder).as_posix(): sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob("*")) if p.is_file()}


def only(items):
    item, = items
    return item


def source(project, kind):
    index = read_json(only(project.glob("*.eprj3")))["profile"]
    section, doc_type, pattern = DOCUMENTS[kind]
    return only(project.rglob(pattern)), doc_type, only(index[section])


def project_state(project, kind):
    """Replay a single indexed document in this fixture, with fail-closed tie handling."""
    path, doc_type, uuid = source(project, kind)
    lines = path.read_bytes().decode("utf-8-sig").splitlines(keepends=True)
    records = {}
    versions = {}
    active = False
    count = 0
    end = len(lines)
    latest = 0
    for offset, line in enumerate(lines):
        data = line.rstrip("\r\n")
        if not data:
            continue
        if not data.endswith("|") and offset != len(lines) - 1:
            raise ValueError(f"Missing record terminator: {path}:{offset + 1}")
        raw_meta, raw_value = data.removesuffix("|").split("||", 1)
        meta = json.loads(raw_meta)
        value = json.loads(raw_value) if raw_value else None
        if meta["type"] == "DOCHEAD":
            if active:
                end = offset
            active = (value["docType"], value["uuid"]) == (doc_type, uuid)
            count += active
        if not active:
            continue
        latest = max(latest, meta["ticket"])
        if meta["type"] == "DOCHEAD":
            continue
        key = (meta["type"], meta["id"])
        # Check every ticket in the indexed document, even after a newer one won.
        version = (key, meta["ticket"])
        if version in versions:
            # Compare decoded bodies independent of key order, keeping true distinct from 1.
            first = json.dumps(versions[version], sort_keys=True, allow_nan=False)
            if json.dumps(value, sort_keys=True, allow_nan=False) != first:
                raise ValueError(f"Conflicting equal tickets in fixture: {key}")
            continue
        versions[version] = value
        previous = records.get(key)
        if not previous or meta["ticket"] > previous[0]["ticket"]:
            records[key] = (meta, value)
    if count != 1:
        raise ValueError(f"Expected exactly one indexed document block: {uuid}")
    while end > 0 and not lines[end - 1].strip():
        end -= 1
    if not lines[end - 1].endswith("\n"):
        # Preserve the editor's unterminated last record byte-for-byte.
        end -= 1
    return path, lines, end, latest, {key: pair for key, pair in records.items() if pair[1] not in (None, "")}


def inject(project, spec):
    path, lines, end, ticket, live = project_state(project, spec["kind"])
    kind, atom_id, changes = spec["edit"]
    target = (kind, atom_id)
    targets = [target]
    if spec.get("remove_children"):
        targets.extend(key for key, (_, value) in live.items()
                       if key[0] == "ATTR" and value.get("parentId") == atom_id)
    additions = []
    newline = "\r\n" if lines[end - 1].endswith("\r\n") else "\n"
    for ordinal, key in enumerate(targets, start=1):
        meta, old = live[key]
        meta = meta | {"ticket": ticket + ordinal}
        payload = "" if changes is None else json.dumps(old | changes, ensure_ascii=False)
        additions.append(json.dumps(meta, ensure_ascii=False) + "||" + payload + "|" + newline)
    path.write_bytes("".join(lines[:end] + additions + lines[end:]).encode("utf-8"))
    return spec.get("expect_files", [list(key) for key in targets])


class Client:
    def __init__(self, exe, evidence):
        self.exe = exe
        self.evidence = evidence

    def call(self, name, *args):
        run_kwargs = {}
        if sys.platform == "win32":
            no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if no_window:
                run_kwargs["creationflags"] = no_window
        work = subprocess.run([self.exe, *map(str, args)], capture_output=True, encoding="utf-8", timeout=95, **run_kwargs)
        (self.evidence / f"{name}.exit.txt").write_text(f"{work.returncode}\n{work.stderr}", encoding="utf-8")
        try:
            response = json.loads(work.stdout)
        except json.JSONDecodeError:
            (self.evidence / f"{name}.json").write_text(work.stdout, encoding="utf-8")
            raise
        value = response.get("value")
        if (
            isinstance(value, dict)
            and set(value) == {"__boardguard_ascii_json__"}
            and isinstance(value["__boardguard_ascii_json__"], str)
        ):
            response = {**response, "value": json.loads(value["__boardguard_ascii_json__"])}
            (self.evidence / f"{name}.json").write_text(json.dumps(response, ensure_ascii=False), encoding="utf-8")
        else:
            (self.evidence / f"{name}.json").write_text(work.stdout, encoding="utf-8")
        if not response.get("ok") or (work.returncode and args[:2] != ("format", "validate")):
            raise RuntimeError(f"{name}: {response.get('error')}, exit code {work.returncode}")
        return response["value"]

    def read_project(self, case, project, kinds):
        path = only(project.glob("*.eprj3"))
        session = self.call(f"{case}-open", "open", "--path", path, "--headless", "true")
        si = session["sessionId"]
        if not session["headless"] or Path(session["path"]).resolve() != path.resolve():
            raise RuntimeError("The CLI did not open the requested hidden fixture")
        try:
            probes = {}
            for kind in kinds:
                for attempt in range(5):
                    name = f"{case}-{kind}"
                    try:
                        probes[kind] = self.call(name, "invoke", "--session", si,
                                                 "--code-file", _resolve_lab_root() / "实验脚本" / "读取嘉立创工程.js", "--args",
                                                 json.dumps({"uuid": source(project, kind)[2], "kind": kind, "path": str(path)}))
                        break
                    except RuntimeError as error:
                        if "Project not ready" not in str(error) or attempt == 4:
                            raise
                        for suffix in (".json", ".exit.txt"):
                            (self.evidence / (name + suffix)).rename(self.evidence / f"{name}-retry-{attempt + 1}{suffix}")
                        sleep(1)
            return probes
        finally:
            self.call(f"{case}-close", "session", "close", "--session", si, "--destroy", "true")

    def validate(self, case, project, kind, *options):
        tag = options[0].removeprefix("--") if options else "strict"
        result = self.call(f"{case}-{kind}-{tag}", "format", "validate", "--file", source(project, kind)[0], *options)
        # Line numbers can move; issue identity includes document, rule, field and object.
        codes = Counter(tuple(str(p.get(k, "")) for k in ("severity", "code", "docUuid", "type", "id", "field", "message"))
                        for p in result["problems"])
        return codes, result["summary"], result["ok"]


def part_info(netlist):
    items = netlist["components"]
    parts = {}
    for uid, component in items.items():
        fields = component["props"]
        ref = fields["Designator"]
        if not ref or ref in parts:
            raise ValueError(f"Missing/ambiguous designator: {ref}")
        parts[ref] = {"uid": uid, "fields": fields, "pins": component["pinInfoMap"]}
    return parts


def placement(probe):
    return {c["ref"]: [round(c[axis], 4) for axis in ("x", "y", "angle", "layer")] for c in probe["components"]}


def compare(before, after):
    old, new = [part_info(probe["netlist"]) for probe in (before, after)]
    changed = {}
    added, removed = sorted(new.keys() - old.keys()), sorted(old.keys() - new.keys())
    if added:
        changed["added"] = added
    if removed:
        changed["removed"] = removed
    output = {"fields": [], "pins": [], "placement": [], "rules_or_nets": []}
    for ref in sorted(old.keys() & new.keys()):
        for key in sorted(old[ref]["fields"].keys() | new[ref]["fields"].keys()):
            a, b = old[ref]["fields"].get(key), new[ref]["fields"].get(key)
            if a != b:
                output["fields"].append([ref, key, a, b])
        for key in sorted(old[ref]["pins"].keys() | new[ref]["pins"].keys()):
            a, b = [parts[ref]["pins"].get(key, {}).get("net") for parts in (old, new)]
            if a != b:
                output["pins"].append([ref, key, a, b])
    for key in sorted(before["netlist"].keys() | after["netlist"].keys()):
        if key not in {"components", "projectId"} and before["netlist"].get(key) != after["netlist"].get(key):
            output["rules_or_nets"].append(key)
    if "components" in before:
        original, candidate = [placement(probe) for probe in (before, after)]
        for ref in sorted(original.keys() | candidate.keys()):
            if original.get(ref) != candidate.get(ref):
                output["placement"].append([ref, original.get(ref), candidate.get(ref)])
    return changed | {key: rows for key, rows in output.items() if rows}


def meaningful_source_diff(base, candidate, kind):
    a, b = [{key: body for key, (_, body) in project_state(project, kind)[4].items()}
            for project in (base, candidate)]
    return sorted([list(key) for key in a.keys() | b.keys() if a.get(key) != b.get(key)])


def drc_counts(probe):
    drc = probe["drc"]
    if isinstance(drc, dict):
        return {"state": drc["state"], "total": drc["totalCount"], "failed_rules": drc["failedItems"]}
    return dict(Counter(f"{item['type']}:{item['rule']}" for item in drc))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", default=shutil.which("lceda-pro"), help="path to lceda-pro.exe if absent from PATH")
    parser.add_argument("--original", type=Path, required=True, help="root of the original 555 design and exports")
    options = parser.parse_args()
    if not options.cli:
        parser.error("lceda-pro.exe is required")
    original = options.original.resolve(strict=True)
    before = hashes(original)
    if before != read_json(LAB / "实验配置" / "原件校验清单.json"):
        raise ValueError("The original directory differs from the Phase 0 recorded source")
    run = LAB / "运行归档" / ("标准变更实验-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    ev = run / "evidence"
    ev.mkdir(parents=True)
    write_json(ev / "original-before.json", before)
    client = Client(options.cli, ev)
    try:
        project_folder = original / "555-breathing-usbc"
        base = shutil.copytree(project_folder, run / "baseline")
        baseline_hash = hashes(base)
        if baseline_hash != hashes(project_folder):
            raise RuntimeError("Original and baseline copy do not match")
        client.call("doctor", "doctor")
        client.call("mode", "mode", "query")
        base_probes = client.read_project("baseline", base, DOCUMENTS)
        validation = {kind: client.validate("baseline", base, kind) for kind in DOCUMENTS}
        lenient = {kind: client.validate("baseline", base, kind, "--lenient", "true") for kind in DOCUMENTS}
        if baseline_hash != hashes(base):
            raise RuntimeError("Read-only probe unexpectedly changed the baseline")
        results = {}
        for case, spec in read_json(LAB / "实验配置" / "预设变更用例.json").items():
            kind = spec["kind"]
            project = shutil.copytree(base, run / case)
            expected_atoms = sorted(inject(project, spec))
            files_before_read = hashes(project)
            changed = {f for f in baseline_hash.keys() | files_before_read.keys() if baseline_hash.get(f) != files_before_read.get(f)}
            expect_path = source(project, kind)[0].relative_to(project).as_posix()
            source_diff = meaningful_source_diff(base, project, kind)
            format_result = client.validate(case, project, kind)
            format_lenient = client.validate(case, project, kind, "--lenient", "true")
            probe = client.read_project(case, project, [kind])[kind]
            actual = compare(base_probes[kind], probe)
            results[case] = {
                "expected": spec["expect_changes"], "actual": actual,
                "native_changes_match": actual == spec["expect_changes"],
                "source_changes_match": source_diff == expected_atoms,
                "changed_atoms": source_diff, "changed_files": sorted(changed),
                "one_expected_file_changed": changed == {expect_path},
                "read_kept_candidate_bytes": files_before_read == hashes(project),
                "native_drc": drc_counts(probe), "format_strict_ok": format_result[2],
                "format_lenient_ok": format_lenient[2],
                "format_same_findings": format_result[0] == validation[kind][0],
                "format_same_lenient_findings": format_lenient[0] == lenient[kind][0],
                "format_summary": format_result[1],
                "format_new_findings": [[*key, n] for key, n in (format_result[0] - validation[kind][0]).items()],
            }
            print(case, actual, results[case]["native_drc"], flush=True)
        # Restore into a new isolated directory, preserving the rejected candidate for audit.
        restored = shutil.copytree(base, run / "restored")
        restored_read = client.read_project("restored", restored, DOCUMENTS)
        rollback = {"byte_match": baseline_hash == hashes(restored),
                    "native_changes": {kind: compare(base_probes[kind], restored_read[kind]) for kind in DOCUMENTS},
                    "native_drc_match": all(drc_counts(base_probes[kind]) == drc_counts(restored_read[kind]) for kind in DOCUMENTS)}
        summary = {"baseline_strict": {kind: validation[kind][1] for kind in DOCUMENTS},
                   "baseline_lenient": {kind: lenient[kind][1] for kind in DOCUMENTS},
                   "baseline_native_drc": {kind: drc_counts(base_probes[kind]) for kind in DOCUMENTS},
                   "cases": results, "restoration": rollback}
        checks = ("native_changes_match", "source_changes_match", "one_expected_file_changed", "read_kept_candidate_bytes")
        summary["format_same_findings_all_cases"] = all(row["format_same_findings"] and row["format_same_lenient_findings"]
                                                        for row in results.values())
        summary["all_expectations_passed"] = (all(row[key] for row in results.values() for key in checks)
                                              and rollback["byte_match"] and rollback["native_drc_match"]
                                              and not any(rollback["native_changes"].values()))
        write_json(run / "results.json", summary)
        print("Results:", run / "results.json", flush=True)
        return 0 if summary["all_expectations_passed"] else 1
    finally:
        after = hashes(original)
        write_json(ev / "original-after.json", after)
        if before != after:
            raise RuntimeError("Original file manifest changed during the run")


if __name__ == "__main__":
    raise SystemExit(main())
