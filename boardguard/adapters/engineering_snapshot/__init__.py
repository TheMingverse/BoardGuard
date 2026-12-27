"""从绝对 .eprj3 路径或工程目录读取静态工程关系。仅供宿主调用。

capture = read_engineering_snapshot(path)
capture.query({"op": "stats"})
capture.graph.query({"op": "unbound"}, current_scope=capture.scope)

采集返回时已关闭临时会话。query 不轮询文件，宿主切换上下文时调用 invalidate，
需要确认磁盘仍一致时调用 recheck(path)，需要刷新时重新采集。归档含工程副本，
只保留在本机，archive_root 与可选的已知 SHA-256 清单 expected_manifest 由宿主提供。
"""
from copy import deepcopy
import json
import subprocess

from boardguard.core.engineering_graph import EngineeringGraph
from boardguard.core.errors import BoardGuardError

from ._checks import canonical, decode, require
from ._disk import read_disk
from ._files import checked, inventory, prepare, project_index, protection
from ._normalize import normalize
from ._session import Capture

__all__ = ["EngineeringSnapshot", "read_engineering_snapshot"]

_READ_ERRORS = (OSError, ValueError, TypeError, LookupError, AttributeError, OverflowError,
                RecursionError, subprocess.SubprocessError)


def _save(run, name, value):
    with (checked(run) / name).open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)


class EngineeringSnapshot:
    """已关闭隔离会话的静态结果，保留采集时的路径和指纹。"""

    def __init__(self, index, run, baseline, data):
        self.index = index
        self.archive = run
        self._baseline = baseline
        self._scope = data["scope"].copy()
        self._valid = True
        self._captured = False
        self.graph = EngineeringGraph(data)
        stats = self.query({"op": "stats"})
        require(stats["status"] == "OK", stats["reason"], stats["locations"])
        require(stats["data"]["linked"] > 0, "NO_LINKED_COMPONENTS")

    @property
    def scope(self):
        return self._scope.copy()

    @property
    def manifest(self):
        return deepcopy(self._baseline)

    def query(self, request):
        response = self.graph.query(request, current_scope=self._scope)
        if self._captured:
            response["basis"] = "STATIC_EPRJ3_SNAPSHOT"
            if response["status"] == "OK":
                response["limitations"]["localIdentity"] = "VERIFIED_LINKS"
        response["live"] = False
        return response

    def invalidate(self):
        self._valid = False
        self.graph.invalidate()

    def recheck(self, path):
        """路径或磁盘记录不再一致、无法读取、已失效时，永久拒绝旧图。"""
        if not self._valid or self.query({"op": "stats"})["status"] != "OK":
            return False
        try:
            if project_index(path) == self.index and inventory(self.index.parent, self._baseline) == self._baseline:
                return True
        except (BoardGuardError, *_READ_ERRORS):
            pass
        self.invalidate()
        return False


def read_engineering_snapshot(path, *, archive_root=None, expected_manifest=None):
    """成功返回 EngineeringSnapshot。存在缺项、冲突或未确认关闭时抛 BoardGuardError。"""
    run = None
    try:
        index, run, meta, files, baseline = prepare(path, archive_root, expected_manifest)
        origin = dict(path=str(index), files=baseline, meta=meta, capture=run.name)
        _save(run, "source.json", origin)
        _save(run, "before.json", protection(index, run, baseline))
        disk = read_disk(run / "project", files)
        calls = []
        try:
            session = Capture(index, run, baseline, meta, calls)
            raw = session.collect()
        finally:
            _save(run, "calls.json", calls)
            _save(run, "after.json", protection(index, run, baseline))
        _save(run, "raw.json", raw)
        session.check_readback(raw)
        # 归档文件可能在采集期间被替换。核对本次实际落盘的输入，不从旧快照恢复。
        for name, expected in (("source", origin), ("calls", calls), ("raw", raw)):
            saved = decode(checked(run / (name + ".json")).read_text("utf-8"))
            require(canonical(saved) == canonical(expected), "CAPTURE_ARCHIVE_CHANGED", name)
        data = normalize(meta, disk, raw, origin)
        capture = EngineeringSnapshot(index, run, baseline, data)
        require(capture.recheck(path), "INPUT_CHANGED")
        _save(run, "snapshot.json", data)
        capture._captured = True
        return capture
    except BoardGuardError as exc:
        if run is not None:
            exc.details["archive"] = str(run)
        raise
    except _READ_ERRORS as exc:
        raise BoardGuardError("SNAPSHOT_READ_FAILED", "工程读取失败，无法建立可信关系",
                              details=dict(archive=str(run) if run else None, cause=type(exc).__name__),
                              exit_code=2) from exc
