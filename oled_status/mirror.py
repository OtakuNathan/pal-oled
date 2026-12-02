"""Browser mirror of the OLED status panel.

The sidecar already renders one 1-bit bitmap per repaint and pushes it to the
physical panel. This module exposes that same bitmap over HTTP so a remote
window can show exactly what the board shows — no re-implementation of the
layout, no second rendering path that could drift from the panel.

Read-only by construction: nothing here writes panel state, owns the SPI bus or
changes the sidecar's frame cadence. If the mirror dies, the panel keeps working.

Endpoints:
    GET /            small dark page, image scaled 4x nearest-neighbour
    GET /frame.png   current panel bitmap (1-bit PNG, 128x64)
    GET /status.json  sidecar snapshot (status fields, weather, last error)

The page renders a "stale" badge when frames stop arriving, so a broken network
never impersonates a dead Pal.
"""

from __future__ import annotations

import io
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

try:  # Pillow is already a sidecar dependency; keep the import failure readable.
    from PIL import Image  # noqa: F401
except Exception:  # pragma: no cover - only hit on a broken install
    Image = None  # type: ignore[assignment]


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Pal status board</title>
<style>
  :root { color-scheme: dark; }
  html, body {
    margin: 0; height: 100%; background: #0a0a0a; overflow: hidden;
    font: 12px/1.4 -apple-system, "DejaVu Sans", sans-serif; color: #7a7a7a;
  }
  body { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 6px; }
  img {
    width: 512px; height: 256px; image-rendering: pixelated;
    border: 1px solid #1e1e1e; border-radius: 4px; background: #000;
  }
  #meta { display: flex; gap: 10px; align-items: center; font-variant-numeric: tabular-nums; }
  #stale { color: #d0803a; display: none; }
  #stale.on { display: inline; }
  #dot { width: 6px; height: 6px; border-radius: 50%; background: #2f7a3f; }
  #dot.stale { background: #d0803a; }
</style>
</head>
<body>
  <img id="frame" alt="Pal OLED panel">
  <div id="meta"><span id="dot"></span><span id="age">fresh</span><span id="stale">STALE</span></div>
<script>
(function () {
  var img = document.getElementById('frame');
  var dot = document.getElementById('dot');
  var age = document.getElementById('age');
  var stale = document.getElementById('stale');
  var lastOk = 0;
  var bust = 0;
  function markOk() { lastOk = Date.now(); dot.classList.remove('stale'); stale.classList.remove('on'); }
  function tick() {
    bust += 1;
    var probe = new Image();
    probe.onload = function () { img.src = probe.src; markOk(); };
    probe.src = '/frame.png?n=' + bust;
  }
  function clock() {
    if (!lastOk) { age.textContent = 'waiting'; return; }
    var secs = (Date.now() - lastOk) / 1000;
    age.textContent = secs.toFixed(0) + 's';
    if (secs > 6) { dot.classList.add('stale'); stale.classList.add('on'); }
  }
  tick();
  setInterval(tick, 1000);
  setInterval(clock, 500);
})();
</script>
</body>
</html>
"""


class _Handler(BaseHTTPRequestHandler):
    server_version = "pal-oled-mirror"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # keep the sidecar log clean
        return

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        mirror: StatusMirror = self.server.mirror  # type: ignore[attr-defined]
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            mirror.serve_page(self)
        elif path == "/frame.png":
            mirror.serve_frame(self)
        elif path == "/status.png":
            mirror.serve_frame(self, screen="status")
        elif path == "/status.json":
            mirror.serve_status(self)
        else:
            self.send_error(404, "not found")


class StatusMirror:
    """Threaded HTTP view of the panel bitmap owned by the sidecar."""

    def __init__(self, board: Any, *, host: str = "0.0.0.0", port: int = 8768) -> None:
        self._board = board
        self._host = host
        self._port = int(port)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._frames: dict[str, tuple[bytes, float]] = {}
        self._frame_error = ""

    # ---- lifecycle ----------------------------------------------------
    def start(self) -> None:
        if self._port <= 0:
            return
        server = ThreadingHTTPServer((self._host, self._port), _Handler)
        server.daemon_threads = True
        server.mirror = self  # type: ignore[attr-defined]
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, name="oled-mirror", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass

    # ---- payloads -----------------------------------------------------
    def _encode_frame(self, screen: str = "current") -> bytes:
        """PNG of the panel bitmap, re-encoded at most twice a second per screen.

        ``screen="status"`` asks for the status board alone, whatever the panel
        is currently rotating to; a remote viewer with its own clock wants that.
        """
        now = time.monotonic()
        with self._lock:
            cached = self._frames.get(screen)
            if cached and now - cached[1] < 0.5:
                return cached[0]
        if Image is None:
            raise RuntimeError("Pillow is unavailable in the sidecar environment")
        if screen == "status":
            image = self._board.status_image()
        else:
            image = self._board.current_image()
        buffer = io.BytesIO()
        image.convert("L").save(buffer, format="PNG", optimize=False)
        payload = buffer.getvalue()
        with self._lock:
            self._frames[screen] = (payload, now)
            self._frame_error = ""
        return payload

    def serve_page(self, handler: _Handler) -> None:
        body = PAGE.encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(body)

    def serve_frame(self, handler: _Handler, *, screen: str = "current") -> None:
        try:
            payload = self._encode_frame(screen)
        except Exception as exc:
            # Serve the last good frame rather than an error page: the browser's
            # own stale badge is what tells Nathan the feed stopped.
            with self._lock:
                cached = self._frames.get(screen) or self._frames.get("current")
                payload = cached[0] if cached else b""
                self._frame_error = f"{type(exc).__name__}: {exc}"
            if not payload:
                handler.send_error(503, "no frame rendered yet")
                return
        handler.send_response(200)
        handler.send_header("Content-Type", "image/png")
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(payload)

    def serve_status(self, handler: _Handler) -> None:
        try:
            snapshot = self._board.snapshot()
        except Exception as exc:
            snapshot = {"error": f"{type(exc).__name__}: {exc}"}
        with self._lock:
            if self._frame_error:
                snapshot["mirror_error"] = self._frame_error
        body = json.dumps(snapshot, ensure_ascii=False).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(body)
