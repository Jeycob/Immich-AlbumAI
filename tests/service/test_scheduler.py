from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from albumai_service.scheduler import DebounceWindow  # noqa: E402


class DebounceWindowTests(unittest.TestCase):
    def test_trailing_edge_moves_but_maximum_delay_prevents_starvation(self) -> None:
        start = datetime(2030, 1, 1, tzinfo=timezone.utc)
        window = DebounceWindow()
        window.trigger(start)
        window.trigger(start + timedelta(minutes=50))

        self.assertFalse(window.due(start + timedelta(minutes=59), 600, 3600))
        self.assertTrue(window.due(start + timedelta(minutes=60), 600, 3600))

    def test_clear_resets_pending_work(self) -> None:
        window = DebounceWindow()
        window.trigger(datetime(2030, 1, 1, tzinfo=timezone.utc))
        window.clear()
        self.assertFalse(window.pending)


if __name__ == "__main__":
    unittest.main(verbosity=2)
