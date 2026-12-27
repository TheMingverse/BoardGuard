"""限定 CLI 命令，记录脱敏调用链。会话所有权与文档内容校验互相独立。"""
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import subprocess

from boardguard.adapters.easyeda import resolve_cli
from boardguard.core.errors import BoardGuardError
from boardguard.core.paths import subprocess_no_window_kwargs

from ._checks import canonical, decode, digest, require, text
from ._files import checked, protection


SCRIPT = Path(__file__).with_name("capture.js")


def _execute(cli, args):
    return subprocess.run([cli, *args], capture_output=True, timeout=125,
                          **subprocess_no_window_kwargs())


def _now():
    return datetime.now(timezone.utc).isoformat()


def _redact(rows, target):
    require(type(rows) is list, "SESSION_LIST")
    result = []
    for r in rows:
        sid, state = r["sessionId"], r["status"]
        require(text(sid) and state in ("alive", "closed"), "SESSION_RECORD")
        path = r.get("path")
        match = bool(path) and Path(path) == target
        item = dict(token=digest(sid), status=state, samePath=match,
                    renderId=r.get("renderId"))
        if match:
            item.update(sessionId=sid, path=path, headless=r["headless"], origin=r["origin"])
        result.append(item)
    return result


def _context(meta, pid, mode):
    parent = dict(parentProjectUuid=pid, parentBoardName=meta["board"])
    page = dict(uuid=meta["page"], name=meta["pageName"], itemType="Schematic Page",
                parentSchematicUuid=meta["schematic"])
    pcb = dict(uuid=meta["pcb"], name=meta["pcbName"], itemType="PCB", **parent)
    ctx = dict(project=dict(uuid=pid, friendlyName=meta["name"], itemType="Project"),
               state="ready", boardCount=1, other=0,
               board=dict(name=meta["board"], parentProjectUuid=pid),
               schematic=dict(uuid=meta["schematic"], name=meta["schematicName"],
                              itemType="Schematic", **parent),
               pages=[page], pcb=pcb, doc=None,
               queue=dict(ok=True, folder=True, docs=[], manifest=False, error=False))
    if mode:
        uid = meta[mode]
        ctx.update(doc=dict(uuid=uid, documentType={"page": 1, "pcb": 3}[mode],
                            parentProjectUuid=pid, tabId=uid + "@" + pid),
                   ready="ready", current=page if mode == "page" else pcb)
    return ctx


class Capture:
    def __init__(self, index, run, baseline, meta, events):
        self.index, self.run, self.baseline = index, run, baseline
        self.target = run / "project" / index.name
        self.meta, self.events = meta, events
        self.cli = resolve_cli()
        self.script_hash = sha256(checked(SCRIPT).read_bytes()).hexdigest()
        self.owner = self.project = self.drift = None
        self._readbacks = {}
        self.copy_files = protection(index, run, baseline)["copy"]

    def _check_files(self, event, phase, cleanup):
        try:
            mark = event[phase] = protection(self.index, self.run, self.baseline)
            for name, entry in mark["copy"].items():
                original = self.copy_files[name]
                # 客户端打开目录工程会刷新副本索引时间，仍须是同一文件且内容相同。
                if name == self.index.name:
                    original = dict(original, mtime_ns=entry["mtime_ns"])
                require(entry == original, "COPY_REPLACED", name)
        except (BoardGuardError, OSError) as exc:
            event[phase + "Error"] = getattr(exc, "code", type(exc).__name__)
            if not cleanup:
                raise
            self.drift = exc

    def _call(self, *args, cleanup=False):
        event = dict(args=list(args), start=_now(), cli=str(self.cli))
        self.events.append(event)
        try:
            self._check_files(event, "before", cleanup)
            if args[0] == "invoke":
                event["script"] = sha256(checked(SCRIPT).read_bytes()).hexdigest()
                require(event["script"] == self.script_hash, "PROBE_CHANGED")
            process = _execute(self.cli, list(args))
            event.update(exit=process.returncode, stderrBytes=len(process.stderr),
                         stdoutSha256=sha256(process.stdout).hexdigest())
            response = decode(process.stdout.decode("utf-8-sig"))
            event["ok"] = response.get("ok")
            if type(response.get("error")) is dict:
                event["errorCode"] = response["error"].get("code")
                message = response["error"].get("message")
                if type(message) is str and message in (
                    "PROJECT_NOT_READY", "PROJECT_ID", "DOCUMENT_NOT_READY",
                    "INCONSISTENT_SCHEMATIC", "PAGE_CHANGED", "UNKNOWN_STEP",
                ):
                    event["reason"] = message
            require(process.returncode == 0 and not process.stderr and response.get("ok") is True
                    and response.get("error") is None and not response.get("logs"), "CLI_FAILED", args[0])
            value = response["value"]
            if args[0] == "invoke":
                require(type(value) is dict and value.keys() == {"__boardguard_ascii_json__"},
                        "INVALID_ENVELOPE")
                encoded = value["__boardguard_ascii_json__"]
                require(type(encoded) is str and encoded.isascii(), "TRANSPORT_ERROR")
                value = decode(encoded)
            elif args[:2] == ("session", "list"):
                value = _redact(value, self.target)
            elif args[0] == "open":
                value = {k: value[k] for k in ("path", "headless", "sessionId", "renderId")}
                if value["path"] != str(self.target):
                    value["path"] = None
            event["value"] = value
            return value
        finally:
            event["end"] = _now()
            self._check_files(event, "after", cleanup or args[0] == "open")

    def _sessions(self, status=None, *, cleanup=False):
        rows = self._call("session", "list", cleanup=cleanup)
        tokens = {r["token"] for r in rows}
        require(len(tokens) == len(rows), "DUPLICATE_SESSION")
        if status is None:
            require(not any(r["samePath"] for r in rows), "EXISTING_SESSION")
        else:
            owner = self.owner
            token = digest(owner["sessionId"])
            matches = [r for r in rows if r["samePath"] or r["token"] == token or
                       (r["status"] == "alive" and r["renderId"] == owner["renderId"])]
            wanted = dict(owner, token=token, origin="cli", status=status, samePath=True)
            require(canonical(matches) == canonical([wanted]), "SESSION_MISMATCH")
        return tokens

    def _step(self, name, start=None, end=None):
        pre = _context(self.meta, self.project, start) if self.project else None
        post = _context(self.meta, self.project, end) if self.project else None
        args = dict(step=name, path=str(self.target), before=pre, after=post)
        self._sessions("alive")
        value = self._call("invoke", "--session", self.owner["sessionId"], "--code-file",
                           str(SCRIPT), "--args", canonical(args), "--timeout", "100000")
        self._sessions("alive")
        if name == "initial":
            self.project = value["pre"]["project"]["uuid"]
            require(text(self.project), "MISSING_PROJECT")
            pre = post = _context(self.meta, self.project, None)
        require(value.keys() == {"valid", "pre", "post", "data"} and value["valid"] is True
                and canonical(value["pre"]) == canonical(pre) and canonical(value["post"]) == canonical(post),
                "CONTEXT_MISMATCH", name)
        if start != end:
            require(value["data"] == post["doc"]["tabId"], "WRONG_TAB")
        elif name in ("initial", "final"):
            require(value["data"] is None, "UNEXPECTED_PAYLOAD")
        if name in ("schematic", "pcb"):
            # 在会话、活动文档和只读脚本均已核对时冻结读数，不能用返回对象自证。
            self._readbacks[name] = digest(value["data"])
        return value["data"]

    def check_readback(self, raw):
        require(self.owner is not None and self.project == raw["project"]
                and self.owner["sessionId"] == raw["session"]
                and self._readbacks == {k: digest(raw[k]) for k in ("schematic", "pcb")},
                "CAPTURE_BINDING")

    def _close(self):
        # 读取或文件保护失败后只允许复核会话并正常释放。绝不强关或猜测会话。
        self._sessions("alive", cleanup=True)
        sid = self.owner["sessionId"]
        result = self._call("session", "close", "--session", sid, "--destroy", cleanup=True)
        self._sessions("closed", cleanup=True)
        require(canonical(result) == canonical(dict(sessionId=sid, status="closed", headless=True)),
                "CLOSE_UNCONFIRMED")

    def collect(self):
        prior = self._sessions()
        opened = self._call("open", "--path", str(self.target), "--headless")
        sid = opened["sessionId"]
        require(text(sid) and not sid.startswith("-") and digest(sid) not in prior
                and type(opened["renderId"]) is int and opened["renderId"] > 0
                and opened["path"] == str(self.target) and opened["headless"] is True, "OPEN_MISMATCH")
        self.owner = opened
        current = self._sessions("alive", cleanup=True)
        require(current - prior == {digest(sid)}, "AMBIGUOUS_NEW_SESSION")
        try:
            if self.drift:
                raise self.drift
            self._step("initial")
            self._step("openPage", None, "page")
            sch = self._step("schematic", "page", "page")
            self._step("openPcb", "page", "pcb")
            pcb = self._step("pcb", "pcb", "pcb")
            self._step("final", "pcb", "pcb")
        finally:
            self._close()
        if self.drift:
            raise self.drift
        return dict(project=self.project, session=sid, schematic=sch, pcb=pcb)
