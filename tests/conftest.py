from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest

DATA = Path(__file__).parent / "data"
# sdk/python/tests -> repository root
REPO = Path(__file__).resolve().parents[3]

SECRET = "pum_sk_01JCM4T8Z2Q0V7N3K5R9XB6DYE_AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8"
KEY_ID = "key_01JCM4T8Z2Q0V7N3K5R9XB6DYE"


def load(name: str) -> Any:
    return json.loads((DATA / name).read_text(encoding="utf-8"))


@dataclass
class Recorded:
    method: str
    target: str  # path + query exactly as sent
    headers: Dict[str, str]  # keys lowercased
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


Reply = Tuple[int, Dict[str, str], bytes]


@dataclass
class Stub:
    """A local HTTP server that records requests and plays back queued replies."""

    url: str = ""
    requests: List[Recorded] = field(default_factory=list)
    replies: List[Reply] = field(default_factory=list)
    routes: Dict[str, Reply] = field(default_factory=dict)  # always the same answer, by target
    lock: threading.Lock = field(default_factory=threading.Lock)

    def reply(self, status: int = 200, body: Any = None, headers: Optional[Dict[str, str]] = None) -> None:
        raw = b"" if body is None else body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.replies.append((status, headers or {}, raw))

    def error(self, status: int, code: str, message: str = "nope", **extra: Any) -> None:
        headers = extra.pop("headers", None)
        self.reply(status, {"error": dict(code=code, message=message, **extra)}, headers)

    def next_reply(self, target: str) -> Reply:
        with self.lock:
            if target in self.routes:
                return self.routes[target]
            if self.replies:
                return self.replies.pop(0)
        return (500, {}, b'{"error":{"code":"internal","message":"stub: no reply queued"}}')


@pytest.fixture()
def stub() -> Iterator[Stub]:
    state = Stub()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            with state.lock:
                state.requests.append(
                    Recorded(self.command, self.path, {k.lower(): v for k, v in self.headers.items()}, body)
                )
            status, headers, raw = state.next_reply(self.path)
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            if raw:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = do_PATCH = do_DELETE = _handle

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    thread.start()
    state.url = "http://127.0.0.1:%d" % server.server_address[1]
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class FakeSleep:
    """Records the requested delays instead of waiting."""

    def __init__(self) -> None:
        self.calls: List[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)

    async def aio(self, seconds: float) -> None:
        self.calls.append(seconds)


@pytest.fixture()
def sleep() -> FakeSleep:
    return FakeSleep()


def closed_port_url() -> str:
    """A URL on which nothing listens (connection refused)."""
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return "http://127.0.0.1:%d" % port
