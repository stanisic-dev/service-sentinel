"""The per-check state machine: ok -> degraded -> failing -> recovered -> ok."""

from __future__ import annotations

from dataclasses import asdict, dataclass

OK = "ok"
DEGRADED = "degraded"
FAILING = "failing"
RECOVERED = "recovered"
STATUSES = (OK, DEGRADED, FAILING, RECOVERED)


@dataclass(frozen=True)
class Thresholds:
    """How many results in a row move a check between states."""

    degraded_after: int = 1  # failures in a row -> degraded
    failing_after: int = 3  # failures in a row -> failing
    recover_after: int = 2  # successes in a row while degraded/failing -> recovered

    def __post_init__(self) -> None:
        if self.degraded_after < 1 or self.recover_after < 1:
            raise ValueError("degraded_after and recover_after must be at least 1")
        if self.failing_after < self.degraded_after:
            raise ValueError("failing_after must be >= degraded_after")


@dataclass
class CheckState:
    status: str = OK
    failures: int = 0  # consecutive failures
    successes: int = 0  # consecutive successes
    since: float | None = None  # when the current status started
    last_run: float | None = None
    detail: str = ""
    paused: bool = False  # the last result was a requested stop, not a verdict
    incident_alerted: bool = False  # an alert went out for the current incident
    worst: str = OK  # worst status reached in the current incident

    def observe(self, ok: bool, now: float, th: Thresholds, *, paused: bool = False, detail: str = "") -> str | None:
        """Feed one result. Returns the new status when it changed, otherwise None.

        A paused result (a service stopped on request) neither counts as a failure nor as a success.
        """
        self.last_run = now
        self.detail = detail
        self.paused = paused
        if paused:
            return None
        old = self.status
        if ok:
            self.failures = 0
            self.successes += 1
            if old in (DEGRADED, FAILING) and self.successes >= th.recover_after:
                new = RECOVERED
            elif old == RECOVERED:
                new = OK
            else:
                new = old
        else:
            self.successes = 0
            self.failures += 1
            if old == FAILING or self.failures >= th.failing_after:
                new = FAILING
            elif self.failures >= th.degraded_after:
                new = DEGRADED
            else:
                new = OK if old == RECOVERED else old
        if new == old:
            return None
        self.status = new
        self.since = now
        if old == RECOVERED:  # a new incident starts before the old one settled
            self.incident_alerted = False
            self.worst = OK
        if new == FAILING or (new == DEGRADED and self.worst == OK):
            self.worst = new
        if new == OK:
            self.incident_alerted = False
            self.worst = OK
        return new

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> CheckState:
        fields = cls.__dataclass_fields__
        s = cls(**{k: v for k, v in d.items() if k in fields})
        if s.status not in STATUSES:
            s.status = OK
        return s
