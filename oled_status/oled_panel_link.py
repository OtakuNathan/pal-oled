"""Request transport for the panel sidecar: a local Unix socket or a LAN peer.

The sidecar keeps its one-request/one-reply framing. Only the bearer changes:
a Unix socket when the panel is on the same host, a WebSocket when the panel
lives on another machine (the Pi keeps the hardware, Pal keeps the runtime).

Configuration lives in ``<data-dir>/remote.json``::

    {"url": "ws://100.107.238.75:8770", "token": "<shared secret>"}

Absent file means local mode and nothing changes.
"""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

REMOTE_CONFIG = "remote.json"

# A LAN panel round-trip is a handful of milliseconds; these bounds only stop a
# wedged peer from stalling a turn. They are deliberately not generous: the
# caller surfaces the error and the next event retries.
CONNECT_TIMEOUT = 3.0
REQUEST_TIMEOUT = 2.0

try:
    from pal.foundation.diagnostics import exception_reason as _exception_reason
except ImportError:  # standalone sidecar on a panel host without Pal runtime
    def _exception_reason(exc: BaseException) -> str:
        return f"{type(exc).__name__}: {exc}"


@dataclass(frozen=True)
class UnixEndpoint:
    """The sidecar on this host, reached over its private socket."""

    path: Path

    def request(self, payload: dict[str, Any], *, timeout: float = REQUEST_TIMEOUT) -> str:
        import socket

        if not self.path.exists():
            return f"ERR: sidecar not running ({self.path})"
        conn = None
        try:
            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            conn.settimeout(timeout)
            conn.connect(str(self.path))
            conn.sendall(json.dumps(payload).encode())
            return conn.recv(8192).decode("utf-8", "replace").strip()
        except Exception as exc:  # surfaced verbatim to the caller
            return "ERR: " + _exception_reason(exc)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def alive(self, *, timeout: float = 1.0) -> bool:
        return self.request({"kind": "snapshot"}, timeout=timeout).startswith("{")


@dataclass(frozen=True)
class WebSocketEndpoint:
    """The sidecar on another machine, reached over an authenticated WebSocket."""

    url: str
    token: str = ""

    def request(self, payload: dict[str, Any], *, timeout: float = REQUEST_TIMEOUT) -> str:
        try:
            from websockets.sync.client import connect
        except Exception as exc:
            return f"ERR: websockets unavailable: {type(exc).__name__}: {exc}"
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else None
        try:
            with connect(
                self.url,
                additional_headers=headers,
                open_timeout=min(timeout, CONNECT_TIMEOUT),
                close_timeout=1.0,
                max_size=None,
            ) as connection:
                connection.send(json.dumps(payload))
                return str(connection.recv(timeout=timeout)).strip()
        except Exception as exc:
            return "ERR: " + _exception_reason(exc)

    def alive(self, *, timeout: float = 1.0) -> bool:
        return self.request({"kind": "snapshot"}, timeout=timeout).startswith("{")


Endpoint = UnixEndpoint | WebSocketEndpoint


def load_remote(data_dir: Path) -> WebSocketEndpoint | None:
    """Return the configured LAN peer, or None when the panel is local."""

    path = Path(data_dir) / REMOTE_CONFIG
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    url = str(raw.get("url") or "").strip()
    if not url.startswith(("ws://", "wss://")):
        return None
    return WebSocketEndpoint(url=url, token=str(raw.get("token") or ""))


def serve_websocket(
    handler: Callable[[str], str],
    *,
    host: str,
    port: int,
    token: str = "",
) -> Any:
    """Serve ``handler`` on a background thread and return the server handle.

    One message in, one reply out, same as the Unix socket: the sidecar's
    payload handling is unchanged. ``max_size=None`` because a weather snapshot
    is small but a status push with long tool names is not bounded by us.
    """

    from websockets.sync.server import serve

    def connection_handler(connection: Any) -> None:
        if token:
            presented = connection.request.headers.get("Authorization", "")
            if presented != f"Bearer {token}":
                connection.close(1008, "unauthorized")
                return
        for message in connection:
            connection.send(handler(str(message)))

    server = serve(connection_handler, host, port, max_size=None)
    thread = threading.Thread(
        target=server.serve_forever, name="sidecar-ws", daemon=True
    )
    thread.start()
    return server


def parse_listen(value: str) -> tuple[str, int] | None:
    """Parse ``host:port`` from the sidecar command line."""

    text = str(value or "").strip()
    if not text:
        return None
    host, _, port = text.rpartition(":")
    if not host or not port.isdigit():
        return None
    return host, int(port)
