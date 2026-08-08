from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class HealthState:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._value: dict[str, Any] = {
            "status": "starting",
            "running": True,
            "lastError": None,
        }

    def update(self, **values: Any) -> None:
        with self._lock:
            self._value.update(values)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._value)


def start_health_server(state: HealthState, port: int) -> ThreadingHTTPServer:
    ingress_only = os.environ.get("ALBUMAI_INGRESS_ONLY") == "1"
    trusted_ingress_clients = {"127.0.0.1", "172.30.32.2"}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            if ingress_only and self.client_address[0] not in trusted_ingress_clients:
                self.send_error(403)
                return
            if self.path not in {"/healthz", "/status"}:
                self.send_error(404)
                return
            payload = state.snapshot()
            healthy = bool(payload.get("running")) and payload.get("status") != "fatal"
            body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
            self.send_response(200 if healthy else 503)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server
