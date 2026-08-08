from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


@dataclass
class DebounceWindow:
    first_change: datetime | None = None
    last_change: datetime | None = None

    @property
    def pending(self) -> bool:
        return self.first_change is not None and self.last_change is not None

    def trigger(self, when: datetime) -> None:
        when = when.astimezone(timezone.utc)
        if self.first_change is None:
            self.first_change = when
        self.last_change = when

    def due(
        self, when: datetime, quiet_seconds: int, maximum_delay_seconds: int
    ) -> bool:
        if not self.pending:
            return False
        when = when.astimezone(timezone.utc)
        quiet_deadline = self.last_change + timedelta(seconds=quiet_seconds)
        maximum_deadline = self.first_change + timedelta(seconds=maximum_delay_seconds)
        return when >= min(quiet_deadline, maximum_deadline)

    def clear(self) -> None:
        self.first_change = None
        self.last_change = None
