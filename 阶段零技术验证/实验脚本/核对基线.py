"""Cross-check the 555 baseline against source records and existing manufacturing exports."""

import argparse
from collections import Counter, defaultdict
import csv
import json
from math import hypot, isclose
from pathlib import Path
import re
from zipfile import ZipFile

from 运行变更实验 import hashes, LAB, only, part_info, placement, project_state, read_json, write_json


def atoms(project, document, atom_type):
    return {oid: body for (kind, oid), (_, body) in project_state(project, document)[4].items()
            if kind == atom_type}


def baseline_evidence(run, original):
    evidence = run / "evidence"
    base = run / "baseline"
    sch, pcb = [read_json(evidence / f"baseline-{kind}.json")["value"] for kind in ("schematic", "pcb")]
    sch_parts, pcb_parts = [part_info(probe["netlist"]) for probe in (sch, pcb)]
    pin_maps = [{(ref, pin): p["net"] for ref, part in parts.items() for pin, p in part["pins"].items()}
                for parts in (sch_parts, pcb_parts)]
    changes = [[*key, pin_maps[0].get(key), pin_maps[1].get(key)] for key in sorted(pin_maps[0].keys() | pin_maps[1].keys())
               if pin_maps[0].get(key) != pin_maps[1].get(key)]
    groups = defaultdict(list)
    for (ref, pin), net in sorted(pin_maps[0].items()):
        if net:
            groups[net].append(f"{ref}.{pin}")

    path = only(original.glob("Manufacturing/*.csv"))
    with path.open(encoding="utf-8-sig", newline="") as file:
        bom = {ref.strip(): row for row in csv.DictReader(file) for ref in row["Designator"].split(",")}
    bom_properties = ["Value", "Manufacturer Part", "Supplier Part"]
    bom_gaps = {}
    for view, parts in [("schematic", sch_parts), ("pcb", pcb_parts)]:
        bom_gaps[view] = {
            "missing_refs": sorted(parts.keys() - bom.keys()), "extra_refs": sorted(bom.keys() - parts.keys()),
            "fields": [[ref, name, bom[ref].get(name, ""), parts[ref]["fields"].get(name, "")]
                       for ref in sorted(bom.keys() & parts.keys()) for name in bom_properties
                       if bom[ref].get(name, "") != parts[ref]["fields"].get(name, "")],
            "present_field_counts": {name: sum(bool(part["fields"].get(name)) for part in parts.values())
                                     for name in bom_properties},
        }

    ref_by_id = {body["parentId"]: body["value"]
                 for body in atoms(base, "pcb", "ATTR").values() if body["key"] == "Designator"}
    placement_raw = {ref_by_id[oid]: [body["x"], body["y"], body["angle"], body["layerId"]]
                     for oid, body in atoms(base, "pcb", "COMPONENT").items()}
    pad_groups = defaultdict(list)
    for identifier, body in atoms(base, "pcb", "PAD_NET").items():
        _, component, number, _ = json.loads(identifier)
        pad_groups[ref_by_id[component], number].append(body["padNet"])
    pad_gaps = [[*key, pad_groups.get(key), pin_maps[1].get(key)] for key in sorted(pad_groups.keys() | pin_maps[1].keys())
                if set(pad_groups.get(key, [])) != {pin_maps[1].get(key)}]

    lines = atoms(base, "pcb", "LINE")
    native = {line["id"]: line for line in pcb["lines"]}
    names = {"netName": "net", "layerId": "layer", "startX": "startX", "startY": "startY",
             "endX": "endX", "endY": "endY", "width": "width"}
    line_gaps = []
    for oid in sorted(lines.keys() & native.keys()):
        for src, dst in names.items():
            a, b = lines[oid][src], native[oid][dst]
            equal = isclose(a, b, rel_tol=0, abs_tol=1e-6) if isinstance(a, (int, float)) else a == b
            if not equal:
                line_gaps.append([oid, src, a, b])

    outline_layer = only(lid["layerId"] for lid in atoms(base, "pcb", "LAYER").values() if lid["layerType"] == "OUTLINE")
    outline_id, outline = only((oid, poly) for oid, poly in atoms(base, "pcb", "POLY").items()
                               if poly["layerId"] == outline_layer)
    coords = [value for value in outline["path"] if value != "L"]
    outline_mm = [[round(value * 0.0254, 5) for value in coords[index:index + 2]] for index in range(0, len(coords), 2)]
    with ZipFile(only(original.glob("Manufacturing/*.zip"))) as bundle:
        gerber_path = only(n for n in bundle.namelist() if n.endswith(".GKO"))
        gerber = bundle.read(gerber_path).decode("ascii")
    if "%FSLAX45Y45*%" not in gerber or "%MOMM*%" not in gerber:
        raise ValueError("Unexpected Gerber format for the 555 fixture")
    gerber_mm = [[int(x) / 100000, int(y) / 100000] for x, y in re.findall(r"G01X(-?\d+)Y(-?\d+)D0[12]\*", gerber)]

    rules = atoms(base, "pcb", "RULE")
    track = rules['["RULE","TRACK","copperThickness1oz"]']["ruleContext"]["track"]["content"][0]
    editor = pcb["netlist"]["designRule"]["trackPhysics"]["copperThickness1oz"]["strokeValue"]["1"]
    return {
        "original_matches_record": hashes(original) == read_json(LAB / "实验配置" / "原件校验清单.json"),
        "components": {"schematic": len(sch_parts), "pcb": len(pcb_parts), "bom": len(bom), "crosscheck_bom": bom_gaps},
        "connectivity": {"schematic_pins": len(pin_maps[0]), "pcb_pins": len(pin_maps[1]), "groups": groups,
                         "crosscheck_sch_pcb": changes, "pcb_pad_net_records": sum(map(len, pad_groups.values())),
                         "crosscheck_pads_pcb": pad_gaps,
                         "repeated_pad_numbers": [[*k, len(v)] for k, v in pad_groups.items() if len(v) > 1]},
        "layout": {"source": len(placement_raw), "api": len(pcb["components"]), "matches": placement_raw == placement(pcb)},
        "lines": {"source": len(lines), "api": len(native), "field_differences": line_gaps,
                  "source_by_layer": Counter(line["layerId"] for line in lines.values()),
                  "api_by_layer": Counter(line["layer"] for line in native.values()),
                  "source_only": [{"id": oid, "net": lines[oid]["netName"],
                                   "length_mil": round(hypot(lines[oid]["endX"] - lines[oid]["startX"],
                                                             lines[oid]["endY"] - lines[oid]["startY"]), 6)}
                                  for oid in sorted(lines.keys() - native.keys())],
                  "api_only": sorted(native.keys() - lines.keys())},
        "outline": {"id": outline_id, "layer": outline_layer, "source_mm": outline_mm,
                    "gerber_mm": gerber_mm, "matches": outline_mm == gerber_mm},
        "rules": {"pcb_rule_records": len(rules), "netlist_groups": {k: len(v) for k, v in pcb["netlist"]["designRule"].items()},
                  "track_width_raw": [track[k] for k in ("stroMin", "stroDef", "stroMax")],
                  "track_width_api_mm": [editor[k] for k in ("min", "default", "max")],
                  "track_matches_using_mil": all(isclose(track[a] * 0.0254, editor[b], abs_tol=1e-9)
                                                 for a, b in [("stroMin", "min"), ("stroDef", "default"), ("stroMax", "max")])},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--original", type=Path, required=True)
    args = parser.parse_args()
    data = baseline_evidence(args.run, args.original)
    destination = args.run / "baseline-crosscheck.json"
    write_json(destination, data)
    print(destination)


if __name__ == "__main__":
    main()
