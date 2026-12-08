"""The engine: run due checks, move states, decide alerts, guard restarts, persist."""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable
from typing import Any

from .alerts import Escalator, dedup_key, gap_after
from .checks import Env, run_check
from .config import CheckSpec, Config
from .notify import Alert, Notifier
from .restart import RestartGuard
from .state import DEGRADED, FAILING, OK, RECOVERED, CheckState
from .store import StateStore

STATE_VERSION = 1


def _human(seconds: float) -> str:
    return f"{seconds / 3600:g} h" if seconds >= 3600 else f"{seconds / 60:g} min"


class Sentinel:
    def __init__(
        self,
        config: Config,
        env: Env | None = None,
        notifiers: list[Notifier] | None = None,
        *,
        dry_run: bool = False,
        store: StateStore | None = None,
        log: Callable[[str], None] | None = None,
        max_events: int = 1000,
    ) -> None:
        self.config = config
        self.env = env or Env()
        self.notifiers = list(notifiers or [])
        self.dry_run = dry_run
        self.store = store
        self.log = log or (lambda _s: None)
        self.specs = {c.id: c for c in config.checks}
        self.states = {c.id: CheckState() for c in config.checks}
        self.next_due = {c.id: 0.0 for c in config.checks}
        self.guards = {c.id: RestartGuard(c.restart) for c in config.checks if c.restart}
        self._limit_logged: dict[str, bool] = {c.id: False for c in config.checks}
        a = config.alerts
        self.escalator = Escalator(a.schedule, a.cap, a.quiet_reset)
        self.events: deque[dict] = deque(maxlen=max_events)
        self.lock = threading.RLock()
        self._tick_events: list[dict] = []
        if store is not None:
            self._load(store.load())

    # ---------------------------------------------------------------- persistence
    def _load(self, data: dict) -> None:
        for cid, d in (data.get("checks") or {}).items():
            if cid in self.states:
                self.states[cid] = CheckState.from_dict(d)
        self.escalator.load(data.get("alerts") or {})
        for cid, hist in (data.get("restarts") or {}).items():
            if cid in self.guards:
                self.guards[cid].history = [float(t) for t in hist]

    def state_dict(self) -> dict:
        return {
            "version": STATE_VERSION,
            "checks": {cid: s.to_dict() for cid, s in self.states.items()},
            "alerts": self.escalator.to_dict(),
            "restarts": {cid: list(g.history) for cid, g in self.guards.items()},
        }

    def save(self) -> None:
        if self.store is not None and not self.dry_run:
            self.store.save(self.state_dict())

    # ---------------------------------------------------------------- events
    def _event(self, now: float, check: str, etype: str, **data: Any) -> dict:
        ev = {"t": now, "check": check, "type": etype, **data}
        self.events.append(ev)
        self._tick_events.append(ev)
        return ev

    # ---------------------------------------------------------------- main loop
    def tick(self, now: float | None = None, *, force: bool = False) -> list[dict]:
        """Run every check that is due (or all of them with force). Returns the events of this tick."""
        with self.lock:
            now = self.env.clock() if now is None else now
            self._tick_events = []
            ran = False
            for spec in self.config.checks:
                if force or now >= self.next_due[spec.id]:
                    self._run(spec, now)
                    self.next_due[spec.id] = now + spec.interval
                    ran = True
            if ran:
                self.save()
            return self._tick_events

    def run_forever(self, stop: threading.Event, max_wait: float = 1.0) -> None:
        while not stop.is_set():
            self.tick()
            wait = min(self.next_due.values()) - self.env.clock()
            stop.wait(min(max(wait, 0.05), max_wait))

    def _run(self, spec: CheckSpec, now: float) -> None:
        st = self.states[spec.id]
        res = run_check(spec.params, self.env)
        was_paused = st.paused
        old = st.status
        new = st.observe(res.ok, now, spec.thresholds, paused=res.paused, detail=res.detail)
        if res.paused:
            if not was_paused:
                self._event(now, spec.id, "paused", detail=res.detail)
                self.log(f"{spec.id}: paused ({res.detail}), not counted as a failure")
            return
        if was_paused:
            self._event(now, spec.id, "resumed", detail=res.detail)
        if new is not None:
            self._event(now, spec.id, "transition", frm=old, to=new, detail=res.detail)
            self.log(f"{spec.id}: {old} -> {new} ({res.detail})")
            if new == FAILING or (new == DEGRADED and spec.alert_on == "degraded"):
                self._alert(spec, st, new, "alert", now)
            elif new == RECOVERED and st.incident_alerted:
                self._send(
                    spec.id,
                    Alert(spec.id, RECOVERED, dedup_key(spec.id, RECOVERED), "recovered", 1, now, res.detail),
                    now,
                )
            if new in (OK, RECOVERED):
                self._limit_logged[spec.id] = False
            if new == FAILING:
                self._restart(spec, now)
        elif st.status == FAILING:
            key = dedup_key(spec.id, FAILING)
            if st.incident_alerted and self.escalator.peek(key, now).send:
                self._alert(spec, st, FAILING, "repeat", now)
            self._restart(spec, now)

    def _alert(self, spec: CheckSpec, st: CheckState, status: str, kind: str, now: float) -> None:
        key = dedup_key(spec.id, status)
        d = self.escalator.decide(key, now)
        if d.send:
            st.incident_alerted = True
            gap = gap_after(d.streak, self.escalator.schedule, self.escalator.cap)
            note = f"alert {d.streak} in this streak, next one no sooner than {_human(gap)}"
            self._send(spec.id, Alert(spec.id, status, key, kind, d.streak, now, st.detail, note), now)
        else:
            self._event(now, spec.id, "suppressed", key=key, streak=d.streak, next_allowed=d.next_allowed)
            self.log(f"{spec.id}: alert {key} suppressed until {d.next_allowed:.0f}")

    def _send(self, check: str, alert: Alert, now: float) -> None:
        self._event(
            now,
            check,
            "alert",
            key=alert.key,
            kind=alert.kind,
            streak=alert.streak,
            text=alert.text(),
            dry=self.dry_run,
        )
        if self.dry_run:
            self.log(f"dry-run: would send {alert.key} ({alert.kind}) to {len(self.notifiers)} notifier(s)")
            return
        for n in self.notifiers:
            try:
                n.send(alert)
            except Exception as e:  # one broken notifier must not stop the others
                self._event(now, check, "notify_error", notifier=n.name, error=f"{type(e).__name__}: {e}")
                self.log(f"{check}: notifier {n.name} failed: {e}")

    def _restart(self, spec: CheckSpec, now: float) -> None:
        guard = self.guards.get(spec.id)
        if guard is None:
            return
        ok, why = guard.allowed(now)
        if not ok:
            if why.startswith("limit") and not self._limit_logged[spec.id]:
                self._limit_logged[spec.id] = True
                self._event(now, spec.id, "restart_blocked", reason=why)
                self.log(f"{spec.id}: restart blocked, {why}")
            return
        guard.record(now)
        cmd = list(guard.cfg.command)
        if self.dry_run:
            self._event(now, spec.id, "restart", command=cmd, dry=True)
            self.log(f"dry-run: would run {' '.join(cmd)}")
            return
        code, out = self.env.run(cmd, guard.cfg.timeout)
        self._event(now, spec.id, "restart", command=cmd, dry=False, code=code, output=out[-300:])
        self.log(f"{spec.id}: restart {' '.join(cmd)} -> exit {code}")

    # ---------------------------------------------------------------- status
    def snapshot(self) -> dict:
        with self.lock:
            checks = {}
            for cid, st in self.states.items():
                spec = self.specs[cid]
                g = self.guards.get(cid)
                checks[cid] = {
                    "type": spec.params["type"],
                    "status": st.status,
                    "paused": st.paused,
                    "detail": st.detail,
                    "failures": st.failures,
                    "successes": st.successes,
                    "since": st.since,
                    "last_run": st.last_run,
                    "next_due": self.next_due[cid] or None,
                    "interval": spec.interval,
                    "restarts_in_window": len(g.history) if g else None,
                }
            return {
                "time": self.env.clock(),
                "dry_run": self.dry_run,
                "healthy": all(s.status in (OK, RECOVERED) for s in self.states.values()),
                "checks": checks,
                "alert_keys": self.escalator.to_dict(),
                "events": list(self.events)[-50:],
            }
