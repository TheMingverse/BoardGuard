"""独立合成的单板工程。无需磁盘工程、运行记录、模型或编辑器。"""

from copy import deepcopy
import json
import unittest

from boardguard.core.engineering_graph import EngineeringGraph


def _snapshot(project, board, sheet, pcb, revision):
    scope = dict(project=project, board=board, schematic="drawing-" + project,
                 page=sheet, pcb=pcb, snapshot=revision)
    return dict(scope=scope, valid=True, evidence=[project + "/tree"],
                schematic=[], pcb=[], retired=[])


def _record(data, side, key):
    return dict(scope=data["scope"].copy(), id=key, evidence=[f"{side}/{key}"])


def _pair(data, ref, uid, sch_id, pcb_id, device, pins):
    common = dict(ref=ref, uid=uid, device=device, footprint="pkg-" + device, part="sku-" + device)
    sch = dict(_record(data, "sch", sch_id), **common, pins=[], expected=[])
    pcb = dict(_record(data, "layout", pcb_id), **common, pads=[], expected=[])
    for number, name, net, pad_ids in pins:
        pin_id = f"{sch_id}:{number}"
        pin = dict(_record(data, "symbol", pin_id), parent=sch_id, name=name,
                   number=number, net=net)
        sch["pins"].append(pin)
        sch["expected"].append(pin_id)
        for i, pad_id in enumerate(pad_ids):
            pad = dict(_record(data, "land", pad_id), parent=pcb_id, number=number,
                       localId=f"local-{number}-{i}", net=net)
            pcb["pads"].append(pad)
            pcb["expected"].append(pad_id)
    data["schematic"].append(sch)
    data["pcb"].append(pcb)


def _sensor():
    s = _snapshot("bench", "sensor", "analog", "top", "capture-7")
    _pair(s, "X7", "u-0", "symbol-a", "chip-a", "probe", [
        ("A", "read", "DATA", ["left", "right"]), ("B", "return", "V-", ["base"]),
        ("C", "unused", "", ["spare"]),
    ])
    _pair(s, "AMP8", "u-1", "symbol-b", "chip-b", "driver", [
        ("in", "input", "DATA", ["receive"]), ("out", "output", "MON", ["send"]),
        ("0", "ground", "V-", ["g1"]), ("1", "shield", "V-", ["g2"]),
    ])
    _pair(s, "TP90", "u-2", "symbol-c", "chip-c", "test", [
        ("x", "test", "MON", ["contact"]), ("y", "open", "", ["unused"]),
    ])
    s["schematic"][0]["details"] = dict(supplier="示例商", value="25 mV")
    s["pcb"][0]["details"] = dict(footprintName="圆形", supplier="示例商")
    s["pcb"].append(dict(_record(s, "layout", "mark"), ref="LOGO", uid="", device="mark",
                         footprint="ink", part=None, pads=None, expected=None))
    s["schematic"].append(dict(_record(s, "sch", "note"), ref=None, uid=None, device=None,
                               footprint=None, part=None, pins=None, expected=None))
    s["retired"].append(dict(_record(s, "deleted", "archived-chip"), side="pcb"))
    return s


def _heater():
    s = _snapshot("thermal", "功率板", "功率页", "back", "iteration β")
    # 故意复用另一工程的位号、器件 ID、焊盘 ID、UID。第二个器件两侧 ID 恰好相同。
    _pair(s, "X7", "u-0", "symbol-a", "chip-a", "jumper", [
        ("11", "输入", "热区/一", ["left"]),
    ])
    _pair(s, "加热片-东", "独立件", "dual", "dual", "heater", [
        ("正", "+", "热区/一", ["电极+"]), ("负", "-", "回路", ["电极-"]),
    ])
    return s


class GraphQueries(unittest.TestCase):
    def setUp(self):
        self.input = _sensor()
        self.scope = self.input["scope"].copy()
        self.graph = EngineeringGraph(self.input)

    def query(self, op, expected="OK", **params):
        result = self.graph.query(dict(op=op, **params), current_scope=self.scope)
        self.assertEqual(result["status"], expected, result)
        self.assertIs(result["write"], False)
        self.assertEqual(json.loads(json.dumps(result, allow_nan=False)), result)
        return result["data"]

    def test_counts_only_linked_endpoints(self):
        self.assertEqual(self.query("stats"), dict(
            linked=3, schRaw=4, pcbCount=4, pins=9, pads=10, namedNets=3,
            emptyNetPads=2, unbound=dict(schematic=1, pcb=1),
        ))

    def test_identity_and_scope_of_claims(self):
        result = self.graph.query({"op": "part", "ref": "X7"}, current_scope=self.scope)
        self.assertEqual(result["scope"], self.scope)
        self.assertEqual(result["basis"], "CALLER_DECLARED_SNAPSHOT")
        self.assertEqual(result["evidence"], ["bench/tree"])
        p = result["data"]
        self.assertEqual((p["uid"], p["schId"], p["pcbId"]), ("u-0", "symbol-a", "chip-a"))
        self.assertEqual((p["device"], p["part"], p["footprint"]), ("probe", "sku-probe", "pkg-probe"))
        self.assertEqual(p["details"], dict(supplier="示例商", value="25 mV", footprintName="圆形"))
        self.assertEqual(p["evidence"], {"schematic": ["sch/symbol-a"], "pcb": ["layout/chip-a"]})
        self.assertEqual(p["connections"], self.query("connections", ref="X7"))

    def test_multiple_physical_pads_and_reverse(self):
        pin = self.query("pin", ref="X7", number="A")
        self.assertEqual(pin["evidence"]["pin"], ["symbol/symbol-a:A"])
        self.assertEqual([p["padId"] for p in pin["pads"]], ["left", "right"])
        for pad in pin["pads"]:
            back = self.query("reverse", pcbId=pad["padId"])
            self.assertEqual(back["matchedPad"], pad)
            self.assertEqual(back["endpoint"], pin)
            self.assertEqual(back["component"]["schId"], "symbol-a")
            self.assertEqual(pad["evidence"], ["land/" + pad["padId"]])
        self.assertEqual(self.query("reverse", pcbId="chip-a"), self.query("part", ref="X7"))

    def test_logical_and_physical_counts(self):
        result = self.query("net", name="DATA")
        self.assertEqual((result["pinCount"], result["padCount"]), (2, 3))
        self.assertEqual([(e["ref"], e["number"]) for e in result["endpoints"]],
                         [("AMP8", "in"), ("X7", "A")])

    def test_no_transitive_or_duplicate_neighbor(self):
        result = self.query("neighbors", ref="X7")
        self.assertEqual(result["peers"], [{"ref": "AMP8", "sharedNets": ["DATA", "V-"]}])
        self.assertEqual(len(result["via"]["V-"]["others"]), 2)
        self.assertEqual(len(result["omittedUnnamedPins"]), 1)
        self.assertNotIn("", result["via"])
        other = self.query("neighbors", ref="AMP8")
        self.assertEqual(len(other["via"]["V-"]["source"]), 2)
        self.assertEqual([p["ref"] for p in other["peers"]], ["TP90", "X7"])

    def test_empty_net_names_are_local(self):
        self.assertEqual(self.query("pin", ref="X7", number="C")["netState"], "EMPTY_NAME")
        self.assertEqual(self.query("reverse", pcbId="unused")["endpoint"]["net"], "")
        self.query("net", "INVALID_INPUT", name="")
        self.assertEqual([x["ref"] for x in self.query("neighbors", ref="TP90")["peers"]], ["AMP8"])

    def test_unbound_is_distinct_from_missing(self):
        rows = self.query("unbound")
        self.assertEqual([(x["side"], x["object"]["id"]) for x in rows],
                         [("schematic", "note"), ("pcb", "mark")])
        for op in ("part", "neighbors", "connections"):
            self.assertEqual(self.query(op, "INSUFFICIENT_EVIDENCE", ref="LOGO"), rows[1])
        self.assertIsNone(self.query("reverse", "INSUFFICIENT_EVIDENCE", pcbId="mark")["object"]["pads"])
        self.query("pin", "INSUFFICIENT_EVIDENCE", ref="LOGO", number="A")
        self.query("reverse", "INSUFFICIENT_EVIDENCE", pcbId="archived-chip")
        self.query("part", "NOT_FOUND", ref="x7")
        self.query("pin", "NOT_FOUND", ref="X7", number="unlisted")
        self.query("net", "NOT_FOUND", name="Data")
        self.query("reverse", "NOT_FOUND", pcbId="symbol-a")
        self.query("reverse", "NOT_FOUND", pcbId="local-A-0")

    def test_unbound_with_observed_pad_is_not_a_linked_peer(self):
        mark = self.input["pcb"][-1]
        mark.update(expected=["visible"], pads=[
            dict(_record(self.input, "land", "visible"), parent="mark", net="DATA", number="m")
        ])
        self.graph = EngineeringGraph(self.input)
        self.assertEqual(self.query("reverse", "INSUFFICIENT_EVIDENCE", pcbId="visible")["object"]["id"], "mark")
        self.assertEqual(self.query("net", name="DATA")["padCount"], 3)
        self.assertEqual(len(self.query("neighbors", ref="X7")["peers"]), 1)

    def test_project_reuses_designators_and_ids(self):
        data = _heater()
        second = EngineeringGraph(data)
        def other(op, **kw):
            result = second.query(dict(op=op, **kw), current_scope=data["scope"])
            self.assertEqual(result["status"], "OK")
            return result["data"]
        self.assertEqual(other("stats")["linked"], 2)
        self.assertEqual(other("part", ref="X7")["device"], "jumper")
        self.assertEqual(other("reverse", pcbId="left")["endpoint"]["number"], "11")
        self.assertEqual(self.query("reverse", pcbId="left")["endpoint"]["number"], "A")
        self.assertEqual(other("reverse", pcbId="dual")["ref"], "加热片-东")
        self.assertEqual(other("neighbors", ref="X7")["peers"],
                         [{"ref": "加热片-东", "sharedNets": ["热区/一"]}])
        response = second.query(dict(op="reverse", pcbId="left"), current_scope=self.scope)
        self.assertEqual(response["status"], "CONFLICT")
        self.assertIsNone(response["data"])

    def test_order_independence(self):
        data = deepcopy(self.input)
        for side, key in (("schematic", "pins"), ("pcb", "pads")):
            data[side].reverse()
            for row in data[side]:
                if row[key]:
                    row[key].reverse()
                    row["expected"].reverse()
        shuffled = EngineeringGraph(data)
        requests = [dict(op="part", ref="X7"), dict(op="neighbors", ref="AMP8"), dict(op="net", name="DATA"),
                    dict(op="stats"), dict(op="unbound"), dict(op="reverse", pcbId="right")]
        for request in requests:
            before = self.graph.query(request, current_scope=self.scope)
            self.assertEqual(before["status"], "OK")
            self.assertEqual(before, shuffled.query(request, current_scope=self.scope))

    def test_consistent_rename_keeps_binding(self):
        for side in ("schematic", "pcb"):
            self.input[side][0]["ref"] = "测温端"
            self.input[side][0]["uid"] = "replacement-identity"
        self.graph = EngineeringGraph(self.input)
        self.assertEqual(self.query("reverse", pcbId="left")["endpoint"]["ref"], "测温端")
        self.assertEqual(self.query("part", ref="测温端")["uid"], "replacement-identity")
        self.query("part", "NOT_FOUND", ref="X7")

    def test_mutating_nested_inputs_does_not_change_graph(self):
        before = self.query("part", ref="X7")
        self.input["scope"].clear()
        self.input["evidence"].clear()
        self.input["schematic"][0]["details"]["supplier"] = "changed"
        self.input["pcb"][0]["pads"][0]["evidence"].append("changed")
        self.input["pcb"][0]["pads"][0]["net"] = "changed"
        self.input["pcb"][-1]["evidence"].clear()
        self.input.clear()
        self.assertEqual(self.query("part", ref="X7"), before)
        self.assertEqual(self.query("unbound")[1]["object"]["evidence"], ["layout/mark"])
        self.assertEqual(self.graph.query(dict(op="stats"), current_scope=self.scope)["evidence"], ["bench/tree"])

    def test_mutating_nested_responses_does_not_change_graph(self):
        for req in (dict(op="neighbors", ref="X7"), dict(op="unbound"), dict(op="stats"),
                    dict(op="reverse", pcbId="left"), dict(op="part", ref="X7"), dict(op="net", name="DATA")):
            response = self.graph.query(req, current_scope=self.scope)
            original = deepcopy(response)
            def pollute(value):
                if isinstance(value, (list, dict)):
                    for item in value.values() if isinstance(value, dict) else value:
                        pollute(item)
                    value.clear()
            pollute(response)
            self.assertEqual(self.graph.query(req, current_scope=self.scope), original)

    def test_active_scope_is_mandatory_and_not_model_controlled(self):
        request = dict(op="part", ref="X7")
        self.assertEqual(self.graph.query(request)["reason"], "CURRENT_SCOPE_REQUIRED")
        for key in self.scope:
            wrong = dict(self.scope, **{key: "different"})
            reply = self.graph.query(request, current_scope=wrong)
            expected = "INSUFFICIENT_EVIDENCE" if key == "snapshot" else "CONFLICT"
            self.assertEqual(reply["status"], expected)
            self.assertIsNone(reply["data"])
        self.query("part", "INVALID_INPUT", ref="X7", scope=self.scope)
        self.query("part", ref="X7")
        self.graph.invalidate()
        self.query("part", "INSUFFICIENT_EVIDENCE", ref="X7")
        self.query("stats", "INSUFFICIENT_EVIDENCE")

    def test_invalid_request_types_and_fields(self):
        invalid = [None, False, [], {}, {"op": []}, {"op": "update"}, {"op": "neighbors"},
                   {"op": "pin", "ref": "X7", "number": 1}, {"op": "stats", "write": True},
                   {"op": "reverse", "id": "chip-a"}, {"op": "part", 1: "X7"}]
        invalid.extend(dict(op="part", ref=x) for x in ("", " X7", "X7 ", "\x00", {}, [], False, None))
        for req in invalid:
            answer = self.graph.query(req, current_scope=self.scope)
            self.assertEqual(answer["status"], "INVALID_INPUT")
            self.assertIsNone(answer["data"])
            self.assertIs(answer["write"], False)



class InvalidSnapshots(unittest.TestCase):
    def setUp(self):
        self.data = _sensor()
        self.scope = self.data["scope"].copy()
        self.sch = self.data["schematic"][0]
        self.pcb = self.data["pcb"][0]

    def reject(self, reason, status="CONFLICT"):
        graph = EngineeringGraph(self.data)
        for request in (dict(op="part", ref="TP90"), dict(op="net", name="MON"),
                        dict(op="reverse", pcbId="left"), dict(op="stats")):
            answer = graph.query(request, current_scope=self.scope)
            self.assertEqual((answer["status"], answer["reason"]), (status, reason), answer)
            self.assertIsNone(answer["data"])
            self.assertIs(answer["write"], False)
            json.dumps(answer, allow_nan=False)
            answer["locations"].clear()
            self.assertTrue(graph.query(request, current_scope=self.scope)["locations"])

    def test_same_ref_different_uid(self):
        self.sch["uid"] = "fresh"
        self.reject("AMBIGUOUS_REF")

    def test_same_ref_without_uid_never_links(self):
        self.sch["uid"] = self.pcb["uid"] = ""
        self.reject("AMBIGUOUS_REF")

    def test_mixed_engineering_projects_with_reused_ids(self):
        self.data["pcb"][0] = _heater()["pcb"][0]
        self.reject("SCOPE_MISMATCH")

    def test_wrong_scope_nested_rows(self):
        for target in (self.sch, self.sch["pins"][0], self.pcb, self.pcb["pads"][1],
                       self.data["pcb"][-1], self.data["retired"][0]):
            for key in self.scope:
                with self.subTest(key=key, object_id=target["id"]):
                    target["scope"][key] = "other"
                    if key == "snapshot":
                        self.reject("STALE_SNAPSHOT", "INSUFFICIENT_EVIDENCE")
                    else:
                        self.reject("SCOPE_MISMATCH")
                    target["scope"][key] = self.scope[key]

    def test_invalidated_or_unconfirmed_snapshot(self):
        for bad in (False, 1, None, "true"):
            self.data["valid"] = bad
            self.reject("STALE_SNAPSHOT", "INSUFFICIENT_EVIDENCE")

    def test_missing_scope_and_evidence(self):
        for row in (self.data, self.sch, self.pcb["pads"][0], self.data["schematic"][-1]):
            refs = row["evidence"]
            for bad in ([], [""], ["valid", None], "source", [" "], None):
                row["evidence"] = bad
                self.reject("MISSING_EVIDENCE", "INSUFFICIENT_EVIDENCE")
            row["evidence"] = refs
            del row["scope"]["page"]
            self.reject("MISSING_FIELD", "INSUFFICIENT_EVIDENCE")
            row["scope"]["page"] = self.scope["page"]

    def test_duplicate_uid_ref_or_id(self):
        for side in ("schematic", "pcb"):
            first, second = self.data[side][:2]
            for name, error in (("uid", "DUPLICATE_UID"), ("ref", "DUPLICATE_REF"), ("id", "DUPLICATE_ID")):
                saved = second[name]
                second[name] = first[name]
                self.reject(error)
                second[name] = saved

    def test_collision_between_component_and_pad(self):
        self.data["pcb"][-1]["id"] = self.pcb["pads"][0]["id"]
        self.reject("DUPLICATE_ID")

    def test_retired_and_active_collision(self):
        self.data["retired"][0]["id"] = self.pcb["pads"][1]["id"]
        self.reject("DUPLICATE_ID")

    def test_duplicate_pin_number(self):
        self.sch["pins"][0]["number"] = "B"
        self.reject("DUPLICATE_PIN_NUMBER")

    def test_duplicate_local_or_global_pad_id(self):
        a, b = self.pcb["pads"][:2]
        b["localId"] = a["localId"]
        self.reject("DUPLICATE_LOCAL_PAD")
        b["id"] = a["id"]
        self.reject("DUPLICATE_ID")

    def test_one_side_changed_identity(self):
        for field in ("ref", "device", "footprint", "part"):
            original = self.sch[field]
            self.sch[field] = "changed"
            self.reject("IDENTITY_MISMATCH")
            self.sch[field] = original
        self.sch["details"]["supplier"] = "different"
        self.reject("ATTRIBUTE_MISMATCH")

    def test_missing_identity_is_not_a_match(self):
        for field in ("device", "footprint", "ref"):
            value = self.pcb[field]
            self.pcb[field] = None
            self.reject("INCOMPLETE_IDENTITY", "INSUFFICIENT_EVIDENCE")
            self.pcb[field] = value
        self.data["pcb"].pop(0)
        self.reject("UNPAIRED_UID", "INSUFFICIENT_EVIDENCE")

    def test_missing_pin_or_no_matching_pad(self):
        self.sch["pins"].pop()
        self.reject("ENDPOINT_INVENTORY", "INSUFFICIENT_EVIDENCE")
        self.sch["expected"].pop()
        self.reject("PIN_PAD_COVERAGE", "INSUFFICIENT_EVIDENCE")

    def test_second_same_number_pad_lost(self):
        self.pcb["pads"].pop(1)
        self.reject("ENDPOINT_INVENTORY", "INSUFFICIENT_EVIDENCE")

    def test_corrupt_endpoint_inventory(self):
        self.sch["expected"][0] = "other"
        self.reject("ENDPOINT_INVENTORY")
        self.sch["expected"][0] = self.sch["expected"][1]
        self.reject("DUPLICATE_EXPECTED_ID")

    def test_network_conflict_including_single_duplicate_pad(self):
        self.pcb["pads"][1]["net"] = "V-"
        self.reject("NET_MISMATCH")
        self.pcb["pads"][1]["net"] = "DATA"
        self.pcb["pads"][-1]["net"] = "DATA"
        self.reject("NET_MISMATCH")

    def test_invalid_net_is_not_empty_net(self):
        for invalid in (None, False, [], " ", "DATA ", "\t"):
            self.sch["pins"][0]["net"] = invalid
            self.reject("INVALID_NET", "INSUFFICIENT_EVIDENCE")

    def test_foreign_parent(self):
        self.sch["pins"][0]["parent"] = "symbol-b"
        self.reject("WRONG_PARENT")
        self.sch["pins"][0]["parent"] = "symbol-a"
        self.pcb["pads"][1]["parent"] = "chip-b"
        self.reject("WRONG_PARENT")

    def test_bad_records_do_not_grant_capabilities(self):
        for row in (self.data, self.pcb, self.sch["pins"][0], self.pcb["details"]):
            row["write"] = True
            self.reject("UNEXPECTED_FIELD", "INVALID_INPUT")
            del row["write"]
        self.sch["uid"] = ["first", "second"]
        self.reject("INVALID_ATTRIBUTE", "INVALID_INPUT")

    def test_missing_either_endpoint_read(self):
        self.sch["pins"] = None
        self.reject("EXPECTED_LIST", "INSUFFICIENT_EVIDENCE")
        self.sch.update(pins=[], expected=[])
        self.reject("NO_ENDPOINTS", "INSUFFICIENT_EVIDENCE")


if __name__ == "__main__":
    unittest.main()
