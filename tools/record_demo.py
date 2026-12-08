"""Record the demo timeline: the real engine against a scripted fake world, on a fake clock.

python tools/record_demo.py           # writes docs/timeline.json
python tools/record_demo.py --check   # CI: fails if docs/timeline.json is out of date
"""

from __future__ import annotations

import io
import json
import sys
import urllib.error
from pathlib import Path

from sentinel import Env, Sentinel, parse_config

T0 = 1_767_571_200  # 2026-01-05 00:00 UTC
H, M = 3600, 60
END = 32 * H
STEP = 30
OUT = Path(__file__).resolve().parent.parent / "docs" / "timeline.json"

CONFIG = {
    "state_file": None,
    "status_port": None,
    "checks": [
        {
            "id": "api",
            "type": "http",
            "url": "http://127.0.0.1:8080/health",
            "body_contains": "ok",
            "timeout": 5,
            "interval": "1m",
            "thresholds": {"degraded_after": 1, "failing_after": 3, "recover_after": 2},
            "restart": {"command": "systemctl restart api", "max": 2, "window": "1h", "cooldown": "10m"},
        },
        {"id": "db", "type": "tcp", "host": "127.0.0.1", "port": 5432, "interval": "30s"},
        {"id": "worker", "type": "systemd", "unit": "queue-worker.service", "interval": "1m", "restart": True},
        {
            "id": "export",
            "type": "file_fresh",
            "path": "/var/lib/app/export.csv",
            "max_age": "2h",
            "interval": "5m",
            "thresholds": {"failing_after": 2},
        },
        {
            "id": "disk",
            "type": "command",
            "command": "check-disk / 90",
            "interval": "5m",
            "thresholds": {"failing_after": 2},
        },
    ],
}


class World:
    """What is actually going on. Each check only sees it through the injected I/O."""

    def __init__(self) -> None:
        self.t = 0.0  # seconds since T0
        self.api_hung = False
        self.api_restarts = 0
        self.worker_crashed = False
        self.script = [(3 * H, "api_hang"), (3 * H + 40 * M, "api_hang"), (20 * H, "worker_crash")]

    def advance_to(self, t: float) -> None:
        self.t = t
        while self.script and self.script[0][0] <= t:
            _, what = self.script.pop(0)
            if what == "api_hang":
                self.api_hung = True
            else:
                self.worker_crashed = True

    def clock(self) -> float:
        return T0 + self.t

    # --- api over HTTP
    def urlopen(self, req, timeout):
        m = int(self.t // M)
        if self.api_hung:
            raise TimeoutError("timed out")
        flap_early = 30 <= m < 42 and m % 2 == 1
        flap_noon = 12 * 60 <= m < 12 * 60 + 40 and m % 5 < 3
        if flap_early or flap_noon:
            raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", {}, io.BytesIO(b"busy"))
        return _Resp(200, b"status: ok")

    # --- db over TCP
    def connect(self, addr, timeout):
        if 18 * H <= self.t < 18 * H + 30:
            raise ConnectionRefusedError(111, "Connection refused")
        return _Conn()

    # --- shell: systemctl, check-disk, restarts
    def run(self, argv, timeout):
        if argv[:2] == ["systemctl", "is-active"]:
            if 6 * H <= self.t < 6 * H + 30 * M:
                return 3, "inactive"  # stopped on request for maintenance
            return (3, "failed") if self.worker_crashed else (0, "active")
        if argv == ["systemctl", "restart", "api"]:
            self.api_restarts += 1
            if self.api_restarts != 1:  # the first restart does not help
                self.api_hung = False
            return 0, ""
        if argv == ["systemctl", "restart", "queue-worker.service"]:
            self.worker_crashed = False
            return 0, ""
        if argv[0] == "check-disk":
            full = 22 * H <= self.t < 23 * H
            return (1, "/ is 93% full") if full else (0, "/ is 71% full")
        return 127, "unknown command"

    # --- export file age: written every hour, the writer dies at 08:00 and is fixed at 30:00
    def mtime(self, path):
        hour = int(self.t // H)
        last = hour if (hour < 8 or hour >= 30) else 8
        return T0 + last * H


class _Resp:
    def __init__(self, status, body):
        self.status, self.body = status, body

    def read(self, n=-1):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Conn:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def record() -> dict:
    world = World()
    cfg = parse_config(CONFIG)
    env = Env(
        clock=world.clock, run=world.run, urlopen=world.urlopen, connect=world.connect, mtime=world.mtime, environ={}
    )
    eng = Sentinel(cfg, env, notifiers=[], max_events=100_000)
    lanes: dict[str, list[list]] = {c.id: [] for c in cfg.checks}
    t = 0
    while t <= END:
        world.advance_to(t)
        eng.tick()
        for cid, st in eng.states.items():
            state = "paused" if st.paused else st.status
            lane = lanes[cid]
            if lane and lane[-1][2] == state:
                lane[-1][1] = t
            else:
                if lane:
                    lane[-1][1] = t
                lane.append([t, t, state])
        t += STEP
    events = []
    for e in eng.events:
        e = dict(e)
        e["t"] = round(e["t"] - T0)
        if e.get("next_allowed") is not None:
            e["next_allowed"] = round(e["next_allowed"] - T0)
        e.pop("dry", None)
        events.append(e)
    checks = []
    for c in cfg.checks:
        p = c.params
        target = {
            "http": p.get("url"),
            "tcp": f"{p.get('host')}:{p.get('port')}",
            "systemd": p.get("unit"),
            "file_fresh": f"{p.get('path')} (max {p.get('max_age', 0) / 3600:g} h)",
            "command": " ".join(p.get("command", ())),
        }[p["type"]]
        checks.append(
            {
                "id": c.id,
                "type": p["type"],
                "target": target,
                "interval": c.interval,
                "restart": " ".join(c.restart.command) if c.restart else None,
            }
        )
    return {
        "start": T0,
        "end": END,
        "step": STEP,
        "schedule": list(cfg.alerts.schedule),
        "cap": cfg.alerts.cap,
        "checks": checks,
        "lanes": lanes,
        "events": events,
    }


def dump(data: dict) -> str:
    return json.dumps(data, separators=(",", ":"), sort_keys=True) + "\n"


def main(argv: list[str]) -> int:
    text = dump(record())
    if "--check" in argv:
        if not OUT.exists() or OUT.read_text(encoding="utf-8") != text:
            print("docs/timeline.json is out of date, run python tools/record_demo.py", file=sys.stderr)
            return 1
        print("docs ok")
        return 0
    OUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUT} ({len(text)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
