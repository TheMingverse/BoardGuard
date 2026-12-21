"""标准 OpenAI Chat Completions 兼容客户端（Python 标准库，禁止自动跟随重定向）。"""

import collections.abc
import contextvars
import errno
import http.client
import io
import ipaddress
import json
import math
import queue
import socket
import sys
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit, urlunsplit
from urllib.request import HTTPHandler, HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from boardguard.core.errors import BoardGuardError

SHORT_TIMEOUT_BASELINE_SECONDS = 30.0
DEFAULT_PLANNING_TIMEOUT_SECONDS = 90.0
DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS = 30.0
DEFAULT_TIMEOUT_SECONDS = DEFAULT_PLANNING_TIMEOUT_SECONDS
MIN_TIMEOUT_SECONDS = 5.0
MAX_TIMEOUT_SECONDS = 300.0
MIN_RUNTIME_TIMEOUT_SECONDS = 0.05
_RESPONSE_READ_CHUNK_BYTES = 65536
MODEL_PROVIDER_DEEPSEEK = "deepseek"
MODEL_PROVIDER_CUSTOM = "openai_compatible"
VALID_MODEL_PROVIDERS = frozenset({MODEL_PROVIDER_DEEPSEEK, MODEL_PROVIDER_CUSTOM})
MODEL_PROVIDER_LABELS = {
    MODEL_PROVIDER_DEEPSEEK: "默认 DeepSeek",
    MODEL_PROVIDER_CUSTOM: "自定义 OpenAI 兼容",
}

_LOCAL_HTTP_HOSTS = frozenset({"localhost", "127.0.0.1"})
_TOOL_UNSUPPORTED_HINTS = (
    "tool_calls",
    "tool_choice",
    "tools is not supported",
    "tools are not supported",
    "does not support tools",
    "doesn't support tools",
    "unsupported parameter: 'tools'",
    'unsupported parameter: "tools"',
    "unknown parameter: 'tools'",
    'unknown parameter: "tools"',
    "function calling",
    "function_call",
    "not support tool",
    "tool use",
    "role 'tool'",
    'role "tool"',
    "工具调用",
    "不支持工具",
)


class _NoRedirectHandler(HTTPRedirectHandler):
    """禁止自动跟随 HTTP 3xx 重定向，防止授权请求头被转发到未核对地址。"""

    def _block(self, req, fp, code, msg, headers):
        raise HTTPError(req.full_url, code, msg, headers, fp)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = _block
    http_error_302 = _block
    http_error_303 = _block
    http_error_307 = _block
    http_error_308 = _block


_ACTIVE_REQUEST_DEADLINE = contextvars.ContextVar("boardguard_active_request_deadline", default=None)
_DNS_RESOLVER_MAX_WORKERS = 2


class _DnsLookupRequest:
    __slots__ = ("host", "port", "deadline", "done", "cancelled", "result", "error")

    def __init__(self, host, port, deadline):
        self.host = host
        self.port = port
        self.deadline = float(deadline)
        self.done = threading.Event()
        self.cancelled = False
        self.result = None
        self.error = None


class _BoundedDnsResolver:
    """进程级有界守护线程 DNS 解析池（硬上限 max_workers=2）。

    Python 标准库在 Windows 下的 socket.getaddrinfo 为阻塞式系统调用，无法用 socket.settimeout 中断。
    通过固定上限的守护线程池承接域名解析：
    1. 调用方可在总 deadline 到达时立即收到 TimeoutError/MODEL_TIMEOUT；
    2. 无论连续超时多少次，绝不持续派生无法回收的新后台线程（线程总数严格 <= max_workers）；
    3. DNS 阶段在建连与发送 HTTP 请求之前执行，超时后不会打开任何 socket，也不会发出任何收费请求；
    4. 若系统底层 getaddrinfo 在调用方超时后才返回，工作线程会直接丢弃迟到结果并归还空闲槽位。
    """

    def __init__(self, max_workers=_DNS_RESOLVER_MAX_WORKERS):
        self._max_workers = max(1, int(max_workers))
        self._lock = threading.Lock()
        self._queue = queue.Queue()
        self._workers = []
        self._in_flight = 0
        self._discarded_stale = 0
        self._skipped_expired = 0

    def _ensure_worker_locked(self):
        self._workers = [t for t in self._workers if t.is_alive()]
        if len(self._workers) < self._max_workers:
            worker = threading.Thread(
                target=self._worker_loop,
                name=f"boardguard-dns-{len(self._workers) + 1}",
                daemon=True,
            )
            worker.start()
            self._workers.append(worker)

    def _worker_loop(self):
        while True:
            req = self._queue.get()
            try:
                if req.cancelled or time.monotonic() >= req.deadline:
                    with self._lock:
                        self._skipped_expired += 1
                    req.done.set()
                    continue
                with self._lock:
                    self._in_flight += 1
                try:
                    resolved = socket.getaddrinfo(req.host, req.port, 0, socket.SOCK_STREAM)
                except BaseException as exc:
                    if req.cancelled:
                        with self._lock:
                            self._discarded_stale += 1
                    else:
                        req.error = exc
                else:
                    if req.cancelled:
                        with self._lock:
                            self._discarded_stale += 1
                    else:
                        req.result = resolved
                finally:
                    with self._lock:
                        self._in_flight = max(0, self._in_flight - 1)
                    req.done.set()
            finally:
                self._queue.task_done()

    def resolve(self, host, port, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("model request exceeded total timeout")
        req = _DnsLookupRequest(host, port, deadline)
        with self._lock:
            alive = [t for t in self._workers if t.is_alive()]
            self._workers = alive
            if len(alive) < self._max_workers and (self._in_flight + self._queue.qsize() >= len(alive) or not alive):
                self._ensure_worker_locked()
            self._queue.put(req)
        finished = req.done.wait(timeout=max(deadline - time.monotonic(), 0.0))
        if not finished or time.monotonic() > deadline:
            req.cancelled = True
            raise TimeoutError("model request exceeded total timeout")
        if req.error is not None:
            raise req.error
        if req.result is None:
            raise TimeoutError("model request exceeded total timeout")
        return req.result

    def stats(self):
        with self._lock:
            alive = [t for t in self._workers if t.is_alive()]
            self._workers = alive
            return {
                "max_workers": self._max_workers,
                "alive_workers": len(alive),
                "in_flight": self._in_flight,
                "pending_queue": self._queue.qsize(),
                "discarded_stale": self._discarded_stale,
                "skipped_expired": self._skipped_expired,
            }


_DNS_RESOLVER = _BoundedDnsResolver(max_workers=_DNS_RESOLVER_MAX_WORKERS)


def _get_dns_resolver_stats():
    return _DNS_RESOLVER.stats()


def _is_ip_literal(host):
    if not isinstance(host, str) or not host:
        return False
    cleaned = host.strip("[]")
    try:
        ipaddress.ip_address(cleaned)
        return True
    except ValueError:
        return False


def _resolve_addrinfo_with_deadline(host, port, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("model request exceeded total timeout")
    if _is_ip_literal(host):
        return socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    return _DNS_RESOLVER.resolve(host, port, deadline)


def _create_deadline_connection(address, deadline, source_address=None):
    """在单次请求总 deadline 内完成 DNS 解析与多 IP 依次建连，避免多地址重试叠加超时。"""
    host, port = address
    infos = _resolve_addrinfo_with_deadline(host, port, deadline)
    if not infos:
        raise OSError("getaddrinfo returns an empty list")
    last_err = None
    for af, socktype, proto, _canonname, sa in infos:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("model request exceeded total timeout")
        sock = None
        try:
            sock = socket.socket(af, socktype, proto)
            sock.settimeout(max(remaining, 0.001))
            if source_address:
                sock.bind(source_address)
            sock.connect(sa)
            if time.monotonic() > deadline:
                sock.close()
                sock = None
                raise TimeoutError("model request exceeded total timeout")
            return sock
        except TimeoutError:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            if time.monotonic() >= deadline:
                raise
            last_err = TimeoutError("model request exceeded total timeout")
        except OSError as exc:
            last_err = exc
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    if last_err is not None:
        raise last_err
    raise OSError("getaddrinfo returns an empty list")


class _DeadlineSocketReader(io.RawIOBase):
    """围绕 SocketIO 的单次请求总截止时间底层读取器。

    复用原有 SocketIO 以完整保留 CPython 的 sock._io_refs 生命周期（确保 urllib 关闭 h.sock
    时不提前关闭连接，且在 HTTPResponse.close() 或超时异常时确定性关闭底层 OS socket）。
    每次底层 recv_into 前后均按单调时钟 deadline 收紧 socket timeout，从而同时覆盖：
    状态行、多行/逐字节慢响应头（HTTPResponse.begin / parse_headers）及定长/分块/错误响应体。
    """

    def __init__(self, sock, deadline, raw_socket_io=None):
        self._sock = sock
        self._raw = raw_socket_io if raw_socket_io is not None else sock.makefile("rb", buffering=0)
        self._deadline = float(deadline)

    def readable(self):
        return True

    def set_deadline(self, deadline):
        self._deadline = float(deadline)

    def readinto(self, b):
        if self.closed:
            return 0
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("model request exceeded total timeout")
        try:
            self._sock.settimeout(max(remaining, 0.001))
        except OSError:
            pass
        n = self._raw.readinto(b)
        if time.monotonic() > self._deadline:
            raise TimeoutError("model request exceeded total timeout")
        return n

    def close(self):
        if not self.closed:
            try:
                self._raw.close()
            finally:
                super().close()


class _DeadlineHTTPResponse(http.client.HTTPResponse):
    """将 HTTPResponse.fp 替换为受总 deadline 约束的缓冲读取器，覆盖响应头与响应体全阶段。"""

    _request_deadline = None

    def __init__(self, sock, debuglevel=0, method=None, url=None):
        super().__init__(sock, debuglevel=debuglevel, method=method, url=url)
        deadline = self._request_deadline
        if deadline is None:
            deadline = _ACTIVE_REQUEST_DEADLINE.get()
        self._deadline_reader = None
        if deadline is not None and self.fp is not None:
            detach_fn = getattr(self.fp, "detach", None)
            if callable(detach_fn):
                raw_socket_io = detach_fn()
                self._deadline_reader = _DeadlineSocketReader(sock, deadline, raw_socket_io=raw_socket_io)
                self.fp = io.BufferedReader(self._deadline_reader)


def _make_deadline_response_class(deadline):
    class _BoundDeadlineHTTPResponse(_DeadlineHTTPResponse):
        _request_deadline = float(deadline)

    return _BoundDeadlineHTTPResponse


class _DeadlineHTTPConnectionMixin:
    """为 HTTPConnection / HTTPSConnection 注入单次请求整体 deadline 约束与立即释放连接语义。"""

    def _init_deadline(self, timeout):
        active = _ACTIVE_REQUEST_DEADLINE.get()
        if active is not None:
            self._deadline = float(active)
        else:
            fallback = float(timeout) if isinstance(timeout, (int, float)) and timeout > 0 else DEFAULT_TIMEOUT_SECONDS
            self._deadline = time.monotonic() + fallback
        self.response_class = _make_deadline_response_class(self._deadline)

    def _remaining_timeout(self):
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("model request exceeded total timeout")
        return remaining

    def _connect_tcp_with_deadline(self):
        sys.audit("http.client.connect", self, self.host, self.port)
        self.sock = _create_deadline_connection(
            (self.host, self.port),
            self._deadline,
            source_address=self.source_address,
        )
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as exc:
            if exc.errno != errno.ENOPROTOOPT:
                self.close()
                raise
        if self._tunnel_host:
            try:
                self._tunnel()
            except Exception:
                self.close()
                raise

    def send(self, data):
        if self.sock is None:
            if self.auto_open:
                self.connect()
            else:
                raise http.client.NotConnected()
        if hasattr(data, "read"):
            encode = self._is_textIO(data)
            while datablock := data.read(self.blocksize):
                if encode:
                    datablock = datablock.encode("iso-8859-1")
                remaining = self._remaining_timeout()
                self.sock.settimeout(max(remaining, 0.001))
                sys.audit("http.client.send", self, datablock)
                self.sock.sendall(datablock)
                if time.monotonic() > self._deadline:
                    raise TimeoutError("model request exceeded total timeout")
            return
        if isinstance(data, (bytes, bytearray, memoryview)):
            view = memoryview(data)
            sys.audit("http.client.send", self, data)
            offset = 0
            total_len = len(view)
            while offset < total_len:
                remaining = self._remaining_timeout()
                self.sock.settimeout(max(remaining, 0.001))
                chunk = view[offset : offset + _RESPONSE_READ_CHUNK_BYTES]
                self.sock.sendall(chunk)
                offset += len(chunk)
                if time.monotonic() > self._deadline:
                    raise TimeoutError("model request exceeded total timeout")
            return
        if isinstance(data, collections.abc.Iterable):
            for item in data:
                remaining = self._remaining_timeout()
                self.sock.settimeout(max(remaining, 0.001))
                sys.audit("http.client.send", self, item)
                self.sock.sendall(item)
                if time.monotonic() > self._deadline:
                    raise TimeoutError("model request exceeded total timeout")
            return
        raise TypeError("data should be a bytes-like object or an iterable, got %r" % type(data))

    def getresponse(self):
        try:
            remaining = self._remaining_timeout()
            if self.sock is not None:
                self.sock.settimeout(max(remaining, 0.001))
            return super().getresponse()
        except Exception:
            self.close()
            raise


class _DeadlineHTTPConnection(_DeadlineHTTPConnectionMixin, http.client.HTTPConnection):
    def __init__(self, host, port=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, blocksize=8192):
        super().__init__(host, port=port, timeout=timeout, source_address=source_address, blocksize=blocksize)
        self._init_deadline(timeout)

    def connect(self):
        self._connect_tcp_with_deadline()


class _DeadlineHTTPSConnection(_DeadlineHTTPConnectionMixin, http.client.HTTPSConnection):
    def __init__(
        self,
        host,
        port=None,
        *,
        timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
        source_address=None,
        context=None,
        blocksize=8192,
    ):
        super().__init__(
            host,
            port=port,
            timeout=timeout,
            source_address=source_address,
            context=context,
            blocksize=blocksize,
        )
        self._init_deadline(timeout)

    def connect(self):
        self._connect_tcp_with_deadline()
        server_hostname = self._tunnel_host if self._tunnel_host else self.host
        try:
            remaining = self._remaining_timeout()
            self.sock.settimeout(max(remaining, 0.001))
            self.sock = self._context.wrap_socket(self.sock, server_hostname=server_hostname)
            if time.monotonic() > self._deadline:
                raise TimeoutError("model request exceeded total timeout")
        except Exception:
            self.close()
            raise


class _DeadlineHTTPHandler(HTTPHandler):
    def http_open(self, req):
        return self.do_open(_DeadlineHTTPConnection, req)


class _DeadlineHTTPSHandler(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_DeadlineHTTPSConnection, req, context=self._context)


_NO_REDIRECT_OPENER = build_opener(_NoRedirectHandler(), _DeadlineHTTPHandler(), _DeadlineHTTPSHandler())


def no_redirect_urlopen(request, timeout=DEFAULT_TIMEOUT_SECONDS, *, deadline=None):
    token = None
    active_deadline = _ACTIVE_REQUEST_DEADLINE.get()
    if deadline is not None:
        active_deadline = float(deadline)
        token = _ACTIVE_REQUEST_DEADLINE.set(active_deadline)
    elif active_deadline is None:
        active_deadline = time.monotonic() + float(timeout)
        token = _ACTIVE_REQUEST_DEADLINE.set(active_deadline)
    try:
        remaining = active_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("model request exceeded total timeout")
        return _NO_REDIRECT_OPENER.open(request, timeout=max(remaining, 0.001))
    finally:
        if token is not None:
            _ACTIVE_REQUEST_DEADLINE.reset(token)


def _format_timeout_seconds(seconds):
    value = float(seconds)
    if value.is_integer():
        return str(int(round(value)))
    formatted = f"{value:.3f}".rstrip("0").rstrip(".")
    return formatted if formatted and formatted != "0" else f"{value:g}"


def validate_timeout_seconds(
    value,
    *,
    default=None,
    min_seconds=MIN_TIMEOUT_SECONDS,
    max_seconds=MAX_TIMEOUT_SECONDS,
    field_label="模型请求超时",
) -> float:
    """校验模型请求超时秒数（拒绝空值、bool、非数字、NaN/Inf、<=0 及越界值）。"""
    min_val = float(min_seconds)
    max_val = float(max_seconds)
    if value is None:
        if default is not None:
            return validate_timeout_seconds(
                default,
                default=None,
                min_seconds=min_val,
                max_seconds=max_val,
                field_label=field_label,
            )
        raise BoardGuardError(
            "INVALID_TIMEOUT",
            f"{field_label}不能为空，必须在 {_format_timeout_seconds(min_val)}~{_format_timeout_seconds(max_val)} 秒之间",
            details={"field": field_label, "min_seconds": min_val, "max_seconds": max_val},
            exit_code=2,
        )
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BoardGuardError(
            "INVALID_TIMEOUT",
            f"{field_label}必须为有效数字（{_format_timeout_seconds(min_val)}~{_format_timeout_seconds(max_val)} 秒）",
            details={
                "field": field_label,
                "received_type": type(value).__name__,
                "min_seconds": min_val,
                "max_seconds": max_val,
            },
            exit_code=2,
        )
    try:
        parsed = float(value)
    except OverflowError as exc:
        raise BoardGuardError(
            "INVALID_TIMEOUT",
            f"{field_label}超出有效范围，必须在 {_format_timeout_seconds(min_val)}~{_format_timeout_seconds(max_val)} 秒之间",
            details={"field": field_label, "min_seconds": min_val, "max_seconds": max_val},
            exit_code=2,
        ) from exc
    if not math.isfinite(parsed):
        raise BoardGuardError(
            "INVALID_TIMEOUT",
            f"{field_label}必须为有限数字（{_format_timeout_seconds(min_val)}~{_format_timeout_seconds(max_val)} 秒）",
            details={"field": field_label, "min_seconds": min_val, "max_seconds": max_val},
            exit_code=2,
        )
    if parsed <= 0 or parsed < min_val or parsed > max_val:
        raise BoardGuardError(
            "INVALID_TIMEOUT",
            f"{field_label}必须在 {_format_timeout_seconds(min_val)}~{_format_timeout_seconds(max_val)} 秒之间"
            f"（当前为 {_format_timeout_seconds(parsed)} 秒）",
            details={"field": field_label, "value": parsed, "min_seconds": min_val, "max_seconds": max_val},
            exit_code=2,
        )
    return parsed


def _build_timeout_error(provider_label, timeout_seconds):
    formatted = _format_timeout_seconds(timeout_seconds)
    return BoardGuardError(
        "MODEL_TIMEOUT",
        f"请求{provider_label}超时（超过 {formatted} 秒），请检查网络或服务地址后重试",
        details={"timeout_seconds": float(timeout_seconds)},
        exit_code=2,
    )


def _extract_response_socket(response):
    """尽力提取底层 socket 对象，以便在分块读取响应体期间持续收紧剩余超时。"""
    visited = set()
    queue_objs = [response]
    while queue_objs:
        obj = queue_objs.pop(0)
        if obj is None or id(obj) in visited:
            continue
        visited.add(id(obj))
        if isinstance(obj, socket.socket):
            return obj
        for attr in ("_sock", "sock"):
            candidate = getattr(obj, attr, None)
            if candidate is not None and callable(getattr(candidate, "settimeout", None)):
                return candidate
        for attr in ("fp", "raw", "_deadline_reader"):
            nxt = getattr(obj, attr, None)
            if nxt is not None and id(nxt) not in visited:
                queue_objs.append(nxt)
    return None


def _read_body_with_deadline(response, deadline):
    """在单次请求总时长截止线内读取完整响应体，防止慢速分片绕过单次 socket timeout。"""
    if isinstance(response, (http.client.HTTPResponse, io.IOBase)):
        deadline_reader = getattr(response, "_deadline_reader", None)
        if deadline_reader is not None and callable(getattr(deadline_reader, "set_deadline", None)):
            deadline_reader.set_deadline(deadline)
        sock = _extract_response_socket(response)
        read_fn = getattr(response, "read1", None)
        if not callable(read_fn):
            read_fn = response.read
        chunks = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("model response exceeded total timeout")
            if sock is not None:
                try:
                    sock.settimeout(max(remaining, 0.001))
                except OSError:
                    pass
            chunk = read_fn(_RESPONSE_READ_CHUNK_BYTES)
            if time.monotonic() > deadline:
                raise TimeoutError("model response exceeded total timeout")
            if not chunk:
                if (
                    isinstance(response, http.client.HTTPResponse)
                    and not response.chunked
                    and isinstance(response.length, int)
                    and response.length > 0
                ):
                    raise http.client.IncompleteRead(b"".join(chunks), response.length)
                break
            chunks.append(chunk)
            if isinstance(response, http.client.HTTPResponse) and response.fp is None:
                break
        return b"".join(chunks)

    # 非 HTTPResponse/IOBase 的测试替身（如 MagicMock / _FakeResponse）：仅单次调用 read() 并在前后核对 deadline。
    if deadline - time.monotonic() <= 0:
        raise TimeoutError("model response exceeded total timeout")
    raw_bytes = response.read()
    if time.monotonic() > deadline:
        raise TimeoutError("model response exceeded total timeout")
    return raw_bytes


def sanitize_secret(text, secret):
    if not text:
        return ""
    cleaned = str(text)
    if secret:
        cleaned = cleaned.replace(secret, "[REDACTED]")
        encoded = quote(secret, safe="")
        if encoded and encoded != secret:
            cleaned = cleaned.replace(encoded, "[REDACTED]")
    return cleaned


def _contains_secret_text(text, secret):
    if not secret or not isinstance(text, str) or not text:
        return False
    if secret in text:
        return True
    encoded = quote(secret, safe="")
    return bool(encoded and encoded != secret and encoded in text)


def _tree_contains_secret(obj, secret):
    if not secret:
        return False
    if isinstance(obj, str):
        return _contains_secret_text(obj, secret)
    if isinstance(obj, dict):
        for k, v in obj.items():
            if _tree_contains_secret(k, secret) or _tree_contains_secret(v, secret):
                return True
        return False
    if isinstance(obj, (list, tuple)):
        return any(_tree_contains_secret(item, secret) for item in obj)
    return False


def _validate_hostname(hostname, raw_netloc):
    if not hostname:
        raise BoardGuardError("INVALID_ENDPOINT_URL", "服务地址缺少有效主机名，请核对地址格式", exit_code=2)
    if any(ch.isspace() or ch in "/\\?#@[]" for ch in hostname):
        raise BoardGuardError("INVALID_ENDPOINT_URL", "服务地址中的主机名格式无效，请核对地址格式", exit_code=2)
    if ":" in hostname:
        # IPv6 字面量必须能被标准库解析。
        try:
            ipaddress.ip_address(hostname)
        except ValueError as exc:
            raise BoardGuardError("INVALID_ENDPOINT_URL", "服务地址中的 IPv6 主机格式无效，请核对地址格式", exit_code=2) from exc
    else:
        if "[" in raw_netloc or "]" in raw_netloc:
            raise BoardGuardError("INVALID_ENDPOINT_URL", "服务地址中的方括号格式无效，请核对地址格式", exit_code=2)
        if hostname.startswith(".") or hostname.endswith(".") or ".." in hostname:
            raise BoardGuardError("INVALID_ENDPOINT_URL", "服务地址中的主机名格式无效，请核对地址格式", exit_code=2)


def normalize_model_provider(provider):
    if not isinstance(provider, str) or provider.strip() not in VALID_MODEL_PROVIDERS:
        raise BoardGuardError(
            "INVALID_MODEL_PROVIDER",
            f"不支持的模型配置类型 {provider!r}；仅支持 deepseek 或 openai_compatible",
            details={"provider": provider},
            exit_code=2,
        )
    return provider.strip()


def normalize_openai_endpoint(raw_url):
    """校验并规范化 OpenAI Chat Completions 服务地址。

    - 支持基础地址（如 `https://example.com/v1`），本地自动补齐 `/chat/completions`；
    - 支持直接粘贴以 `/chat/completions` 结尾的完整地址；
    - 远端网络服务强制 HTTPS，仅 `localhost` 或 `127.0.0.1` 允许 HTTP 本地联调；
    - 拒绝查询参数（?）、片段标识（#）、内嵌账号密码与格式错误的地址，错误提示不回显用户输入。
    """
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise BoardGuardError("INVALID_ENDPOINT_URL", "请输入模型服务地址", exit_code=2)

    cleaned = raw_url.strip()
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise BoardGuardError("INVALID_ENDPOINT_URL", "服务地址格式无效，不能包含空白或控制字符", exit_code=2)

    try:
        parsed = urlsplit(cleaned)
    except ValueError as exc:
        raise BoardGuardError("INVALID_ENDPOINT_URL", "服务地址格式无效，请核对括号、主机名或端口格式", exit_code=2) from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("https", "http"):
        raise BoardGuardError(
            "INVALID_ENDPOINT_URL",
            "服务地址必须以 https:// 开头（本地联调可使用 http://localhost 或 http://127.0.0.1）",
            exit_code=2,
        )

    if "#" in cleaned or parsed.fragment:
        raise BoardGuardError("INVALID_ENDPOINT_URL", "服务地址不能包含 # 片段标识，请核对地址格式", exit_code=2)

    if "?" in cleaned or parsed.query:
        raise BoardGuardError(
            "INVALID_ENDPOINT_URL",
            "服务地址不能包含查询参数（?），请移除问号及参数并在 API 密钥框中输入凭证",
            exit_code=2,
        )

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise BoardGuardError(
            "INVALID_ENDPOINT_URL",
            "服务地址中不能包含账号密码，请在 API 密钥框中输入凭证",
            exit_code=2,
        )

    try:
        hostname = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError as exc:
        raise BoardGuardError("INVALID_ENDPOINT_URL", "服务地址中的主机或端口号无效，请核对地址格式", exit_code=2) from exc

    _validate_hostname(hostname, parsed.netloc)

    if port is not None and not (1 <= port <= 65535):
        raise BoardGuardError("INVALID_ENDPOINT_URL", "服务地址中的端口号超出有效范围（1~65535）", exit_code=2)

    if scheme == "http" and hostname not in _LOCAL_HTTP_HOSTS:
        raise BoardGuardError(
            "INVALID_ENDPOINT_URL",
            "网络模型服务必须使用 HTTPS 地址（仅 localhost 或 127.0.0.1 允许使用 HTTP 本地联调）",
            exit_code=2,
        )

    host_part = f"[{hostname}]" if ":" in hostname else hostname
    netloc = f"{host_part}:{port}" if port is not None else host_part

    path = (parsed.path or "").rstrip("/")
    if not path.endswith("/chat/completions"):
        path = f"{path}/chat/completions"

    try:
        return urlunsplit((scheme, netloc, path, "", ""))
    except ValueError as exc:
        raise BoardGuardError("INVALID_ENDPOINT_URL", "服务地址格式无效，请核对地址后重试", exit_code=2) from exc


def resolve_custom_api_key(ui_key=None, *, saved_key=None):
    """按窗口输入、对应地址已保存密钥的顺序解析自定义服务凭证（绝不借用 DeepSeek 环境变量）。"""
    if isinstance(ui_key, str) and ui_key.strip():
        return ui_key.strip(), "window_input"
    if isinstance(saved_key, str) and saved_key.strip():
        return saved_key.strip(), "windows_credential_manager"
    raise BoardGuardError(
        "MISSING_API_KEY",
        "缺少当前服务地址的 API 密钥：请在窗口输入 API 密钥或先保存该地址的密钥",
        exit_code=2,
    )


def extract_http_error_message(raw_body, secret):
    """先完整脱敏再提取或截断 HTTP 错误详情，避免截断把密钥切半而漏脱敏。"""
    if not raw_body:
        return ""
    sanitized_raw = sanitize_secret(raw_body, secret)
    try:
        parsed = json.loads(sanitized_raw)
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict) and err.get("message"):
                return sanitize_secret(str(err["message"]), secret).strip()[:300]
            if isinstance(err, str):
                return sanitize_secret(err, secret).strip()[:300]
            if parsed.get("message"):
                return sanitize_secret(str(parsed["message"]), secret).strip()[:300]
    except json.JSONDecodeError:
        pass
    return sanitized_raw.strip()[:300]


def _raise_if_credential_echoed(secret, *, raw_body=None, parsed_data=None, tool_calls=None):
    """检查模型成功响应（原始正文、全部元数据与普通文本、以及二次解析后的工具参数）是否回显当前请求密钥。"""
    if not secret:
        return
    echoed = False
    if raw_body is not None and _contains_secret_text(raw_body, secret):
        echoed = True
    elif parsed_data is not None and _tree_contains_secret(parsed_data, secret):
        echoed = True
    elif tool_calls:
        for item in tool_calls:
            func = item.get("function") if isinstance(item, dict) else None
            raw_args = func.get("arguments") if isinstance(func, dict) else None
            if isinstance(raw_args, str):
                if _contains_secret_text(raw_args, secret):
                    echoed = True
                    break
                try:
                    parsed_args = json.loads(raw_args)
                except json.JSONDecodeError:
                    parsed_args = None
                if parsed_args is not None and _tree_contains_secret(parsed_args, secret):
                    echoed = True
                    break
    if echoed:
        raise BoardGuardError(
            "MODEL_RESPONSE_CONTAINS_CREDENTIAL",
            "检测到模型服务响应中包含当前请求使用的 API 密钥，出于安全保护已拦截本轮回复",
            exit_code=2,
        )


def _looks_like_tools_unsupported(status, detail_msg, tools_sent):
    if not tools_sent or status not in (400, 404, 422, 501):
        return False
    lowered = (detail_msg or "").lower()
    if any(hint in lowered for hint in _TOOL_UNSUPPORTED_HINTS):
        return True
    return ("tool" in lowered or "function" in lowered) and (
        "not support" in lowered or "unsupported" in lowered or "unknown" in lowered or "invalid" in lowered
    )


def parse_chat_completion_response(raw_body, request_model, secret, *, provider_label="模型服务"):
    # 先在原始响应正文层面拦截密钥回显，确保任何明文回显都不会进入界面、日志或后续解析。
    _raise_if_credential_echoed(secret, raw_body=raw_body)

    try:
        data = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise BoardGuardError(
            "MODEL_RESPONSE_INVALID",
            f"{provider_label}返回非 JSON 响应: {sanitize_secret(exc, secret)}",
            exit_code=2,
        ) from exc

    # 对 JSON 解码后的整棵对象树（覆盖普通文本、响应元数据及转义后的字符串）再次检查密钥回显。
    _raise_if_credential_echoed(secret, parsed_data=data)

    if not isinstance(data, dict):
        raise BoardGuardError("MODEL_RESPONSE_INVALID", f"{provider_label}响应顶层不是 JSON 对象", exit_code=2)

    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise BoardGuardError("MODEL_RESPONSE_INVALID", f"{provider_label}响应缺少有效的 choices[0]", exit_code=2)

    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        raise BoardGuardError("MODEL_RESPONSE_INVALID", f"{provider_label}响应缺少有效的 choices[0].message", exit_code=2)

    raw_tool_calls = message.get("tool_calls")
    if raw_tool_calls is None:
        normalized_calls = []
    elif isinstance(raw_tool_calls, list):
        normalized_calls = []
        for item in raw_tool_calls:
            if not isinstance(item, dict) or not isinstance(item.get("function"), dict):
                raise BoardGuardError("MODEL_RESPONSE_INVALID", f"{provider_label}返回的 tool_calls 项格式无效", exit_code=2)
            call_id = item.get("id")
            func = item["function"]
            func_name = func.get("name")
            func_args = func.get("arguments")
            if not isinstance(call_id, str) or not call_id.strip():
                raise BoardGuardError("MODEL_RESPONSE_INVALID", f"{provider_label}返回的 tool_call 缺少有效 id", exit_code=2)
            if not isinstance(func_name, str) or not func_name.strip():
                raise BoardGuardError("MODEL_RESPONSE_INVALID", f"{provider_label}返回的 tool_call 缺少函数名", exit_code=2)
            if not isinstance(func_args, str):
                raise BoardGuardError("MODEL_RESPONSE_INVALID", f"{provider_label}返回的 tool_call 参数不是字符串", exit_code=2)
            normalized_calls.append(
                {
                    "id": call_id,
                    "type": item.get("type", "function"),
                    "function": {"name": func_name, "arguments": func_args},
                }
            )
    else:
        raise BoardGuardError("MODEL_RESPONSE_INVALID", f"{provider_label}响应中的 tool_calls 不是列表", exit_code=2)

    finish_reason = choice.get("finish_reason")
    if message.get("function_call") is not None and not normalized_calls:
        raise BoardGuardError(
            "MODEL_TOOLS_UNSUPPORTED",
            f"{provider_label}返回了旧版 function_call 而非标准 OpenAI tool_calls，当前不支持该工具协议",
            exit_code=2,
        )
    if finish_reason == "tool_calls" and not normalized_calls:
        raise BoardGuardError(
            "MODEL_RESPONSE_INVALID",
            f"{provider_label}声明 finish_reason=tool_calls，但未返回有效的 tool_calls",
            exit_code=2,
        )

    content = message.get("content")
    if content is not None and not isinstance(content, str):
        raise BoardGuardError("MODEL_RESPONSE_INVALID", f"{provider_label}响应中的 message.content 格式无效", exit_code=2)

    # 再对解析后的 tool_calls.function.arguments JSON 内部字符串检查密钥回显（防二次转义逃逸）。
    _raise_if_credential_echoed(secret, tool_calls=normalized_calls)

    return {
        "request_model": request_model,
        "response_model": data.get("model"),
        "response_id": data.get("id"),
        "finish_reason": finish_reason,
        "usage": data.get("usage") if isinstance(data.get("usage"), dict) else None,
        "message": {
            "role": message.get("role", "assistant"),
            "content": content,
            "tool_calls": normalized_calls,
        },
    }


def _read_model_response(request, *, api_key, provider_label, timeout, urlopen_fn=None, tools_sent=False):
    total_timeout = validate_timeout_seconds(
        timeout,
        min_seconds=MIN_RUNTIME_TIMEOUT_SECONDS,
        max_seconds=MAX_TIMEOUT_SECONDS,
        field_label="模型请求超时",
    )
    deadline = time.monotonic() + total_timeout
    deadline_token = _ACTIVE_REQUEST_DEADLINE.set(deadline)
    try:
        with (urlopen_fn or no_redirect_urlopen)(request, timeout=total_timeout) as response:
            status = getattr(response, "status", 200)
            if isinstance(status, int) and 300 <= status < 400:
                raise BoardGuardError(
                    "MODEL_REDIRECT_BLOCKED",
                    f"{provider_label}返回了重定向（HTTP {status}），出于安全保护已停止请求，请核对服务地址是否正确",
                    details={"http_status": status},
                    exit_code=2,
                )
            raw_bytes = _read_body_with_deadline(response, deadline)
            raw_text = raw_bytes.decode("utf-8") if isinstance(raw_bytes, (bytes, bytearray)) else str(raw_bytes)
    except BoardGuardError:
        raise
    except HTTPError as exc:
        err_body = ""
        try:
            err_fp = getattr(exc, "fp", None)
            if isinstance(err_fp, (http.client.HTTPResponse, io.IOBase)):
                err_deadline = min(deadline, time.monotonic() + 2.0)
                raw_err = _read_body_with_deadline(err_fp, err_deadline)
            else:
                raw_err = exc.read()
            if isinstance(raw_err, (bytes, bytearray)):
                err_body = raw_err.decode("utf-8", errors="replace")
            elif raw_err is not None:
                err_body = str(raw_err)
        except Exception:
            pass
        finally:
            try:
                exc.close()
            except Exception:
                pass
        detail_msg = extract_http_error_message(err_body, api_key)
        status = exc.code
        if 300 <= status < 400:
            location = ""
            try:
                location = exc.headers.get("Location", "") if exc.headers else ""
            except Exception:
                location = ""
            raise BoardGuardError(
                "MODEL_REDIRECT_BLOCKED",
                f"{provider_label}返回了重定向（HTTP {status}），出于安全保护已停止请求，请核对服务地址是否正确",
                details={"http_status": status, "location": sanitize_secret(location, api_key)},
                exit_code=2,
            ) from exc
        if status in (401, 403):
            raise BoardGuardError(
                "MODEL_AUTH_FAILED",
                f"{provider_label}鉴权失败（HTTP {status}），请检查 API 密钥是否有效"
                + (f"：{detail_msg}" if detail_msg else ""),
                details={"http_status": status},
                exit_code=2,
            ) from exc
        if status == 429:
            raise BoardGuardError(
                "MODEL_RATE_LIMITED",
                f"{provider_label}请求触发限流（HTTP 429），请稍后重试"
                + (f"：{detail_msg}" if detail_msg else ""),
                details={"http_status": status},
                exit_code=2,
            ) from exc
        if _looks_like_tools_unsupported(status, detail_msg, tools_sent):
            raise BoardGuardError(
                "MODEL_TOOLS_UNSUPPORTED",
                f"当前模型或服务不支持 OpenAI 工具调用协议（HTTP {status}），无法完成受控查询与规划"
                + (f"：{detail_msg}" if detail_msg else ""),
                details={"http_status": status},
                exit_code=2,
            ) from exc
        if status >= 500:
            raise BoardGuardError(
                "MODEL_SERVICE_ERROR",
                f"{provider_label}服务端异常（HTTP {status}），请稍后重试"
                + (f"：{detail_msg}" if detail_msg else ""),
                details={"http_status": status},
                exit_code=2,
            ) from exc
        raise BoardGuardError(
            "MODEL_HTTP_ERROR",
            f"{provider_label}接口请求失败（HTTP {status}）" + (f"：{detail_msg}" if detail_msg else ""),
            details={"http_status": status},
            exit_code=2,
        ) from exc
    except (TimeoutError, socket.timeout) as exc:
        raise _build_timeout_error(provider_label, total_timeout) from exc
    except URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise _build_timeout_error(provider_label, total_timeout) from exc
        raise BoardGuardError(
            "MODEL_NETWORK_ERROR",
            f"无法连接{provider_label}接口：{sanitize_secret(exc.reason, api_key)}",
            exit_code=2,
        ) from exc
    except (http.client.IncompleteRead, http.client.RemoteDisconnected, http.client.HTTPException) as exc:
        raise BoardGuardError(
            "MODEL_NETWORK_ERROR",
            f"读取{provider_label}响应时连接异常中断：{sanitize_secret(exc, api_key)}",
            exit_code=2,
        ) from exc
    except OSError as exc:
        raise BoardGuardError(
            "MODEL_NETWORK_ERROR",
            f"请求{provider_label}发生网络错误：{sanitize_secret(exc, api_key)}",
            exit_code=2,
        ) from exc
    except UnicodeDecodeError as exc:
        raise BoardGuardError(
            "MODEL_RESPONSE_INVALID",
            f"{provider_label}返回的响应编码无效",
            exit_code=2,
        ) from exc
    finally:
        _ACTIVE_REQUEST_DEADLINE.reset(deadline_token)

    return raw_text


def list_openai_models(endpoint, api_key, *, timeout=DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS):
    """从同一服务的模型列表入口读取模型 ID，无需指定模型。"""
    effective_timeout = validate_timeout_seconds(
        timeout,
        min_seconds=MIN_RUNTIME_TIMEOUT_SECONDS,
        max_seconds=MAX_TIMEOUT_SECONDS,
        field_label="模型列表请求超时",
    )
    completion_url = normalize_openai_endpoint(endpoint)
    models_url = completion_url.removesuffix("/chat/completions") + "/models"
    key, _ = resolve_custom_api_key(api_key)
    request = Request(
        models_url,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {key}",
            "User-Agent": "BoardGuard/1.0",
        },
        method="GET",
    )
    raw_text = _read_model_response(request, api_key=key, provider_label="模型服务", timeout=effective_timeout)
    _raise_if_credential_echoed(key, raw_body=raw_text)
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise BoardGuardError("MODEL_RESPONSE_INVALID", "模型列表响应格式无效", exit_code=2) from exc
    _raise_if_credential_echoed(key, parsed_data=payload)
    entries = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        raise BoardGuardError("MODEL_RESPONSE_INVALID", "模型列表响应格式无效", exit_code=2)
    model_ids = set()
    for entry in entries:
        model_id = entry.get("id") if isinstance(entry, dict) else None
        if isinstance(model_id, str) and model_id.strip() and model_id.strip().isprintable():
            model_ids.add(model_id.strip())
    if entries and not model_ids:
        raise BoardGuardError("MODEL_RESPONSE_INVALID", "模型列表没有有效的模型名称", exit_code=2)
    return sorted(model_ids)


class OpenAICompatibleClient:
    """使用 Python 标准库调用 OpenAI Chat Completions 兼容接口的通用客户端。"""

    provider = MODEL_PROVIDER_CUSTOM
    provider_label = "模型服务"
    # 部分兼容服务把生成可见回复之前的推理也计入输出额度。
    _connection_test_max_tokens = 128

    def __init__(
        self,
        api_key,
        *,
        model,
        endpoint,
        timeout=DEFAULT_PLANNING_TIMEOUT_SECONDS,
        connection_timeout=None,
        credential_source="window_input",
        extra_body=None,
        urlopen_fn=None,
    ):
        if not isinstance(api_key, str) or not api_key.strip():
            raise BoardGuardError("MISSING_API_KEY", f"{self.provider_label} API 密钥不能为空", exit_code=2)
        if not isinstance(model, str) or not model.strip():
            raise BoardGuardError("INVALID_MODEL_NAME", "模型名称不能为空", exit_code=2)
        self._api_key = api_key.strip()
        self.model = model.strip()
        self.endpoint = normalize_openai_endpoint(endpoint)
        self.timeout = validate_timeout_seconds(
            timeout,
            min_seconds=MIN_RUNTIME_TIMEOUT_SECONDS,
            max_seconds=MAX_TIMEOUT_SECONDS,
            field_label="模型规划请求超时",
        )
        if connection_timeout is None:
            self.connection_timeout = min(self.timeout, DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS)
        else:
            self.connection_timeout = validate_timeout_seconds(
                connection_timeout,
                min_seconds=MIN_RUNTIME_TIMEOUT_SECONDS,
                max_seconds=MAX_TIMEOUT_SECONDS,
                field_label="模型连接测试超时",
            )
        self.credential_source = credential_source
        self._extra_body = dict(extra_body) if extra_body else {}
        self._urlopen_fn = urlopen_fn

    def chat_completions(self, messages, tools, *, max_tokens=None, timeout=None):
        effective_timeout = (
            self.timeout
            if timeout is None
            else validate_timeout_seconds(
                timeout,
                min_seconds=MIN_RUNTIME_TIMEOUT_SECONDS,
                max_seconds=MAX_TIMEOUT_SECONDS,
                field_label="模型请求超时",
            )
        )
        body_dict = {
            "model": self.model,
            "messages": messages,
            "stream": False,
        }
        if self._extra_body:
            body_dict.update(self._extra_body)
        if tools is not None:
            body_dict["tools"] = tools
            body_dict["tool_choice"] = "auto"
        if max_tokens is not None:
            body_dict["max_tokens"] = max_tokens

        payload_bytes = json.dumps(body_dict, ensure_ascii=False).encode("utf-8")
        request = Request(
            self.endpoint,
            data=payload_bytes,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._api_key}",
                "User-Agent": "BoardGuard/1.0",
            },
            method="POST",
        )
        raw_text = _read_model_response(
            request,
            api_key=self._api_key,
            provider_label=self.provider_label,
            timeout=effective_timeout,
            urlopen_fn=self._urlopen_fn,
            tools_sent=tools is not None,
        )
        return parse_chat_completion_response(
            raw_text,
            self.model,
            self._api_key,
            provider_label=self.provider_label,
        )

    def test_connection(self):
        result = self.chat_completions(
            messages=[{"role": "user", "content": "只回复 OK。"}],
            tools=None,
            max_tokens=self._connection_test_max_tokens,
            timeout=self.connection_timeout,
        )
        message = result["message"]
        has_text = bool((message["content"] or "").strip())
        if not has_text and not message["tool_calls"] and result["finish_reason"] == "length":
            raise BoardGuardError(
                "MODEL_PROBE_TRUNCATED",
                "模型已响应，但连接测试达到输出上限时还没有返回文字。",
                exit_code=2,
            )
        if not has_text or message["tool_calls"]:
            raise BoardGuardError(
                "MODEL_RESPONSE_INVALID",
                f"{self.provider_label}未返回有效的连接测试消息",
                exit_code=2,
            )
        return result
