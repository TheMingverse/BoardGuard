"""从合成工程到桌面展示。只替换会话传输，不依赖历史工程、固定快照或客户端。"""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from boardguard.adapters.engineering_snapshot import _disk, _files, _normalize, _session
from boardguard.core.engineering_graph import EngineeringGraph
from boardguard.core.errors import BoardGuardError
from boardguard.desktop import overview_text
from boardguard.workflow.overview import read_overview
from tests.test_engineering_snapshot import Client, atom, attr, encode, make_fixture


LIB = "b" * 32
STOCK = "fixture-stock"
PART = "Supplier Part"


def definition(kind, uid, title, source, **extra):
    return (atom("DOCHEAD", uid, dict(docType=kind, uuid=uid))
            + atom("META", "META", dict(title=title, source=source, **extra)))


class Board:
    """两个器件共网，另一个图形没有跨图编号，也没有原生引脚读数。"""

    def __init__(self, folder):
        self.index, original = make_fixture(folder)
        self.sheet = next(folder.rglob("*.esch2"))
        self.pcb = next(folder.rglob("*.epcb2"))
        self.lib = {"Convert to PCB": "yes", "Add into BOM": "yes", "Symbol": "sym",
                    "Footprint": "fp", "Value": "22nF", PART: STOCK, "Manufacturer Part": "hidden-model",
                    "Supplier": "hidden-vendor", "Description": "hidden-description"}
        self.sch, self.board = {}, {}
        self.client = Client(original.name, [], [], {})
        for n in ("1", "2"):
            uid, ref = "link" + n, "X" + n
            common = {"Unique ID": uid, "Device": "dev", "Designator": ref}
            self.sch[n] = dict(common, Symbol="sym", Footprint=None)
            self.board[n] = dict(common, Footprint="fp")
            self.client.rows.append(dict(
                id="s" + n, type="Component", uid=uid, ref=ref, convert=True,
                device=dict(uuid="dev", name="hidden-device", libraryUuid=""),
                fp=dict(uuid="fp", name="case", libraryUuid=LIB),
                pins=[dict(id="s" + n + "-pin", number="A", name="OUT")]))
            self.client.placed.append(dict(
                id="p" + n, type="Component", uid=uid, ref=ref,
                device=dict(uuid=dict(uuid="dev", name="hidden-device", source=""), libraryUuid=original.name),
                fp=dict(uuid="fp", name="case", libraryUuid=original.name),
                pads=[dict(id="p" + n + "land", parent="p" + n, number="A", net="BUS")],
                padState=[dict(primitiveId="land", padNumber="A", net="BUS")]))
            self.client.nets[uid] = dict(
                props=dict(self.lib, **common, DeviceName="hidden-device", FootprintName="case"),
                altLibs={"devices": [], "footprints": []},
                pinInfoMap={"A": dict(number="A", name="OUT", net="BUS", props={"Pin Number": "A"})})
        self.client.rows.append(dict(id="art", type="Component", uid=None, ref=None, convert=True, pins=None,
                                     device=dict(uuid="aux", name="hidden-art", libraryUuid=""), fp={"uuid": ""}))
        self.instance = self.sch["1"]
        self.placed = self.board["1"]
        self.net = self.client.nets["link1"]["props"]
        self.sch_extra = ""
        self.pcb_edit = lambda text: text

    def override(self, key, value):
        for record in (self.instance, self.placed, self.net):
            record[key] = value

    def save(self, reverse=False):
        def symbol(uid, src):
            return (definition("SYMBOL", uid, uid, src + "|" + LIB)
                    + atom("PART", uid, dict(title=uid)))

        lib = (definition("DEVICE", "dev", "hidden-device", "1" * 16, attributes=self.lib)
               + symbol("sym", "2" * 32) + atom("PIN", "pin", dict(partId="sym"))
               + attr("num", "pin", "Pin Number", "A") + attr("name", "pin", "Pin Name", "OUT")
               + definition("FOOTPRINT", "fp", "case", "3" * 32 + "|" + LIB)
               + atom("PAD", "land", dict(num="A")))
        sheet = (lib + definition("DEVICE", "aux", "hidden-art", "4" * 16,
                                  attributes=dict(Symbol="art-sym", Footprint=""))
                 + symbol("art-sym", "5" * 32)
                 + definition("SCH_PAGE", "p", "图", "", schematic="s")
                 + atom("COMPONENT", "art", dict(partId="art-sym", attrs=dict(Device="aux", Symbol="art-sym"))))
        pcb = (lib + definition("PCB", "l", "板图", "", board="b")
               + atom("NET", encode(["NET", "BUS"]), {}))
        for n in ("21" if reverse else "12"):
            sheet += atom("COMPONENT", "s" + n, dict(partId="sym"))
            for k, v in self.sch[n].items():
                sheet += attr(n + k, "s" + n, k, v)
            pcb += atom("COMPONENT", "p" + n, dict(attrs=self.board[n]))
            pcb += atom("PAD_NET", encode(["PAD_NET", "p" + n, "A", "land"]), dict(padNet="BUS"))
        self.sheet.write_text(sheet + self.sch_extra, encoding="utf8")
        self.pcb.write_text(self.pcb_edit(pcb), encoding="utf8")

    def normalized(self, reverse=False):
        self.save(reverse)
        meta, files = _files.layout(self.index)
        disk = _disk.read_disk(self.index.parent, files)
        c = self.client
        net = encode(dict(projectId=c.name, version="2.0.0", components=c.nets))
        rows, pcb = (c.rows[::-1], c.placed[::-1]) if reverse else (c.rows, c.placed)
        raw = dict(project=c.name, session="synthetic", pcb=pcb, schematic=dict(rows=rows, netlist=net, repeat=net))
        source = dict(meta=meta, capture="fixture", path=str(self.index),
                      files=_files.inventory(self.index.parent, files))
        return _normalize.normalize(meta, disk, raw, source)


class LocalTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.b = Board(self.root / "project")
        self.archive = self.root / "archive"

    def read(self, client=None, path=None):
        if client is None:
            self.b.save()
            client = self.b.client
        with (patch.object(_session, "resolve_cli", return_value="fake"),
              patch.object(_session, "_execute", client),
              patch.object(_files, "get_default_archive_root", return_value=self.archive)):
            return read_overview(path or self.b.index)

    def check(self, changes, code):
        """两种记录顺序都须在采集层或关系核心明确拒绝。"""
        for i, (key, change) in enumerate(changes.items()):
            with self.subTest(case=key):
                b = Board(self.root / (str(i) + key))
                change(b)
                for reverse in (False, True):
                    try:
                        data = b.normalized(reverse)
                    except BoardGuardError as error:
                        self.assertEqual(error.code, code)
                    else:
                        graph = EngineeringGraph(data)
                        r = graph.query(dict(op="stats"), current_scope=data["scope"])
                        self.assertEqual(r["reason"], code)
                        self.assertIsNone(r["data"])

    def test_local_capture_and_all_queries(self):
        self.b.override("Value", "0.01uF")
        self.b.override(PART, "")
        view = self.read()
        snap = view.snapshot
        self.assertEqual(self.b.client.owner["status"], "closed")
        self.assertEqual(view.limitations["mode"], "LOCAL_ONLY")
        self.assertEqual(view.limitations["localIdentity"], "VERIFIED_LINKS")
        saved = json.loads((snap.archive / "snapshot.json").read_text("utf8"))
        self.assertEqual(saved["schematic"][0]["local"]["observations"][PART]["default"]["raw"], STOCK)
        for req in (dict(op="part", ref="X1"), dict(op="connections", ref="X1"),
                    dict(op="pin", ref="X1", number="A"), dict(op="net", name="BUS"),
                    dict(op="neighbors", ref="X1"), dict(op="stats"), dict(op="unbound"),
                    dict(op="reverse", pcbId="p1"), dict(op="reverse", pcbId="p1land")):
            for r in (snap.query(req), snap.graph.query(req, current_scope=snap.scope)):
                self.assertEqual(r["status"], "OK", r)
                self.assertFalse(r["write"])
                limits = r["limitations"]
                self.assertEqual(limits["externalSource"], "UNKNOWN")
                self.assertEqual(limits["procurementIdentity"], "UNKNOWN")
                for k in ("purchase", "write", "replace", "pcbSync", "bom", "electrical"):
                    self.assertIs(limits[k], False)
                self.assertNotIn(STOCK, encode(r))
                self.assertNotIn("hidden-", encode(r))
        part = snap.query(dict(op="part", ref="X1"))["data"]
        self.assertIsNone(part["part"])
        self.assertEqual(part["details"]["value"], "0.01uF")
        self.assertEqual(part["attributes"]["Value"]["state"], "OVERRIDE_CONFIRMED")
        self.assertEqual(part["attributes"][PART]["state"], "EXPLICIT_EMPTY")
        self.assertNotIn("effective", part["attributes"][PART])
        self.assertEqual(snap.query(dict(op="reverse", pcbId="p1"))["data"], part)
        back = snap.query(dict(op="reverse", pcbId="p1land"))["data"]
        self.assertEqual(back["component"]["attributes"], part["attributes"])
        near = view.lookup(self.b.index, "part", "X1")[1]
        self.assertEqual(near["peers"][0]["identity"], part["identity"])
        self.assertEqual(near["via"]["BUS"]["others"][0]["identity"], part["identity"])
        self.assertEqual(view.unbound[0]["object"]["identity"]["local"], "UNBOUND")
        self.assertIsNone(view.unbound[0]["object"]["pins"])
        self.assertEqual(view.counts["linked"], 2)
        self.assertEqual(view.counts["pins"], 2)
        self.assertEqual(view.counts["pads"], 2)

    def test_desktop_redaction_and_value_sources(self):
        self.b.override(PART, "")
        self.b.override("Value", "33 nF")
        view = self.read()
        for blocks in (overview_text.summary(view), overview_text.sources(view), overview_text.unbound(view)):
            self.assertIn("外部器件库来源未知", encode(blocks))
            self.assertNotIn(STOCK, encode(blocks))
        for kind, key, expected in (("part", "X1", "明确清空"), ("part", "X2", "实例未填写"),
                                    ("net", "BUS", "焊盘"), ("part", "Z", "未找到")):
            shown = encode(overview_text.lookup_text(view, self.b.index, kind, key))
            self.assertIn(expected, shown)
            self.assertIn("采购身份未核实", shown)
            self.assertNotIn(STOCK, shown)
            self.assertNotIn("hidden-", shown)
            if key == "X1":
                self.assertIn("33 nF", shown)
                self.assertIn("库默认值 22nF", shown)

    def test_strict_control_with_existing_properties(self):
        index, client = make_fixture(self.root / "strict")
        view = self.read(client, index)
        self.assertEqual(view.limitations["mode"], "STRICT")
        body = encode(overview_text.lookup_text(view, index, "part", "X7"))
        self.assertIn("sku-传感器0", body)
        self.assertIn("未核实实际采购物料", body)

    def test_strict_source_cannot_fall_back(self):
        index, client = make_fixture(self.root / "strict")
        client.rows[0]["device"]["libraryUuid"] = ""
        with self.assertRaises(BoardGuardError) as caught:
            self.read(client, index)
        self.assertEqual(caught.exception.code, "LIBRARY_SOURCE")

    def test_explicit_missing_and_empty(self):
        self.b.override("Value", "22nF")
        self.b.instance[PART] = STOCK
        for reverse in (False, True):
            data = self.b.normalized(reverse)
            graph = EngineeringGraph(data)
            for ref, state in (("X1", "EXPLICIT_MATCH"), ("X2", "DEFAULT_MATCHES_NETLIST")):
                r = graph.query(dict(op="part", ref=ref), current_scope=data["scope"])
                self.assertEqual(r["data"]["attributes"]["Value"]["state"], state)
                self.assertEqual(r["data"]["attributes"][PART]["state"], state)
                self.assertNotIn(STOCK, encode(r))

    def test_missing_default(self):
        del self.b.lib[PART], self.b.lib["Value"]
        for wire in self.b.client.nets.values():
            del wire["props"][PART], wire["props"]["Value"]
        self.b.override("Value", "10pF")
        view = self.read()
        p = view.lookup(self.b.index, "part", "X1")[0]["data"]
        self.assertEqual(p["attributes"][PART]["state"], "ABSENT")
        self.assertEqual(p["attributes"]["Value"]["state"], "EXPLICIT_NO_DEFAULT")

    def test_cleared_number_must_not_be_refilled(self):
        self.b.override(PART, "")
        self.b.net[PART] = STOCK
        with self.assertRaises(BoardGuardError) as caught:
            self.read()
        self.assertEqual(caught.exception.code, "NETLIST_ATTRIBUTE_CONFLICT")
        self.assertFalse(list(self.archive.rglob("snapshot.json")))

    def test_illegal_values_and_inheritance(self):
        for value, code in ((None, "UNSUPPORTED_NULL"), ("  ", "UNSUPPORTED_WHITESPACE"),
                            (False, "INVALID_ATTRIBUTE"), ("1k ", "INVALID_TEXT")):
            self.b.override(PART, value)
            data = self.b.normalized()
            r = EngineeringGraph(data).query(dict(op="part", ref="X1"), current_scope=data["scope"])
            self.assertEqual(r["reason"], code)
            self.assertIsNone(r["data"])
        self.check({"invented": lambda b: b.net.update({PART: "different"}),
                    "missing": lambda b: b.net.pop(PART)}, "UNSUPPORTED_INHERITANCE")
        self.check({"material": lambda b: b.override(PART, "another"),
                    "model": lambda b: b.override("Manufacturer Part", "another")}, "UNSUPPORTED_OVERRIDE")
        self.check({"pcb": lambda b: b.placed.update(Value="47nF")}, "PCB_ATTRIBUTE_CONFLICT")
        for key, value in ((PART, ""), ("Value", "1nF")):
            self.check({key: lambda b: (b.net.update({key: value}), b.instance.update({key: value}))},
                       "PCB_CONFIRMATION_REQUIRED")
        self.check({"unit": lambda b: (b.instance.update(Value="0.022uF"), b.placed.update(Value="0.022uF"))},
                   "NETLIST_ATTRIBUTE_CONFLICT")

    def test_conflicting_library_sources(self):
        self.check({
            "fake": lambda b: b.client.rows[0]["device"].update(libraryUuid="1" * 16),
            "null": lambda b: b.client.rows[0]["device"].update(libraryUuid=None),
            "pcb": lambda b: b.client.placed[0]["device"].update(libraryUuid=LIB),
            "fp": lambda b: b.client.rows[0]["fp"].update(libraryUuid=""),
        }, "LIBRARY_SOURCE")
        self.check({"alias": lambda b: b.instance.update(libraryUuid="alt")}, "AMBIGUOUS_LIBRARY")
        self.check({"label": lambda b: b.instance.update(DeviceName=encode(
            dict(name="hidden-device", uuid="dev", source="alt")))}, "LABEL_CONFLICT")
        self.check({"source": lambda b: b.client.placed[0]["device"]["uuid"].update(source="foreign")},
                   "PCB_LIBRARY")
        self.check({"secondary": lambda b: b.client.nets["link1"]["altLibs"]["devices"].append("dev")},
                   "ALT_LIBS")

    def test_contradictory_shared_definitions(self):
        for find, replace, code in (
            ("1" * 16, "f" * 16, "DEVICE_DEFINITION_CONFLICT"),
            ("1" * 16, "e" * 32 + "|" + LIB, "MIXED_SOURCE_PROFILE"),
            ('"num": "A"', '"num": "D"', "FOOTPRINT_DEFINITION_CONFLICT"),
            ('"OUT"', '"wrong"', "SYMBOL_DEFINITION_CONFLICT"),
            ('"22nF"', "null", "DEVICE_DEFINITION_CONFLICT"),
        ):
            with self.subTest(code=code):
                self.b.pcb_edit = lambda text: text.replace(find, replace)
                with self.assertRaises(BoardGuardError) as error:
                    self.b.normalized()
                self.assertEqual(error.exception.code, code)

    def test_missing_shared_definitions(self):
        for kind, uid in (("SYMBOL", "sym"), ("DEVICE", "dev"), ("FOOTPRINT", "fp")):
            with self.subTest(kind=kind):
                def remove(text):
                    sections = text.split('{"type": "DOCHEAD"')
                    return sections[0] + "".join('{"type": "DOCHEAD"' + item for item in sections[1:]
                                                  if not item.startswith(', "id": "' + uid + '"'))
                self.b.pcb_edit = remove
                with self.assertRaises(BoardGuardError) as error:
                    self.b.normalized()
                self.assertEqual(error.exception.code, "INCOMPLETE_" + kind)

    def test_duplicates_and_wrong_identity(self):
        self.check({"attr": lambda b: setattr(b, "sch_extra", attr("again", "s1", "Device", "dev"))},
                   "DUPLICATE_ATTRIBUTE")
        self.check({"record": lambda b: setattr(b, "sch_extra", attr("1Device", "s1", "Device", "dev"))},
                   "DUPLICATE_RECORD")
        self.check({"doc": lambda b: setattr(b, "sch_extra", definition("SYMBOL", "sym", "sym", "f" * 16))},
                   "DOCUMENT_IDENTITY")
        self.check({"duplicate": lambda b: b.client.rows[0].update(uid="link2")}, "DUPLICATE_UID")
        self.check({"row": lambda b: b.client.rows[0].update(id="s2")}, "DUPLICATE_ID")
        self.check({"binding": lambda b: b.instance.update(Device="aux")}, "DEVICE_CONFLICT")
        self.check({"ref": lambda b: b.net.update(Designator="Z9"),
                    "fp": lambda b: b.net.update(FootprintName="unknown")}, "NETLIST_IDENTITY")
        self.check({"ambiguous": lambda b: (b.client.placed[0].update(ref="X2"),
                                            b.placed.update(Designator="X2"))}, "DUPLICATE_REF")

    def test_conversion_footprints_and_unbound(self):
        self.check({"native": lambda b: b.client.rows[0].update(convert=False)}, "NOT_ON_BOARD")
        self.check({"convert": lambda b: b.instance.update({"Convert to PCB": "no"})},
                   "NETLIST_ATTRIBUTE_CONFLICT")
        self.check({"pcb": lambda b: b.placed.update(Footprint=None)}, "FOOTPRINT")
        self.check({"empty": lambda b: b.client.rows[0].update(fp={"uuid": ""})}, "MISSING_FOOTPRINT")
        self.check({"unbound": lambda b: b.client.rows[-1].update(fp=None)}, "UNBOUND_AMBIGUOUS")
        self.check({"null": lambda b: b.client.rows[-1]["fp"].update(libraryUuid="")}, "MISSING_FOOTPRINT")

    def test_endpoint_and_net_conflicts(self):
        self.check({"missing": lambda b: b.client.rows[0]["pins"].clear(),
                    "changed": lambda b: b.client.rows[0]["pins"][0].update(number="Z")}, "PIN_INVENTORY")
        self.check({"pin": lambda b: b.client.rows[0]["pins"][0].update(name="X")}, "PIN_IDENTITY")
        self.check({"pinNet": lambda b: b.client.nets["link1"]["pinInfoMap"]["A"].update(net="X")},
                   "NET_MISMATCH")
        self.check({"pad": lambda b: b.client.placed[0].update(pads=[], padState=[])}, "PAD_INVENTORY")
        self.check({"owner": lambda b: b.client.placed[0]["pads"][0].update(parent="p2"),
                    "state": lambda b: b.client.placed[0]["padState"][0].update(net="X")}, "PAD_CONFLICT")
        self.b.pcb_edit = lambda s: s.replace(atom("NET", encode(["NET", "BUS"]), {}), "")
        with self.assertRaises(BoardGuardError) as caught:
            self.b.normalized()
        self.assertEqual(caught.exception.code, "NET_INVENTORY")

    def test_core_rejects_lost_or_injected_limits(self):
        base = self.b.normalized()
        for mutation in (
            lambda d: d.pop("sourceMode"), lambda d: d.update(sourceMode="STRICT"),
            lambda d: d.update(sourceMode="VERIFIED"), lambda d: d.update(write=True),
            lambda d: d["pcb"][0].pop("local"),
            lambda d: d["schematic"][0]["local"].update(libraryUuid="fake"),
            lambda d: d["schematic"][0]["local"].update(procurementIdentity="VERIFIED"),
            lambda d: d["schematic"][0]["local"]["observations"][PART].pop("repeat"),
            lambda d: d["schematic"][0]["local"]["observations"][PART]["repeat"].update(raw="invented"),
            lambda d: d["pcb"][0]["local"]["observations"][PART]["pcbDefault"].update(raw=None),
            lambda d: d["schematic"][0]["details"].update(manufacturerPart="leak"),
            lambda d: d["schematic"][2]["details"].update(deviceName="leak"),
            lambda d: d["schematic"][0]["details"].update(value="4k"),
            lambda d: d["schematic"][0]["pins"][0].update(part="leak"),
            lambda d: d["pcb"][0]["pads"][0]["scope"].update(page="foreign"),
            lambda d: [row.update(part="leak") for row in d["pcb"] + d["schematic"]],
        ):
            with self.subTest(line=mutation.__code__.co_firstlineno):
                data = deepcopy(base)
                mutation(data)
                graph = EngineeringGraph(data)
                for req in (dict(op="stats"), dict(op="reverse", pcbId="p1land"), dict(op="unbound")):
                    reply = graph.query(req, current_scope=base["scope"])
                    self.assertNotEqual(reply["status"], "OK")
                    self.assertIsNone(reply["data"])

    def test_no_scope_or_permission_escalation(self):
        data = self.b.normalized()
        graph = EngineeringGraph(data)
        req = dict(op="part", ref="X1")
        scope = data["scope"]
        for k in scope:
            reply = graph.query(req, current_scope=dict(scope, **{k: "other"}))
            self.assertIsNone(reply["data"])
            self.assertEqual(reply["reason"], "STALE_SNAPSHOT" if k == "snapshot" else "SCOPE_MISMATCH")
        for key in ("write", "purchase", "sourceMode", "current_scope", "replace"):
            reply = graph.query(dict(req, **{key: "yes"}), current_scope=scope)
            self.assertEqual(reply["status"], "INVALID_INPUT")
        original = graph.query(req, current_scope=scope)
        original["limitations"]["write"] = True
        original["data"]["attributes"][PART].clear()
        fresh = graph.query(req, current_scope=scope)
        self.assertFalse(fresh["limitations"]["write"])
        self.assertTrue(fresh["data"]["attributes"][PART])
        graph.invalidate()
        self.assertIsNone(graph.query(req, current_scope=scope)["data"])

    def test_readback_cannot_relabel_project_session_or_raw(self):
        collect = _session.Capture.collect
        for mutation in (lambda raw: raw.update(session="other"),
                         lambda raw: raw.update(project="other"),
                         lambda raw: raw["pcb"].reverse()):
            def changed(session):
                raw = collect(session)
                mutation(raw)
                return raw
            self.b.client.active = self.b.client.owner = None
            with patch.object(_session.Capture, "collect", changed), self.assertRaises(BoardGuardError) as caught:
                self.read()
            self.assertEqual(caught.exception.code, "CAPTURE_BINDING")
        self.assertFalse(list(self.archive.rglob("snapshot.json")))

    def test_changed_source_archive(self):
        def edit(step, response):
            if step == "open":
                (Path(response["path"]).parents[1] / "source.json").write_text("{}", encoding="utf8")
        self.b.client.edit = edit
        with self.assertRaises(BoardGuardError) as caught:
            self.read()
        self.assertEqual(caught.exception.code, "CAPTURE_ARCHIVE_CHANGED")

    def test_overview_refuses_downgraded_neighbor(self):
        view = self.read()
        query = view.snapshot.query

        def changed(request):
            reply = query(request)
            if request["op"] == "neighbors":
                reply["limitations"]["mode"] = "STRICT"
            return reply

        with patch.object(view.snapshot, "query", changed), self.assertRaises(BoardGuardError):
            view.lookup(self.b.index, "part", "X1")
        self.assertEqual(query(dict(op="stats"))["reason"], "STALE_SNAPSHOT")

    def test_local_overview_window(self):
        import tkinter as tk
        from unittest.mock import Mock

        from boardguard.desktop.app import BoardGuardDesktopApp
        from tests.test_desktop_overview import body, wait_for

        self.b.override("Value", "47nF")
        self.b.override(PART, "")
        self.b.save()
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        store = Mock()
        app = BoardGuardDesktopApp(root, env={}, credential_store=store, defer_model_credentials=True)
        dialog = app.open_overview_dialog()
        dialog.window.withdraw()
        dialog.path.set(str(self.b.index))
        with (patch.object(_session, "resolve_cli", return_value="fake"),
              patch.object(_session, "_execute", self.b.client),
              patch.object(_files, "get_default_archive_root", return_value=self.archive)):
            self.assertTrue(dialog.read())
            wait_for(root, lambda: not app.overview.busy)
            self.assertIn("已核实本地工程", body(dialog.summary))
            for kind, key, expected in (("part", "X1", "明确清空"), ("net", "BUS", "X2")):
                dialog.kind.set(kind)
                dialog.key.set(key)
                self.assertTrue(dialog.search())
                wait_for(root, lambda: not app.overview.busy)
                self.assertIn(expected, body(dialog.results))
                for box in (dialog.results, dialog.sources, dialog.objects):
                    self.assertIn("外部器件库来源未知", body(box))
                    self.assertNotIn(STOCK, body(box))
                    self.assertNotIn("hidden-", body(box))
        store.load.assert_not_called()

    def test_missing_limit_cannot_reach_display(self):
        view = self.read()
        query = view.snapshot.query

        def changed(request):
            reply = query(request)
            if request["op"] == "part":
                reply.pop("limitations")
            return reply

        with patch.object(view.snapshot, "query", changed), self.assertRaises(BoardGuardError):
            overview_text.lookup_text(view, self.b.index, "part", "X1")
        self.assertEqual(query(dict(op="stats"))["reason"], "STALE_SNAPSHOT")

    def test_wrong_context_and_failed_session_cleanup(self):
        for target, code in (("schematic", "CONTEXT_MISMATCH"), ("close", "CLOSE_UNCONFIRMED")):
            def edit(step, value):
                if step == "schematic" and target == step:
                    value["pre"]["pages"][0]["uuid"] = "not-this-page"
                if step == "close" and target == step:
                    value["status"] = "alive"

            self.b.client.active = self.b.client.owner = None
            self.b.client.edit = edit
            with self.assertRaises(BoardGuardError) as caught:
                self.read()
            self.assertEqual(caught.exception.code, code)
        self.assertFalse(list(self.archive.rglob("snapshot.json")))
