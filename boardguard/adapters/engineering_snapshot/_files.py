"""只接受本地文件夹工程。先逐级检查，再枚举和创建，绝不按工程提供的路径复制。"""
from hashlib import sha256
import os
import ntpath
from pathlib import Path, PureWindowsPath
import stat
from uuid import uuid4

from boardguard.core.paths import get_default_archive_root
from boardguard.core.project import inspect_project

from ._checks import decode, require, text

_INTRO = "eprj3-intro.md"


def _intro_text(content):
    try:
        return "\x00" not in content.decode("utf-8")
    except UnicodeDecodeError:
        return False


def _plain(path):
    info = path.lstat()
    require(not stat.S_ISLNK(info.st_mode)
            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
            "LINK_OR_JUNCTION", str(path))
    require(stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1),
            "UNSAFE_ENTRY", str(path))
    return info


def _name(value):
    reserved = getattr(ntpath, "isreserved", lambda name: PureWindowsPath(name).is_reserved())
    require(text(value) and not value.endswith(".") and value not in (".", "..")
            and not any(c in value for c in r'\/:*?"<>|')
            and not reserved(value), "UNSAFE_NAME")
    return value


def checked(path, *, missing=False):
    p = Path(path)
    require(p.is_absolute() and not p.drive.startswith("\\") and ".." not in p.parts,
            "LOCAL_ABSOLUTE_PATH_REQUIRED")
    if os.name == "nt":
        from ctypes import windll
        require(windll.kernel32.GetDriveTypeW(p.anchor) in (2, 3, 6), "NONLOCAL_DRIVE")
    for item in [*reversed(p.parents), p]:
        if item.name:
            _name(item.name)
        try:
            _plain(item)
        except FileNotFoundError:
            if missing:
                continue
            raise
        require(item.resolve(strict=True) == item, "PATH_ALIAS", str(item))
    return p


def project_index(path):
    p = checked(path)
    if p.is_dir():
        candidates = [f for f in p.iterdir() if f.suffix.lower() == ".eprj3"]
        require(len(candidates) == 1, "UNSUPPORTED_PROJECT")
        p = checked(candidates[0])
    require(p.is_file() and p.suffix.lower() == ".eprj3", "INVALID_INDEX")
    return p


def layout(index):
    data = decode(index.read_text("utf-8-sig"))
    profile = data["profile"]
    require(data["format"] == "folder" and not data.get("archive"), "UNSUPPORTED_PROJECT")
    require(not (profile.keys() - {"boards", "schematics", "sheets", "pcbs", "panels", "owner",
                                   "blockSymbols", "simulations", "simSchematics"})
            and not any(profile.get(k) for k in ("blockSymbols", "simulations", "simSchematics")),
            "UNSUPPORTED_PROFILE")
    ids = set()

    def entries(section):
        rows = profile.get(section, {})
        require(type(rows) is dict and (section == "panels" or len(rows) == 1),
                "UNSUPPORTED_PROJECT", section)
        for key, row in rows.items():
            require(not any(k.lower().endswith(("path", "file", "url")) for k in row),
                    "UNSUPPORTED_PATH", section)
            require(_name(key) == row["uuid"] and key not in ids and row.get("source", "") == "",
                    "INDEX_IDENTITY", section)
            ids.add(key)
        return list(rows.values())

    board, sch, page, pcb = (entries(k)[0] for k in ("boards", "schematics", "sheets", "pcbs"))
    require(sch["board"] == pcb["board"] == board["uuid"]
            and page["schematic_uuid"] == sch["uuid"] and not pcb.get("parent_uuid"),
            "INDEX_PARENT")
    meta = dict(name=_name(data["name"]), board=_name(board["title"]), boardId=board["uuid"],
                schematic=sch["uuid"], schematicName=_name(sch["name"]),
                page=page["uuid"], pageName=_name(page["title"]),
                pcb=pcb["uuid"], pcbName=_name(pcb["title"]))
    folder = "sch/" + meta["schematicName"] + "/"
    files = {index.name: ("INDEX", None), folder + meta["schematicName"] + ".ecfg": ("SCH", sch),
             folder + meta["pageName"] + ".esch2": ("SCH_PAGE", page),
             "pcb/" + meta["pcbName"] + ".epcb2": ("PCB", pcb)}
    for panel in entries("panels"):
        files["panel/" + _name(panel["title"]) + ".epan2"] = ("PANEL", panel)
    require(len({f.casefold() for f in files}) == len(files) == len(ids), "DUPLICATE_FILENAME")
    # 文件夹工程可带根目录格式说明。按实际条目精确匹配，发现后与设计文件一起冻结。
    if any(path.name == _INTRO for path in index.parent.iterdir()):
        files[_INTRO] = ("INTRO", None)
    return meta, files


def inventory(root, files, *, copy_to=None):
    """以允许的相对路径为准。链接、额外目录、缺项和读取期间的替换均停止。"""
    checked(root)
    dirs = {parent.as_posix() for name in files for parent in Path(name).parents}
    result = {}

    def walk(folder):
        for path in folder.iterdir():
            rel = path.relative_to(root).as_posix()
            before = _plain(path)
            if stat.S_ISDIR(before.st_mode):
                require(rel in dirs, "UNEXPECTED_DIRECTORY", rel)
                if copy_to:
                    checked((copy_to / rel).parent)
                    (copy_to / rel).mkdir()
                walk(path)
                continue
            require(rel in files, "UNEXPECTED_FILE", rel)
            with path.open("rb") as stream:
                require(os.path.samestat(before, os.fstat(stream.fileno())), "REPLACED_FILE", rel)
                content = stream.read()
            after = _plain(path)
            require(os.path.samestat(before, after) and before.st_size == len(content) == after.st_size
                    and before.st_mtime_ns == after.st_mtime_ns, "INPUT_CHANGED", rel)
            if rel == _INTRO:
                require(_intro_text(content), "INVALID_INTRO", rel)
            result[rel] = dict(sha256=sha256(content).hexdigest(), size=len(content),
                               mtime_ns=after.st_mtime_ns, inode=after.st_ino, device=after.st_dev)
            if copy_to:
                checked((copy_to / rel).parent)
                with (copy_to / rel).open("xb") as out:
                    out.write(content)

    walk(root)
    require(result.keys() == files.keys(), "INCOMPLETE_FILES")
    return result


def prepare(path, archive, expected):
    index = project_index(path)
    root = index.parent
    initial = index.read_bytes()
    meta, files = layout(index)
    baseline = inventory(root, files)
    require(sha256(initial).hexdigest() == baseline[index.name]["sha256"]
            and layout(index) == (meta, files), "INPUT_CHANGED")
    if expected is not None:
        require({k: v["sha256"] for k, v in baseline.items()} == expected, "MANIFEST_MISMATCH")
    info = inspect_project(root)
    require(info["sheet_uuid"] == meta["page"] and info["index_path"] == index.name
            and files[info["schematic_path"]][0] == "SCH_PAGE", "INDEX_MISMATCH")
    base = checked(archive if archive is not None else get_default_archive_root(), missing=True)
    require(not base.is_relative_to(root), "ARCHIVE_INSIDE_PROJECT")
    base.mkdir(parents=True, exist_ok=True)
    run = checked(base) / ("snapshot-" + uuid4().hex)
    run.mkdir()
    copy = checked(run) / "project"
    copy.mkdir()
    require(inventory(root, files, copy_to=copy) == baseline, "INPUT_CHANGED")
    return index, run, meta, files, baseline


def protection(index, run, baseline):
    original = inventory(index.parent, baseline)
    replica = inventory(run / "project", baseline)
    require(original == baseline, "INPUT_CHANGED")
    for key, record in replica.items():
        old = baseline[key]
        require((record["device"], record["inode"]) != (old["device"], old["inode"])
                and (record["size"], record["sha256"]) == (old["size"], old["sha256"]),
                "COPY_CHANGED", key)
    return {"original": original, "copy": replica}
