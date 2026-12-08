"""A tiny local JSON status endpoint: GET /status (all checks) and GET /healthz."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class StatusServer:
    def __init__(self, snapshot: Callable[[], dict], host: str = "127.0.0.1", port: int = 8787) -> None:
        snap = snapshot

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 (http.server API)
                path = self.path.split("?", 1)[0]
                if path in ("/", "/status"):
                    code, body = 200, snap()
                elif path == "/healthz":
                    s = snap()
                    code, body = (200 if s["healthy"] else 503), {"healthy": s["healthy"]}
                else:
                    code, body = 404, {"error": "not found"}
                data = json.dumps(body, indent=1).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args: object) -> None:
                pass

        self.httpd = ThreadingHTTPServer((host, port), Handler)
        self.thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self.httpd.server_address[1]

    def start(self) -> StatusServer:
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="sentinel-status", daemon=True)
        self.thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
