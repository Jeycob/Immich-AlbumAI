#!/usr/bin/env python3
"""Regression tests for atomic controller-value persistence."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))

from albumai_service.controller_state import ControllerState  # noqa: E402


class ControllerValueTests(unittest.TestCase):
    def test_set_values_rolls_back_every_key_when_one_value_is_invalid(self) -> None:
        with tempfile.TemporaryDirectory(prefix="albumai-controller-state-") as root:
            with ControllerState(Path(root) / "state.sqlite3") as state:
                state.set_values("server-a", {"first": "old", "second": "old"})

                with self.assertRaises(sqlite3.IntegrityError):
                    state.set_values(
                        "server-a",
                        {"first": "new", "invalid": None},  # type: ignore[dict-item]
                    )

                self.assertEqual(state.get_value("server-a", "first"), "old")
                self.assertEqual(state.get_value("server-a", "second"), "old")
                self.assertIsNone(state.get_value("server-a", "invalid"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
