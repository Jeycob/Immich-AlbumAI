#!/usr/bin/env python3
"""HTTP health endpoint contract tests."""

from __future__ import annotations

import json
import os
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))

from albumai_service.health import HealthState, start_health_server  # noqa: E402


class HealthServerTests(unittest.TestCase):
    def _request(self, port: int, path: str) -> tuple[int, dict[str, object]]:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}{path}", timeout=2
        ) as response:
            return response.status, json.load(response)

    def test_loopback_health_is_available_with_ingress_restriction(self) -> None:
        state = HealthState()
        state.update(status="idle", running=True)
        with patch.dict(os.environ, {"ALBUMAI_INGRESS_ONLY": "1"}):
            server = start_health_server(state, 0)
        try:
            status, payload = self._request(server.server_port, "/healthz")
            self.assertEqual(status, 200)
            self.assertEqual(payload["status"], "idle")
        finally:
            server.shutdown()
            server.server_close()

    def test_unknown_route_returns_not_found(self) -> None:
        state = HealthState()
        with patch.dict(os.environ, {}, clear=True):
            server = start_health_server(state, 0)
        try:
            with self.assertRaises(urllib.error.HTTPError) as context:
                self._request(server.server_port, "/unknown")
            self.assertEqual(context.exception.code, 404)
        finally:
            server.shutdown()
            server.server_close()

    def test_fatal_state_returns_service_unavailable(self) -> None:
        state = HealthState()
        state.update(status="fatal", running=False, lastError="test")
        with patch.dict(os.environ, {}, clear=True):
            server = start_health_server(state, 0)
        try:
            with self.assertRaises(urllib.error.HTTPError) as context:
                self._request(server.server_port, "/status")
            self.assertEqual(context.exception.code, 503)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
