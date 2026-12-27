"""把关系测试中的电路设计转为合成工程文件和模拟 CLI 读数。来源由正式采集器判定。"""

from unittest.mock import patch

from boardguard.adapters.engineering_snapshot import _session, read_engineering_snapshot
from boardguard.workflow.readonly_qa import Selection
from tests.test_engineering_snapshot import Client, atom, attr, doc, encode, make_fixture
from tests.test_engineering_snapshot_local import Board, definition


def capture(root, index, client, generation):
    # 只替代 CLI 路径与进程传输，真实执行隔离、会话、磁盘读回、归一化和图构建。
    with (patch.object(_session, "resolve_cli", return_value="offline"),
          patch.object(_session, "_execute", client)):
        snap = read_engineering_snapshot(index, archive_root=root / "归档")
    if client.owner["status"] != "closed" or not snap.recheck(index):
        raise AssertionError("合成工程采集没有正常关闭或原始文件失效")
    return Selection(index, snap, generation)


def local_sample(root, generation=5, count=2):
    """使用已验证的受限内嵌库格式，按需要增加同网器件。"""
    board = Board(root / f"本地来源{generation}")
    board.override("Value", "33nF")
    board.save()
    if count > 2:
        from copy import deepcopy
        sheet, pcb = [], []
        for i in range(3, count + 1):
            uid, ref, sid, pid = f"link{i}", f"X{i}", f"s{i}", f"p{i}"
            attrs = {"Unique ID": uid, "Device": "dev", "Designator": ref}
            sheet.append(atom("COMPONENT", sid, dict(partId="sym", attrs=dict(attrs, Symbol="sym", Footprint=None))))
            pcb.append(atom("COMPONENT", pid, dict(attrs=dict(attrs, Footprint="fp"))))
            pcb.append(atom("PAD_NET", encode(["PAD_NET", pid, "A", "land"]), dict(padNet="BUS")))
            sch = deepcopy(board.client.rows[1])
            sch.update(id=sid, uid=uid, ref=ref)
            sch["pins"][0]["id"] = sid + "-pin"
            board.client.rows.insert(-1, sch)
            placed = deepcopy(board.client.placed[1])
            placed.update(id=pid, uid=uid, ref=ref)
            placed["pads"][0].update(id=pid + "land", parent=pid)
            board.client.placed.append(placed)
            wire = deepcopy(board.client.nets["link2"])
            wire["props"].update(attrs)
            board.client.nets[uid] = wire
        for path, records in ((board.sheet, sheet), (board.pcb, pcb)):
            with path.open("a", encoding="utf8") as stream:
                stream.writelines(records)
    return capture(root, board.index, board.client, generation)


def strict_project(folder, data):
    """复用已有索引和模拟会话协议，逐个生成两侧独立的器件、引脚、焊盘和网络记录。"""
    index, template = make_fixture(folder, thermal=data["scope"]["project"] == "thermal")
    client = Client(template.name, [], [], {})
    lib, sheet, pcb = [], [doc("SCH_PAGE", "p", title="图", schematic="s")], [doc("PCB", "l", title="板图", board="b")]
    paired = {r["uid"]: r for r in data["pcb"] if r["uid"]}
    props_map = {"value": "Value", "manufacturerPart": "Manufacturer Part", "supplier": "Supplier"}
    for i, row in enumerate(data["schematic"]):
        uid, sid, ref = row["uid"], row["id"], row["ref"]
        if not uid:
            lib.append(definition("DEVICE", "aux", "art", "a|lib", attributes={}))
            sheet.append(atom("COMPONENT", sid, dict(attrs={"Device": "aux"})))
            client.rows.append(dict(id=sid, type="Component", uid=uid, ref=ref, pins=None, fp=None,
                                    device=dict(uuid="aux", name="art", libraryUuid="lib")))
            continue
        board = paired[uid]
        pid = board["id"]
        details = {**board.get("details", {}), **row.get("details", {})}
        dev, sym, fp = f"dev{i}", f"sym{i}", f"fp{i}"
        title = details.get("deviceName", row["device"])
        package = details.get("footprintName", row["footprint"])
        props = {"Symbol": sym, "Footprint": fp, "Supplier Part": row["part"]}
        props.update({native: details[k] for k, native in props_map.items() if k in details})
        lib.append(definition("DEVICE", dev, title, "a|lib", attributes=props))
        lib.append(doc("SYMBOL", sym, title=sym))
        identity = {"Device": dev, "Designator": ref, "Unique ID": uid}
        instance = {**identity, **props, "Convert to PCB": "yes"}
        sheet.append(atom("COMPONENT", sid, dict(partId=sym, attrs=dict(instance, Footprint=None))))
        pcb.append(atom("COMPONENT", pid, dict(attrs=dict(identity, Footprint=fp))))
        pins, pads, states, mapping = [], [], [], {}
        for j, pin in enumerate(row["pins"]):
            num, name, key = pin["number"], pin["name"], f"leg{j}"
            lib.extend([atom("PIN", key, dict(partId=sym)), attr("num" + key, key, "Pin Number", num),
                        attr("name" + key, key, "Pin Name", name)])
            pins.append(dict(id=sid + "-" + key, name=name, number=num))
            mapping[num] = dict(name=name, number=num, net=pin["net"], props={"Pin Number": num})
        lib.append(definition("FOOTPRINT", fp, package, "b|lib"))
        for pad in board["pads"]:
            key, num, net = pad["id"], pad["number"], pad["net"]
            lib.append(atom("PAD", key, dict(num=num)))
            pcb.append(atom("PAD_NET", encode(["PAD_NET", pid, num, key]), dict(padNet=net)))
            pads.append(dict(id=pid + key, parent=pid, number=num, net=net))
            states.append(dict(primitiveId=key, padNumber=num, net=net))
        client.rows.append(dict(id=sid, uid=uid, ref=ref, type="Component", convert=True, pins=pins,
                                device=dict(uuid=dev, name=title, libraryUuid="lib"),
                                fp=dict(uuid=fp, name=package, libraryUuid="lib")))
        client.placed.append(dict(id=pid, uid=uid, ref=ref, type="Component", pads=pads, padState=states,
                                  device=dict(uuid=dict(uuid=dev, name=title), libraryUuid=client.name),
                                  fp=dict(uuid=fp, name=package, libraryUuid=client.name)))
        client.nets[uid] = dict(props=instance, pinInfoMap=mapping)
    for row in data["pcb"]:
        if not row["uid"]:
            lib.append(definition("DEVICE", "ink", "ink", "a|lib", attributes={"Footprint": "print"}))
            lib.append(definition("FOOTPRINT", "print", "print", "b|lib"))
            attrs = {"Device": "ink", "Footprint": "print", "Designator": row["ref"], "Unique ID": row["uid"]}
            pcb.append(atom("COMPONENT", row["id"], dict(attrs=attrs)))
            client.placed.append(dict(id=row["id"], uid=row["uid"], ref=row["ref"], type="Component",
                                      pads=None, padState=None,
                                      device=dict(uuid=dict(uuid="ink", name="ink"), libraryUuid=client.name),
                                      fp=dict(uuid="print", name="print", libraryUuid=client.name)))
    for path, records in ((folder / "sch/原理/图.esch2", sheet), (folder / "pcb/板图.epcb2", pcb)):
        path.write_text("".join(lib + records), encoding="utf8")
    return index, client


def sample(root, data, generation=1):
    index, client = strict_project(root / f"临时工程{generation}", data)
    return capture(root, index, client, generation)
