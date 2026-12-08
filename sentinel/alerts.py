"""Alert escalation: a stable dedup key per check and state, and a gap that grows with every alert in a streak."""

from __future__ import annotations

from dataclasses import dataclass, field

from .state import STATUSES

MINUTE = 60
HOUR = 3600
DEFAULT_SCHEDULE: tuple[float, ...] = (15 * MINUTE, HOUR, 4 * HOUR, 16 * HOUR)
DEFAULT_CAP: float = 24 * HOUR
DEFAULT_QUIET_RESET: float = 48 * HOUR


def dedup_key(check_id: str, status: str) -> str:
    """The cooldown key. It is only the check id and the state.

    Never put a counter, a timestamp or a measured value in here: every alert would get a new key, the
    cooldown would never match, and the back-off would silently stop working.
    """
    if status not in STATUSES:
        raise ValueError(f"unknown status {status!r}")
    if not check_id or ":" in check_id:
        raise ValueError(f"bad check id {check_id!r}")
    return f"{check_id}:{status}"


def gap_after(sent: int, schedule: tuple[float, ...] = DEFAULT_SCHEDULE, cap: float = DEFAULT_CAP) -> float:
    """Minimum seconds before the next alert, after `sent` alerts in the current streak."""
    if sent < 1:
        return 0.0
    gap = schedule[sent - 1] if sent - 1 < len(schedule) else cap
    return float(min(gap, cap))


@dataclass
class KeyState:
    streak: int = 0
    last_sent: float | None = None


@dataclass
class Decision:
    send: bool
    streak: int  # alerts sent in this streak, including this one when send is True
    next_allowed: float | None  # when a suppressed alert could go out


@dataclass
class Escalator:
    schedule: tuple[float, ...] = DEFAULT_SCHEDULE
    cap: float = DEFAULT_CAP
    quiet_reset: float = DEFAULT_QUIET_RESET
    keys: dict[str, KeyState] = field(default_factory=dict)

    def peek(self, key: str, now: float) -> Decision:
        ks = self.keys.get(key, KeyState())
        streak = ks.streak
        if ks.last_sent is not None and now - ks.last_sent >= self.quiet_reset:
            streak = 0
        if streak == 0 or ks.last_sent is None:
            return Decision(True, 1, None)
        nxt = ks.last_sent + gap_after(streak, self.schedule, self.cap)
        if now >= nxt:
            return Decision(True, streak + 1, None)
        return Decision(False, streak, nxt)

    def decide(self, key: str, now: float) -> Decision:
        """Decide and, if the alert may go out, record it."""
        d = self.peek(key, now)
        if d.send:
            self.keys[key] = KeyState(d.streak, now)
        return d

    def to_dict(self) -> dict:
        return {k: {"streak": v.streak, "last_sent": v.last_sent} for k, v in self.keys.items()}

    def load(self, d: dict) -> None:
        self.keys = {k: KeyState(int(v.get("streak", 0)), v.get("last_sent")) for k, v in d.items()}
