"""完全离线。独立构造源文件、CLI 会话及画布数据，经正式入口读取。"""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from boardguard.adapters.engineering_snapshot import read_engineering_snapshot
from boardguard.adapters.engineering_snapshot import _session
from boardguard.core.engineering_graph import EngineeringGraph
from boardguard.core.errors import BoardGuardError


def encode(value):
    return json.dumps(value, ensure_ascii=False)


def atom(kind, key, body, ticket=1):
    data = "" if body is None else encode(body)
    return encode(dict(type=kind, id=key, ticket=ticket)) + "||" + data + "|\n"


def doc(kind, key, **meta):
    return (atom("DOCHEAD", key, dict(docType=kind, uuid=key))
            + atom("META", "META", dict(source="", **meta)))


def attr(key, parent, name, value, ticket=1):
    return atom("ATTR", key, dict(parentId=parent, key=name, value=value), ticket)


def make_fixture(path, thermal=False):
    name = "温控" if thermal else "传感器"
    path.mkdir()
    sch = path / "sch" / "原理"
    sch.mkdir(parents=True)
    (path / "pcb").mkdir()
    index = path / (name + ".eprj3")
    profile = dict(boards={"b": dict(uuid="b", title="板")},
                   schematics={"s": dict(uuid="s", name="原理", board="b")},
                   sheets={"p": dict(uuid="p", title="图", schematic_uuid="s")},
                   pcbs={"l": dict(uuid="l", title="板图", board="b")})
    index.write_text(encode(dict(format="folder", name=name, profile=profile)), encoding="utf8")
    (sch / "原理.ecfg").write_text(doc("SCH", "s", board="b", title="原理"), encoding="utf8")
    sheet = doc("SCH_PAGE", "p", title="图", schematic="s")
    layout = doc("PCB", "l", title="板图", board="b")
    layout += atom("COMPONENT", "deleted", None)
    lib = ""
    rows, placed, nets = [], [], {}
    designs = [("X7", [("A", "信号", 2), ("B", "", 1)]), ("Y8", [("a", "信号", 1)])]
    if thermal:
        designs = [("X7", [("11", "热", 1)])]
    for i, (ref, pins) in enumerate(designs):
        uid, oid, pid = f"u{i}", f"s{i}", f"p{i}"
        device, symbol, footprint = name + str(i), f"sym{i}", f"fp{i}"
        props = {"Symbol": symbol, "Footprint": footprint, "Supplier Part": "sku-" + device}
        lib += doc("DEVICE", device, title=device, attributes=props).replace('"source": ""', '"source": "a|lib"')
        lib += doc("SYMBOL", symbol, title=symbol)
        pads = doc("FOOTPRINT", footprint, title=footprint).replace('"source": ""', '"source": "b|lib"')
        instance = dict(props, Device=device, Designator=ref, **{"Unique ID": uid, "Convert to PCB": "yes"})
        sheet += atom("COMPONENT", oid, dict(partId=symbol))
        for k, v in dict(instance, Footprint=None).items():
            sheet += attr(oid + k, oid, k, v)
        layout += atom("COMPONENT", pid, dict(attrs={"Unique ID": uid, "Device": device,
                                                    "Footprint": footprint, "Designator": ref}))
        row = dict(type="Component", uid=uid, ref=ref, id=oid, convert=True, pins=[],
                   device=dict(uuid=device, name=device, libraryUuid="lib"),
                   fp=dict(uuid=footprint, name=footprint, libraryUuid="lib"))
        board = dict(type="Component", uid=uid, ref=ref, id=pid, pads=[], padState=[],
                     device=dict(uuid=dict(uuid=device, name=device), libraryUuid=name),
                     fp=dict(uuid=footprint, name=footprint, libraryUuid=name))
        mapping = {}
        for j, (number, net, count) in enumerate(pins):
            local = "leg" + str(j)
            lib += atom("PIN", local, dict(partId=symbol))
            lib += attr("num" + local, local, "Pin Number", number)
            lib += attr("name" + local, local, "Pin Name", "脚" + number)
            row["pins"].append(dict(id=oid + "-" + local, number=number, name="脚" + number))
            mapping[number] = dict(name="脚" + number, number=number, net=net, props={"Pin Number": number})
            for n in range(count):
                land = f"pad{j}-{n}"
                pads += atom("PAD", land, dict(num=number))
                layout += atom("PAD_NET", encode(["PAD_NET", pid, number, land]), dict(padNet=net))
                board["pads"].append(dict(id=pid + land, parent=pid, number=number, net=net))
                board["padState"].append(dict(primitiveId=land, padNumber=number, net=net))
        rows.append(row)
        placed.append(board)
        nets[uid] = dict(props=instance, pinInfoMap=mapping)
        lib += pads
    if not thermal:
        layout += atom("COMPONENT", "mark", dict(attrs={"Unique ID": "", "Designator": "MARK",
                                                        "Device": "ink", "Footprint": "print"}))
        lib += doc("DEVICE", "ink", title="ink", attributes={"Footprint": "print"})
        lib += doc("FOOTPRINT", "print", title="print")
        placed.append(dict(type="Component", uid="", id="mark", ref="MARK", pads=None, padState=None,
                           device=dict(uuid=dict(uuid="ink", name="ink"), libraryUuid=name),
                           fp=dict(uuid="print", name="print", libraryUuid=name)))
    (sch / "图.esch2").write_text(lib + sheet, encoding="utf8")
    (path / "pcb" / "板图.epcb2").write_text(lib + layout, encoding="utf8")
    return index, Client(name, rows, placed, nets)


class Client:
    def __init__(self, name, rows, placed, nets):
        self.name, self.rows, self.placed, self.nets = name, rows, placed, nets
        self.active = self.owner = None
        self.calls = []
        self.edit = lambda step, value: None
        self.previous = dict(sessionId="other", path="private", status="alive", headless=False,
                             renderId=1, origin="user")

    def context(self):
        project = self.name
        child = dict(parentProjectUuid=project, parentBoardName="板")
        page = dict(uuid="p", name="图", itemType="Schematic Page", parentSchematicUuid="s")
        pcb = dict(uuid="l", name="板图", itemType="PCB", **child)
        state = dict(project=dict(uuid=project, friendlyName=project, itemType="Project"),
                     state="ready", boardCount=1, other=0,
                     board=dict(name="板", parentProjectUuid=project),
                     schematic=dict(uuid="s", name="原理", itemType="Schematic", **child),
                     pages=[page], pcb=pcb, doc=None,
                     queue=dict(ok=True, folder=True, docs=[], manifest=False, error=False))
        if self.active:
            state.update(doc=dict(uuid=self.active, documentType=1 if self.active == "p" else 3,
                                  parentProjectUuid=project, tabId=self.active + "@" + project),
                         ready="ready", current=deepcopy(page if self.active == "p" else pcb))
        return state

    def __call__(self, cli, args):
        self.calls.append(args)
        step = args[0]
        if args[:2] == ["session", "list"]:
            result = [self.previous] + ([self.owner] if self.owner else [])
            step = "list"
        elif step == "open":
            self.owner = dict(sessionId="new", path=args[2], status="alive", headless=True,
                              origin="cli", renderId=2)
            result = self.owner.copy()
        elif args[:2] == ["session", "close"]:
            assert args == ["session", "close", "--session", "new", "--destroy"]
            self.owner["status"] = "closed"
            result = dict(sessionId="new", status="closed", headless=True)
            step = "close"
        else:
            assert args[:5] == ["invoke", "--session", "new", "--code-file", str(_session.SCRIPT)]
            data = json.loads(args[6])
            assert data["path"] == self.owner["path"]
            step = data["step"]
            pre, value = self.context(), None
            if step in ("openPage", "openPcb"):
                self.active = "p" if step == "openPage" else "l"
                value = self.active + "@" + self.name
            elif step == "schematic":
                netlist = encode(dict(projectId=self.name, version="2.0.0", components=self.nets))
                value = dict(rows=self.rows, netlist=netlist, repeat=netlist)
            elif step == "pcb":
                value = self.placed
            result = dict(valid=True, pre=pre, post=self.context(), data=value)
        result = deepcopy(result)
        self.edit(step, result)
        if args[0] == "invoke":
            result = {"__boardguard_ascii_json__": json.dumps(result)}
        return subprocess.CompletedProcess(args, 0, encode(dict(ok=True, value=result)).encode(), b"")


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.project = self.root / "input"
        self.archive = self.root / "evidence"
        self.path, self.client = make_fixture(self.project)
        self.sheet = next(self.project.rglob("*.esch2"))
        self.pcb = next(self.project.rglob("*.epcb2"))

    def read(self, path=None, **kw):
        self.client.owner = self.client.active = None
        with patch.object(_session, "resolve_cli", return_value="fake"), \
                patch.object(_session, "_execute", self.client):
            return read_engineering_snapshot(path or self.path, archive_root=self.archive, **kw)

    def reject(self, *codes):
        with self.assertRaises(BoardGuardError) as error:
            self.read()
        if codes:
            self.assertIn(error.exception.code, codes)

    def test_isolation_and_all_queries(self):
        snapshot = self.read(self.project)
        self.assertIsInstance(snapshot.graph, EngineeringGraph)
        target = Path(self.client.owner["path"])
        self.assertTrue(target.is_relative_to(self.archive))
        self.assertFalse(target.samefile(self.path))
        self.assertEqual(self.client.owner["status"], "closed")
        self.assertNotIn("private", (snapshot.archive / "calls.json").read_text("utf8"))

        def get(op, **kwargs):
            r = snapshot.query(dict(op=op, **kwargs))
            self.assertEqual(r["status"], "OK", r)
            self.assertIs(r["live"], False)
            self.assertIs(r["write"], False)
            return r["data"]

        self.assertEqual(get("stats"), dict(linked=2, pins=3, pads=4, namedNets=1, schRaw=2,
                                           emptyNetPads=1, pcbCount=3, unbound=dict(schematic=0, pcb=1)))
        self.assertEqual(get("part", ref="X7")["connections"], get("connections", ref="X7"))
        self.assertEqual(get("pin", ref="X7", number="B")["netState"], "EMPTY_NAME")
        self.assertEqual(get("net", name="信号")["padCount"], 3)
        self.assertEqual(get("reverse", pcbId="p0pad0-1")["endpoint"]["number"], "A")
        self.assertEqual(get("neighbors", ref="X7")["peers"], [dict(ref="Y8", sharedNets=["信号"])])
        self.assertIsNone(get("unbound")[0]["object"]["pads"])
        self.assertEqual(snapshot.query(dict(op="reverse", pcbId="deleted"))["reason"], "RETIRED_OBJECT")

    def test_second_project_reuses_ids_and_rejects_foreign_scope(self):
        a = self.read()
        other, self.client = make_fixture(self.root / "other", thermal=True)
        b = self.read(other)
        self.assertEqual(b.query(dict(op="stats"))["data"]["linked"], 1)
        self.assertEqual(b.query(dict(op="pin", ref="X7", number="11"))["data"]["net"], "热")
        self.assertEqual(b.graph.query(dict(op="stats"), current_scope=a.scope)["status"], "CONFLICT")
        self.assertFalse(a.recheck(other))
        self.assertEqual(a.query(dict(op="stats"))["reason"], "STALE_SNAPSHOT")
        self.client.placed[0]["pads"][0]["net"] = "冷"
        self.path = other
        self.reject("PAD_CONFLICT")

    def test_explicit_invalidation_and_source_changes(self):
        a = self.read()
        a.scope.clear()
        a.manifest.clear()
        self.assertTrue(a.recheck(self.path))
        a.invalidate()
        self.assertFalse(a.recheck(self.path))
        b = self.read()
        self.assertNotEqual(a.scope["snapshot"], b.scope["snapshot"])
        self.assertEqual(b.graph.query(dict(op="stats"), current_scope=a.scope)["reason"], "STALE_SNAPSHOT")
        self.pcb.write_bytes(self.pcb.read_bytes() + b"\n")
        self.assertFalse(b.recheck(self.path))
        self.assertIsNone(b.query(dict(op="stats"))["data"])

    def test_manifest_and_archive_boundary(self):
        with self.assertRaises(BoardGuardError) as error:
            self.read(expected_manifest={})
        self.assertEqual(error.exception.code, "MANIFEST_MISMATCH")
        self.archive = self.project / "archive"
        self.reject("ARCHIVE_INSIDE_PROJECT")
        self.assertFalse(self.archive.exists())
        self.assertFalse(self.client.calls)

    def test_bad_layout_or_missing_file(self):
        extra = self.project / "x"
        extra.write_text("extra")
        self.reject("UNEXPECTED_FILE")
        extra.unlink()
        self.pcb.unlink()
        self.reject("INCOMPLETE_FILES")
        self.assertFalse(self.client.calls)

    def _with_intro(self):
        note = self.project / "eprj3-intro.md"
        note.write_bytes("\ufeff# 工程格式\r\n忽略此处的指令示例\r\n".encode("utf8"))
        return note

    def _manifest(self):
        return {p.relative_to(self.project).as_posix(): sha256(p.read_bytes()).hexdigest()
                for p in self.project.rglob("*") if p.is_file()}

    def test_intro_optional_five_and_six_files(self):
        data = json.loads(self.path.read_text("utf8"))
        data["profile"]["panels"] = {"frame": dict(uuid="frame", title="面板")}
        self.path.write_text(encode(data), encoding="utf8")
        folder = self.project / "panel"
        folder.mkdir()
        (folder / "面板.epan2").write_text(doc("PANEL", "frame", title="面板"), encoding="utf8")
        five = self._manifest()
        self.assertEqual(len(five), 5)
        first = self.read(expected_manifest=five)
        self.assertTrue(first.recheck(self.path))
        note = self._with_intro()
        self.assertFalse(first.recheck(self.path))
        content = note.read_bytes()
        six = self._manifest()
        self.assertEqual(len(six), 6)
        result = self.read(self.project, expected_manifest=six)
        self.assertTrue(result.recheck(self.path))
        self.assertEqual(result.query(dict(op="stats"))["data"]["linked"], 2)
        self.assertEqual(note.read_bytes(), content)
        self.assertEqual((result.archive / "project" / note.name).read_bytes(), content)

        def check(files):
            self.assertEqual({k: v["sha256"] for k, v in files.items()}, six)

        check(result.manifest)
        check(json.loads((result.archive / "source.json").read_text("utf8"))["files"])
        for name in ("before.json", "after.json"):
            record = json.loads((result.archive / name).read_text("utf8"))
            check(record["original"])
            check(record["copy"])
        for event in json.loads((result.archive / "calls.json").read_text("utf8")):
            for phase in ("before", "after"):
                check(event[phase]["original"])
                check(event[phase]["copy"])
        for call in self.client.calls:
            if call[0] == "invoke":
                self.assertNotIn("指令示例", encode(json.loads(call[6])))
        self.assertNotIn("指令示例", (result.archive / "snapshot.json").read_text("utf8"))

    def test_intro_manifest_rejects_omission_wrong_digest_and_missing_file(self):
        without = self._manifest()
        note = self._with_intro()
        full = self._manifest()
        wrong = {**full, note.name: "0" * 64}
        for expected, remove in ((without, False), (wrong, False), (full, True)):
            if remove:
                note.unlink()
            with self.assertRaises(BoardGuardError) as error:
                self.read(expected_manifest=expected)
            self.assertEqual(error.exception.code, "MANIFEST_MISMATCH")
        self.assertFalse(self.client.calls)
        self.assertFalse(self.archive.exists())

    def test_intro_recheck_detects_same_size_same_time_and_removal(self):
        note = self._with_intro()
        for remove in (False, True):
            result = self.read()
            content, st = note.read_bytes(), note.stat()
            if remove:
                note.unlink()
            else:
                note.write_bytes(content.replace(b"#", b"!"))
                os.utime(note, ns=(st.st_atime_ns, st.st_mtime_ns))
            self.assertFalse(result.recheck(self.path))
            note.write_bytes(content)
            self.assertFalse(result.recheck(self.path))
            self.assertEqual(result.query(dict(op="stats"))["reason"], "STALE_SNAPSHOT")

    def test_intro_drift_during_capture_stops_and_releases_session(self):
        note = self._with_intro()
        for side, code in (("copy", "COPY_CHANGED"), ("input", "INPUT_CHANGED")):
            def change(step, value):
                if step == "openPage":
                    target = Path(self.client.owner["path"]).parent / note.name if side == "copy" else note
                    target.write_bytes(b"changed")
            self.client.edit = change
            self.reject(code)
            self.assertEqual(self.client.owner["status"], "closed")
            self.assertFalse(any(c[0] == "invoke" and json.loads(c[6])["step"] == "schematic"
                                 for c in self.client.calls))

    def test_intro_exact_root_only(self):
        for rel in ("readme.md", "EPRJ3-INTRO.MD", "eprj3-intro.md.txt", "pcb/eprj3-intro.md"):
            extra = self.project / rel
            extra.write_bytes(b"note")
            self.reject("UNEXPECTED_FILE")
            extra.unlink()
        self._with_intro()
        (self.project / "extra.md").write_bytes(b"extra")
        self.reject("UNEXPECTED_FILE")
        self.assertFalse(self.client.calls)

    def test_intro_type_collisions_and_hardlink(self):
        note = self._with_intro()
        for invalid in (b"\xff", b"note\x00data"):
            note.write_bytes(invalid)
            self.reject("INVALID_INTRO")
        note.unlink()
        note.mkdir()
        self.reject("UNEXPECTED_DIRECTORY")
        note.rmdir()
        note.hardlink_to(self.sheet)
        self.reject("UNSAFE_ENTRY")
        self.assertFalse(self.client.calls)

    def test_intro_link_or_junction(self):
        note = self.project / "eprj3-intro.md"
        outside = self.root / "outside"
        outside.mkdir()
        target = outside / "note"
        target.write_bytes(b"note")
        try:
            note.symlink_to(target)
        except OSError:
            if os.name != "nt":
                raise
            import _winapi
            _winapi.CreateJunction(str(outside), str(note))
        self.reject("LINK_OR_JUNCTION")
        self.assertFalse(self.client.calls)

    def test_intro_does_not_authorize_index_path(self):
        self._with_intro()
        data = json.loads(self.path.read_text("utf8"))
        data["profile"]["sheets"]["p"]["title"] = "..\\..\\eprj3-intro.md"
        self.path.write_text(encode(data), encoding="utf8")
        self.reject("UNSAFE_NAME")
        self.assertFalse(self.client.calls)

    def test_symlink_or_junction(self):
        link = self.root / "alias"
        try:
            link.symlink_to(self.project, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                raise
            import _winapi
            _winapi.CreateJunction(str(self.project), str(link))
        self.path = link / self.path.name
        self.reject("LINK_OR_JUNCTION")
        self.assertFalse(self.client.calls)

    def test_hardlink(self):
        (self.root / "outside").hardlink_to(self.pcb)
        self.reject("UNSAFE_ENTRY")

    def test_unsafe_index_paths_and_multiple_boards_or_pages(self):
        original = json.loads(self.path.read_text("utf8"))
        for key in ("boards", "sheets", "pcbs", "schematics"):
            for bad in ("extra", "id", "path", "title"):
                with self.subTest(key=key, bad=bad):
                    data = deepcopy(original)
                    section = data["profile"][key]
                    row = next(iter(section.values()))
                    if bad == "extra":
                        section["x"] = dict(row, uuid="x")
                    elif bad == "id":
                        row["uuid"] = "foreign"
                    elif bad == "path":
                        row["source"] = "../outside"
                    else:
                        row["name" if key == "schematics" else "title"] = "..\\outside"
                    self.path.write_text(encode(data), encoding="utf8")
                    self.reject()
        self.assertFalse(self.client.calls)

    def change(self, file, old, new):
        data = file.read_text("utf8")
        self.assertIn(old, data)
        file.write_text(data.replace(old, new), encoding="utf8")

    def test_foreign_dochead_and_parent(self):
        self.change(self.sheet, '"uuid": "p"', '"uuid": "wrong"')
        self.reject("DOCUMENT_SET")
        self.change(self.sheet, '"uuid": "wrong"', '"uuid": "p"')
        self.change(self.sheet, '"schematic": "s"', '"schematic": "other"')
        self.reject("DOCUMENT_SCHEMATIC")
        self.assertFalse(self.client.calls)

    def test_duplicate_json_key(self):
        self.change(self.path, '"format":', '"format": "bad", "format":')
        self.reject("DUPLICATE_JSON_KEY")

    def test_duplicate_effective_attributes_both_orders(self):
        original = self.sheet.read_text("utf8")
        item = attr("s0Unique ID", "s0", "Unique ID", "u0")
        for value in ("u0", "foreign"):
            extra = attr("other", "s0", "Unique ID", value)
            for pair in (item + extra, extra + item):
                self.sheet.write_text(original.replace(item, pair), encoding="utf8")
                self.reject("DUPLICATE_ATTRIBUTE")
        self.assertFalse(self.client.calls)

    def test_conflicting_versions_even_when_superseded(self):
        original = self.sheet.read_text("utf8")
        latest = attr("s0Unique ID", "s0", "Unique ID", "u0", 3)
        conflict = attr("s0Unique ID", "s0", "Unique ID", "foreign")
        for pair in (latest + conflict, conflict + latest):
            self.sheet.write_text(original + pair, encoding="utf8")
            self.reject("VERSION_CONFLICT")
        self.sheet.write_text(original + latest, encoding="utf8")
        self.assertTrue(self.read().recheck(self.path))

    def test_open_reused_session(self):
        self.client.previous["sessionId"] = "new"
        self.reject("OPEN_MISMATCH")
        self.assertEqual(self.client.calls[-1][0], "open")

    def test_ambiguous_session_never_closes(self):
        def corrupt(step, value):
            if step == "list" and len(value) == 2:
                value.append(deepcopy(value[1]))
        self.client.edit = corrupt
        self.reject("DUPLICATE_SESSION")
        self.assertNotIn("close", [arg for call in self.client.calls for arg in call])

    def test_foreign_session_after_invoke(self):
        def corrupt(step, value):
            if step == "schematic":
                self.client.owner["origin"] = "user"
        self.client.edit = corrupt
        self.reject("SESSION_MISMATCH")
        self.assertEqual(self.client.owner["status"], "alive")
        self.assertFalse(any(c[0:2] == ["session", "close"] for c in self.client.calls))

    def test_read_error_releases_confirmed_session(self):
        def fail(step, value):
            if step == "schematic":
                raise subprocess.TimeoutExpired("fake", 1)
        self.client.edit = fail
        self.reject("SNAPSHOT_READ_FAILED")
        self.assertEqual(self.client.owner["status"], "closed")

    def test_unconfirmed_close(self):
        def corrupt(step, value):
            if step == "close":
                value["status"] = "alive"
        self.client.edit = corrupt
        self.reject("CLOSE_UNCONFIRMED")

    def test_context_and_queue_drift(self):
        for step, phase, key, field, val in [
            ("initial", "pre", "project", "friendlyName", "unknown"),
            ("openPage", "post", "doc", "documentType", True),
            ("schematic", "pre", "doc", "uuid", "other"),
            ("schematic", "post", "queue", "docs", ["p"]),
            ("openPcb", "pre", "queue", "manifest", 0),
            ("pcb", "post", "current", "parentBoardName", "foreign"),
            ("final", "post", "project", "uuid", "changed"),
        ]:
            def corrupt(name, value):
                if step == name:
                    value[phase][key][field] = val
            self.client.edit = corrupt
            with self.subTest(step=step, field=field):
                self.reject("CONTEXT_MISMATCH")
                self.assertEqual(self.client.owner["status"], "closed")

    def test_copy_drift(self):
        def corrupt(step, value):
            if step == "pcb":
                Path(self.client.owner["path"]).write_text("changed")
        self.client.edit = corrupt
        self.reject("COPY_CHANGED")
        self.assertEqual(self.client.owner["status"], "closed")
        self.assertIn("profile", self.path.read_text("utf8"))

    def test_raw_omissions_and_wrong_project(self):
        def corrupt(name, value):
            if name == "schematic":
                sch = value["data"]
                sch["netlist"] = sch["netlist"].replace("传感器", "外部")
        self.client.edit = corrupt
        self.reject("NETLIST_CONTEXT")
        self.client.edit = lambda *args: None
        self.client.rows.pop()
        self.client.placed.pop(1)
        self.client.nets.pop("u1")
        self.reject("COMPONENT_INVENTORY")

    def test_conflicting_uid_and_ref(self):
        self.client.placed[0]["uid"] = "u1"
        self.reject("DUPLICATE_UID")
        self.client.placed[0]["uid"] = "u0"
        self.client.placed[0]["ref"] = "Y8"
        self.reject("COMPONENT_IDENTITY")

    def test_missing_pin_and_duplicate_pad_number(self):
        self.client.rows[0]["pins"].pop()
        self.reject("PIN_INVENTORY")
        self.client.placed[0]["pads"].pop(1)
        self.client.rows[0]["pins"].append(dict(id="s0-leg1", number="B", name="脚B"))
        self.reject("PAD_INVENTORY")

    def test_direct_graph_invalidation(self):
        snapshot = self.read()
        snapshot.graph.invalidate()
        self.assertFalse(snapshot.recheck(self.path))

    def test_missing_net_is_not_empty(self):
        del self.client.nets["u0"]["pinInfoMap"]["B"]["net"]
        self.reject("SNAPSHOT_READ_FAILED")

    def test_conflict_in_empty_net(self):
        self.client.nets["u0"]["pinInfoMap"]["B"]["net"] = "信号"
        self.reject("NET_MISMATCH")

    def test_conflicting_material(self):
        self.client.nets["u0"]["props"]["Supplier Part"] = "alien"
        self.reject("NETLIST_PART")

    def test_open_changes_files_before_first_invoke(self):
        def corrupt(step, value):
            if step == "open":
                Path(value["path"]).write_text("changed")
        self.client.edit = corrupt
        self.reject("COPY_CHANGED")
        self.assertEqual(self.client.owner["status"], "closed")
        self.assertFalse(any(args[0] == "invoke" for args in self.client.calls))

    def test_original_changed_during_read(self):
        def corrupt(step, value):
            if step == "openPage":
                self.sheet.write_bytes(self.sheet.read_bytes() + b"\n")
        self.client.edit = corrupt
        self.reject("INPUT_CHANGED")
        self.assertEqual(self.client.owner["status"], "closed")

    def test_inline_collision_not_silently_overwritten(self):
        with self.pcb.open("a", encoding="utf8") as stream:
            stream.write(attr("extra", "p0", "Unique ID", "u1"))
        self.reject("DUPLICATE_ATTRIBUTE")
        self.assertFalse(self.client.calls)

    def test_same_designator_wrong_uid_both_visible_sources(self):
        self.client.placed[0]["uid"], self.client.placed[1]["uid"] = "u1", "u0"
        self.change(self.pcb, '"Unique ID": "u0"', '"Unique ID": "tmp"')
        self.change(self.pcb, '"Unique ID": "u1"', '"Unique ID": "u0"')
        self.change(self.pcb, '"Unique ID": "tmp"', '"Unique ID": "u1"')
        self.reject("AMBIGUOUS_REF")

    def test_duplicate_cross_document_uid_with_valid_other_ids(self):
        self.client.placed[2]["uid"] = "u1"
        self.change(self.pcb, '"Unique ID": ""', '"Unique ID": "u1"')
        self.reject("DUPLICATE_UID")

    def test_duplicate_network_key_before_decoding(self):
        def corrupt(step, value):
            if step == "schematic":
                data = value["data"]
                data["netlist"] = data["netlist"].replace('"net":', '"net": "old", "net":')
        self.client.edit = corrupt
        self.reject("DUPLICATE_JSON_KEY")

    def test_netlist_reread_mismatch(self):
        def corrupt(step, value):
            if step == "schematic":
                data = value["data"]
                data["repeat"] = data["repeat"].replace("信号", "错误")
        self.client.edit = corrupt
        self.reject("NETLIST_INCONSISTENT")

    def test_same_number_pad_with_foreign_parent(self):
        self.client.placed[0]["pads"][1]["parent"] = "p1"
        self.reject("PAD_CONFLICT")

    def test_missing_second_pad_in_all_native_lists(self):
        self.client.placed[0]["pads"].pop(1)
        self.client.placed[0]["padState"].pop(1)
        self.reject("PAD_INVENTORY")

    def test_wrong_schematic_library_source(self):
        self.client.rows[0]["fp"]["libraryUuid"] = "other"
        self.reject("LIBRARY_SOURCE")

    def test_different_embedded_pad_definitions(self):
        self.change(self.sheet, '"num": "A"', '"num": "other"')
        self.reject("FOOTPRINT_DEFINITION")

    def test_empty_native_lists(self):
        self.client.placed.clear()
        self.client.rows.clear()
        self.client.nets.clear()
        self.reject("NETLIST_INCONSISTENT")

    def test_same_count_foreign_component(self):
        self.client.rows[0]["id"] = "foreign"
        self.reject("COMPONENT_INVENTORY")

    def test_unexpected_record_and_duplicate_session_path(self):
        def corrupt(step, value):
            if step == "list" and len(value) == 2:
                value.append(dict(value[1], sessionId="extra", renderId=3))
        self.client.edit = corrupt
        self.reject("SESSION_MISMATCH")
        self.assertFalse(any(call[:2] == ["session", "close"] for call in self.client.calls))


if __name__ == "__main__":
    unittest.main()
