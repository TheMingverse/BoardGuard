"""Phase 0 experiment for one scoped R6 annotation change on the 555 fixture."""

import argparse
from datetime import datetime
from pathlib import Path
import shutil

from 运行变更实验 import (Client, LAB, compare, drc_counts, hashes, inject,
                            meaningful_source_diff, read_json, write_json)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", default=shutil.which("lceda-pro"))
    args = parser.parse_args()
    if not args.cli:
        parser.error("supply --cli with the path to lceda-pro.exe")
    archived = LAB / "运行归档" / "标准变更实验-20261206-113210-762169" / "baseline"
    expected = {Path(k).relative_to("555-breathing-usbc").as_posix(): v
                for k, v in read_json(LAB / "实验配置" / "原件校验清单.json").items()
                if k.startswith("555-breathing-usbc/")}
    if not expected or hashes(archived) != expected:
        raise ValueError("Archived fixture does not match the original manifest")
    run = LAB / "运行归档" / ("组合改动范围检查-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    evidence = run / "evidence"
    evidence.mkdir(parents=True)
    client = Client(args.cli, evidence)
    fixtures = read_json(LAB / "实验配置" / "预设变更用例.json")
    required = {"fields": [["R6", "Value", "270kΩ", "330kΩ"]]}
    permitted_atoms = [["ATTR", "b76e2e34f8615bec"]]
    base = shutil.copytree(archived, run / "baseline")
    reference = client.read_project("baseline", base, ["schematic"])["schematic"]
    rows = {}
    for label, edits in {"authorized": ["value"], "extra-deletion": ["value", "delete"]}.items():
        project = shutil.copytree(base, run / label)
        for edit in edits:
            inject(project, fixtures[edit])
        before = hashes(project)
        readback = client.read_project(label, project, ["schematic"])["schematic"]
        diff = compare(reference, readback)
        atoms = meaningful_source_diff(base, project, "schematic")
        rows[label] = {"diff": diff, "source_delta_count": len(atoms), "source_delta": atoms,
                       "drc": drc_counts(readback), "candidate_files": before,
                       "probe_preserved_bytes": before == hashes(project),
                       "matches_scoped_change": diff == required and atoms == permitted_atoms}
    ok = (rows["authorized"]["matches_scoped_change"] and not rows["extra-deletion"]["matches_scoped_change"]
          and rows["extra-deletion"]["diff"] == required | {"removed": ["C1"]}
          and all(row["drc"] == drc_counts(reference) and row["probe_preserved_bytes"]
                  for row in rows.values()) and expected == hashes(base) == hashes(archived))
    write_json(run / "scope-result.json", {"scope": required, "baseline_drc": drc_counts(reference),
                                           "cases": rows, "expectations_met": ok})
    print(run / "scope-result.json", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
