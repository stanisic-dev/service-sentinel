<!-- service-sentinel · README styled per stanisic-dev README-STYLE.md -->
<p align="center">
  <a href="https://stanisic-dev.github.io/service-sentinel/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/media/banner-dark.png">
      <source media="(prefers-color-scheme: light)" srcset="docs/media/banner-light.png">
      <img alt="service-sentinel — A watchdog that alerts smart and heals safely" src="docs/media/banner-dark.png" width="100%">
    </picture>
  </a>
</p>

<p align="center">
  <a href="https://github.com/stanisic-dev/service-sentinel/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/stanisic-dev/service-sentinel/actions/workflows/ci.yml/badge.svg"></a>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-2ea44f?style=flat-square"></a>
  <a href="https://github.com/stanisic-dev/service-sentinel/commits/main"><img alt="Version" src="https://img.shields.io/badge/version-0.1.0-ff8a3d?style=flat-square"></a>
  <a href="https://github.com/stanisic-dev/service-sentinel"><img alt="Python" src="https://img.shields.io/badge/Python-3.11%2B-3776ab?style=flat-square&logo=python&logoColor=white"></a>
  <a href="https://stanisic-dev.github.io/service-sentinel/"><img alt="Live demo" src="https://img.shields.io/badge/demo-live-ff5a1f?style=flat-square&logo=googlechrome&logoColor=white"></a>
</p>

# service-sentinel

**A watchdog that alerts smart and heals safely**

A small watchdog for a fleet of services. You describe checks in YAML: an HTTP endpoint, a TCP port, a systemd
unit, the age of a file, or any command. Each check walks a state machine (ok → degraded → failing → recovered →
ok), sends alerts on a back-off that grows with every repeat, keys its cooldown on nothing but the check and the
state, can restart what it watches within a limit, and shows everything on a local JSON endpoint. One dependency
(PyYAML), standard library for the rest, and every clock, socket and shell call can be swapped out in tests.

<p align="center">
  <a href="https://stanisic-dev.github.io/service-sentinel/"><img alt="Open the live demo" src="https://img.shields.io/badge/%E2%96%B6%20%20Live%20demo-stanisic--dev.github.io%2Fservice--sentinel-ff5a1f?style=for-the-badge"></a>
</p>

32 hours of a scripted incident replayed: an API
that flaps, hangs and gets restarted, a worker stopped for maintenance and later crashed, an export file that goes
stale, a disk that fills up. The timeline was recorded by running this engine against a fake world on a fake clock.

![demo](docs/demo.png)

## Background

OMNIX is the personal ops assistant I run my own infrastructure with. One of its jobs is to watch a few dozen
services, tell me when something breaks and fix what it safely can. The watching part grew the way these things
do: a loop, then a cooldown, then a restart, then a fix for every way the previous fix went wrong. Most of what is
in this repository is a lesson from a night when the watcher itself was the problem.

I pulled the core out because the lessons are general and the code was not: it was tied to my notifier, my unit
names and my state paths. This version keeps the behaviour, drops the coupling and has tests for each of the
failures below.

## What running it taught me

- **A dedup key must be stable.** My worst alert flood came from a cooldown key that contained a running counter.
  Every alert had a new key, so the cooldown never matched anything, and a few hundred identical messages went out
  in a day. Another one had a measured value in it with the same result. Here the key is `check:state` and nothing
  else; `dedup_key()` refuses anything that looks like more.
- **"Already sent" has to stick.** An alerter whose state file was owned by another user could not record that it
  had sent the daily summary, so it sent it again every ten minutes. The write failed quietly. sentinel checks that
  it can write its state before it starts and refuses to run otherwise. Writes are atomic (temp file, fsync,
  rename), and a corrupt file is moved aside instead of crashing the watcher.
- **Escalate the gap, not the volume.** A fixed cooldown is wrong at both ends: too long for the first repeat, too
  short on day two. Alerts for a key go out at once, then after 15 minutes, 1 hour, 4 hours, 16 hours, and every
  24 hours after that. The streak belongs to the key, not to one incident, so a flapping service does not start a
  fresh streak every five minutes. It resets only after 48 quiet hours.
- **A requested stop is not a crash.** A unit that was stopped on purpose (`systemctl stop`, SIGTERM during a
  deploy) used to page me as a failure. Here `inactive` pauses the check: it counts as neither a failure nor a
  success. Only `failed` counts. sentinel itself exits 0 on SIGTERM.
- **Send one "recovered", and only for something you alerted about.** A recovery message for an incident the
  person never heard about is noise. A suppressed incident recovers silently.
- **Restarts need a limit and a cool-down.** Without both you get a restart loop that hides the real error and
  hammers whatever the service depends on. Each restart action has a maximum per sliding window and a wait after
  every attempt. When the limit is reached it says so once and stops trying.
- **Dry-run first.** `--dry-run` runs every check and logs what it would send and restart, without sending,
  restarting or writing state. That is how a new config should meet production.

## How it works

```text
            every check, on its own interval
                         │
   run_check(params, env) ──► CheckResult(ok, detail, paused)
                         │
       CheckState.observe ── failures in a row ≥ degraded_after ─► degraded
                         │   failures in a row ≥ failing_after  ─► failing
                         │   successes in a row ≥ recover_after ─► recovered (once) ─► ok
                         │   paused (stopped on request)        ─► hold, count nothing
                         ▼
   entered failing ──► Escalator.decide("api:failing")
                         │   send now, or suppress until last_sent + gap(streak)
                         │   gap: 15 min, 1 h, 4 h, 16 h, then 24 h; streak resets after 48 h quiet
                         ├─► notifiers: stdout, webhook (JSON POST), Telegram
                         └─► RestartGuard: ≤ max per window, cool-down after each restart
   still failing ─────► repeat alert when the back-off allows, retry restart when the guard allows
   recovered ─────────► one "recovered" message, only if this incident was alerted
```

- `checks.py`: the five check types. All I/O goes through an `Env` (clock, command runner, `urlopen`, `connect`,
  file `mtime`), and any exception becomes a failed result with the reason, so a check cannot kill the loop.
- `state.py`: the state machine and its thresholds.
- `alerts.py`: `dedup_key()`, `gap_after()` and the `Escalator` that remembers the streak per key.
- `restart.py`: the sliding window and the cool-down.
- `engine.py`: the `Sentinel` that ties it together, keeps an event log, persists and builds the status snapshot.
- `status.py`: `GET /status` (every check), `GET /healthz` (200 or 503), on a local port.

## Quick start

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest -q                                          # 78 tests, 100 % line coverage
sentinel run examples/sentinel.yaml --once --dry-run   # one pass, print the table, exit 1 if anything is unhealthy
sentinel run examples/sentinel.yaml                # keep running; status on http://127.0.0.1:8787/status
sentinel status examples/sentinel.yaml             # read the persisted state
sentinel status --url http://127.0.0.1:8787/status --json
python tools/record_demo.py                        # re-record docs/timeline.json for the demo
```

A check, with a restart action:

```yaml
checks:
  - id: api
    type: http
    url: http://127.0.0.1:8080/health
    expect_status: 200
    body_contains: ok
    interval: 1m
    thresholds: {degraded_after: 1, failing_after: 3, recover_after: 2}
    restart: {command: systemctl restart api, max: 2, window: 1h, cooldown: 10m}
```

The other types are `tcp` (`host`, `port`), `systemd` (`unit`, optional `user`, `stopped_is_failure`, and
`restart: true` as a shorthand), `file_fresh` (`path`, `max_age`) and `command` (`command`, optional `ok_codes`).
Durations accept `30`, `45s`, `15m`, `4h`, `2d`. Commands run without a shell. The Telegram notifier reads the bot
token and chat id from environment variables (`SENTINEL_TELEGRAM_TOKEN`, `SENTINEL_TELEGRAM_CHAT` by default), and a
config that puts a token in the file is rejected. [`examples/sentinel.yaml`](examples/sentinel.yaml) shows every
option.

From Python, with a fake world:

```python
from sentinel import Env, Sentinel, parse_config

cfg = parse_config(
    {
        "state_file": None,
        "status_port": None,
        "checks": [{"id": "worker", "type": "systemd", "unit": "worker.service", "restart": True}],
    }
)
now = [1_800_000_000.0]
env = Env(clock=lambda: now[0], run=lambda argv, timeout: (3, "failed"), environ={})
engine = Sentinel(cfg, env, notifiers=[], dry_run=True)
for _ in range(5):
    for event in engine.tick():
        print(event["type"], event.get("to") or event.get("key") or " ".join(event.get("command", [])))
    now[0] += 60
```

## Architecture

```mermaid
flowchart LR
  CFG["sentinel.yaml"] --> EN["engine.py"]
  EN --> CH["checks.py<br/>HTTP · TCP · systemd · file age · command"]
  CH --> SM["state.py<br/>state machine per check"]
  SM --> AL["alerts.py<br/>back-off · stable dedup keys"]
  AL --> NO["notify.py"]
  SM --> RS["restart.py<br/>guarded restarts"]
  SM --> STO["store.py / status.py"]
```


## Tech stack

- Python 3.11+, PyYAML
- systemd integration (unit checks and guarded restarts)
- pytest + pytest-cov + ruff
- GitHub Actions, GitHub Pages replay demo


## Project structure

```text
examples/sentinel.yaml
pyproject.toml
sentinel/__init__.py
sentinel/alerts.py
sentinel/checks.py
sentinel/cli.py
sentinel/config.py
sentinel/engine.py
sentinel/notify.py
sentinel/restart.py
sentinel/state.py
sentinel/status.py
sentinel/store.py
tests/conftest.py
tests/test_checks_config.py
tests/test_cli.py
tests/test_engine.py
tests/test_state_alerts.py
tools/record_demo.py
docs/            the browser demo, served by GitHub Pages
```


## Testing

78 pytest tests for every check type, the state machine, alert back-off and dedup, guarded restarts and the CLI.

```bash
pytest
```

## Limits

- One process, one thread for the checks. A slow check delays the others by up to its timeout; keep timeouts
  short or run several instances.
- The state file is for one instance. Two sentinels on the same file will overwrite each other.
- Alert back-off is per key, so `api:failing` and `api:degraded` cool down independently. With `alert_on:
  degraded` a service that degrades and then fails sends both.
- `systemd` checks call `systemctl is-active`; other init systems need a `command` check.
- The status endpoint has no authentication. It binds to 127.0.0.1 by default; keep it there.

## Contributing

Issues and pull requests are welcome. Please keep changes small and run the tests before opening a PR; a bug report with a failing input is the most useful thing you can send me.

## License

MIT

---

<p align="center">
  <a href="https://github.com/stanisic-dev"><img alt="stanisic-dev" src="docs/media/banner-mark.svg" width="28" height="28"></a><br>
  <sub>Part of the <a href="https://github.com/stanisic-dev"><b>stanisic-dev</b></a> portfolio · built by Stanišić in Belgrade · <a href="mailto:stanisic.dev@gmail.com">stanisic.dev@gmail.com</a></sub>
</p>
