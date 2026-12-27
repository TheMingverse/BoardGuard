"""本地静态概览服务。采集和磁盘复核均由宿主放到后台串行执行。"""

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path

from boardguard.adapters.engineering_snapshot import EngineeringSnapshot, read_engineering_snapshot
from boardguard.core.errors import BoardGuardError


def _project_names(snapshot):
    # 图核心提供的是标识。展示名称只取已核对过指纹的归档索引，不从文件名猜工程名。
    index = snapshot.index
    raw = (snapshot.archive / "project" / index.name).read_bytes()
    if sha256(raw).hexdigest() != snapshot.manifest[index.name]["sha256"]:
        raise BoardGuardError("COPY_CHANGED", "归档索引与原始记录不一致。")
    data = json.loads(raw.decode("utf-8-sig"))
    profile, scope = data["profile"], snapshot.scope
    return {
        "工程": data["name"],
        "板": profile["boards"][scope["board"]]["title"],
        "原理图": profile["schematics"][scope["schematic"]]["name"],
        "图页": profile["sheets"][scope["page"]]["title"],
        "PCB": profile["pcbs"][scope["pcb"]]["title"],
    }


@dataclass(frozen=True)
class ProjectOverview:
    snapshot: EngineeringSnapshot
    captured_at: datetime
    names: dict
    counts: dict
    unbound: list
    evidence: list
    limitations: dict

    def check_current(self, path):
        """核对选择路径和原件文件清单。失效后不能靠切回同名路径恢复。"""
        if not self.snapshot.recheck(path):
            self.snapshot.invalidate()
            raise BoardGuardError("STALE_SNAPSHOT", "工程已变化或无法核对，请重新读取。")

    def lookup(self, path, kind, value):
        """返回核心原始答复及可选的相邻器件答复，保留未找到、未绑定及证据来源。"""
        if kind not in ("part", "net") or not value or value.strip() != value or not value.isprintable():
            raise ValueError("请输入完整位号或网络名，首尾不可有空格。")
        self.check_current(path)
        request = dict(op="part", ref=value) if kind == "part" else dict(op="net", name=value)
        result = self.snapshot.query(request)
        self._check_limits(result)
        neighbors = None
        if kind == "part" and result["status"] == "OK":
            related = _required(self.snapshot, dict(op="neighbors", ref=value))
            self._check_limits(related)
            neighbors = related["data"]
        self.check_current(path)
        return result, neighbors

    def _check_limits(self, reply):
        expected = self.limitations
        if reply["status"] != "OK":
            expected = dict(expected, localIdentity="UNKNOWN", externalSource="UNKNOWN")
        if reply.get("scope") != self.snapshot.scope or reply.get("limitations") != expected:
            self.snapshot.invalidate()
            raise BoardGuardError("SOURCE_CHANGED", "查询来源或只读限制发生变化，请重新读取工程。")
        try:
            _limits(reply)
        except BoardGuardError:
            self.snapshot.invalidate()
            raise


def _limits(reply):
    limits = reply.get("limitations")
    captured = reply.get("basis") == "STATIC_EPRJ3_SNAPSHOT"
    identity = "VERIFIED_LINKS" if captured else "CONSISTENT"
    if (type(limits) is not dict or limits.get("mode") not in ("LOCAL_ONLY", "STRICT", "DECLARED")
            or limits.get("localIdentity") != (identity if reply["status"] == "OK" else "UNKNOWN")
            or limits.get("procurementIdentity") != "UNKNOWN"
            or reply.get("live") is not False or reply.get("write") is not False
            or any(limits.get(k) is not False for k in ("write", "purchase", "replace", "bom", "pcbSync", "electrical"))
            or limits.get("externalSource") != ("MATCHED_DECLARATION" if limits["mode"] == "STRICT"
                                                and reply["status"] == "OK" else "UNKNOWN")):
        raise BoardGuardError("SOURCE_LIMITS", "无法核实查询范围或物料限制。")
    return limits.copy()


def _required(snapshot, request):
    reply = snapshot.query(request)
    if reply["status"] != "OK":
        raise BoardGuardError(reply["reason"], "缺少完整的工程关系证据。")
    return reply


def read_overview(path, *, reader=None):
    """只有显式读取才调用正式采集器。返回后无需再打开 EDA 即可查询。"""
    snapshot = (reader or read_engineering_snapshot)(Path(path))
    try:
        captured_at = datetime.now().astimezone()
        names = _project_names(snapshot)
        stats = _required(snapshot, {"op": "stats"})
        objects = _required(snapshot, {"op": "unbound"})
        overview = ProjectOverview(snapshot, captured_at, names, stats["data"],
                                   objects["data"], stats["evidence"], _limits(stats))
        overview._check_limits(objects)
        overview.check_current(path)
        return overview
    except Exception:
        snapshot.invalidate()
        raise
