"""Shared base HTTP request handler for local browser-only servers."""

from __future__ import annotations

import json
import sqlite3
from functools import wraps
from http.server import BaseHTTPRequestHandler
from typing import Any

from sqlalchemy.exc import OperationalError as SAOperationalError

DB_BUSY_ERROR = "Database busy; please retry"
_DISCONNECT_ERRORS = (BrokenPipeError, ConnectionResetError)


def is_sqlite_busy_error(exc: BaseException) -> bool:
    """Return True when *exc* is a transient SQLite lock/busy OperationalError."""
    if not isinstance(exc, (SAOperationalError, sqlite3.OperationalError)):
        return False
    messages = [str(exc).lower()]
    orig = getattr(exc, "orig", None)
    if orig is not None:
        messages.append(str(orig).lower())
    return any("locked" in msg or "busy" in msg for msg in messages)


def _wrap_db_busy(method):
    @wraps(method)
    def wrapped(self: LocalHTTPHandler, *args: Any, **kwargs: Any):
        try:
            return method(self, *args, **kwargs)
        except (SAOperationalError, sqlite3.OperationalError) as exc:
            if is_sqlite_busy_error(exc):
                self.send_db_busy()
                return None
            raise

    wrapped._local_http_wrapped = True
    return wrapped


class LocalHTTPHandler(BaseHTTPRequestHandler):
    """Base handler enforcing localhost host/origin checks, timeouts, and safe writes."""

    timeout: float | None = 30

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for name in ("do_GET", "do_POST", "do_PUT", "do_DELETE", "do_PATCH"):
            method = cls.__dict__.get(name)
            if method is not None and not getattr(method, "_local_http_wrapped", False):
                setattr(cls, name, _wrap_db_busy(method))

    def setup(self) -> None:
        super().setup()
        if self.timeout is not None:
            connection = getattr(self, "connection", None)
            settimeout = getattr(connection, "settimeout", None)
            if callable(settimeout):
                settimeout(self.timeout)

    def allowed_hosts(self) -> tuple[str, str]:
        port = self.server.server_port
        return (f"127.0.0.1:{port}", f"localhost:{port}")

    def allowed_origins(self) -> tuple[str, str]:
        port = self.server.server_port
        return (f"http://127.0.0.1:{port}", f"http://localhost:{port}")

    def is_local_host(self) -> bool:
        return self.headers.get("Host") in self.allowed_hosts()

    def is_local_origin(self) -> bool:
        origin = self.headers.get("Origin")
        return origin is None or origin in self.allowed_origins()

    def is_local_request(self, *, write: bool = False) -> bool:
        if not self.is_local_host():
            return False
        if write and not self.is_local_origin():
            return False
        return True

    def end_headers(self) -> None:
        headers_buffer = getattr(self, "_headers_buffer", None)
        if isinstance(headers_buffer, list) and not any(
            line.lower().startswith(b"x-content-type-options:") for line in headers_buffer
        ):
            self.send_header("X-Content-Type-Options", "nosniff")
        try:
            super().end_headers()
        except _DISCONNECT_ERRORS:
            pass

    def flush_headers(self) -> None:
        try:
            super().flush_headers()
        except _DISCONNECT_ERRORS:
            pass

    def safe_write(self, body: bytes) -> bool:
        """Write response bytes, suppressing expected client disconnect errors."""
        try:
            self.wfile.write(body)
            return True
        except _DISCONNECT_ERRORS:
            return False

    def send_bytes(self, status: int, body: bytes, content_type: str = "application/octet-stream") -> bool:
        if ";" not in content_type and (
            content_type.startswith("text/") or content_type == "application/json"
        ):
            header_type = f"{content_type}; charset=utf-8"
        else:
            header_type = content_type
        self.send_response(status)
        self.send_header("Content-Type", header_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        return self.safe_write(body)

    def send_text(self, status: int, text: str, content_type: str = "text/plain") -> bool:
        return self.send_bytes(status, text.encode("utf-8"), content_type)

    def send_json(self, status: int, payload: Any) -> bool:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return self.send_bytes(status, body, "application/json")

    def reply(self, status: int, payload: Any, content_type: str = "application/json") -> bool:
        if isinstance(payload, bytes):
            return self.send_bytes(status, payload, content_type)
        return self.send_json(status, payload)

    def send_db_busy(self) -> bool:
        return self.send_json(503, {"error": DB_BUSY_ERROR})

    def read_json(self, max_bytes: int = 100_000) -> tuple[Any, tuple[int, str] | None]:
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            return None, (415, "JSON required")
        try:
            size = int(self.headers.get("Content-Length", ""))
            if not 0 < size <= max_bytes:
                raise ValueError
            data = json.loads(self.rfile.read(size))
        except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
            return None, (400, "Invalid request")
        return data, None
