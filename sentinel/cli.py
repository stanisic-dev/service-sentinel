"""sentinel run config.yaml [--dry-run] [--once] | sentinel status [config.yaml] [--url URL]"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
import time
import urllib.request
from collections.abc import Sequence

from .checks import Env
from .config import ConfigError, load_config
from .engine import Sentinel
from .notify import build_notifiers
from .status import StatusServer
from .store import StateNotWritable, StateStore


def _log(line: str) -> None:
    print(time.strftime("%H:%M:%S ") + line, file=sys.stderr, flush=True)


def _table(snap: dict) -> str:
    rows = [f"{'check':<20} {'type':<10} {'status':<10} detail"]
    for cid, c in snap["checks"].items():
        status = c["status"] + (" (paused)" if c.get("paused") else "")
        rows.append(f"{cid:<20} {c['type']:<10} {status:<10} {c['detail']}")
    return "\n".join(rows)


def cmd_run(args: argparse.Namespace, stop: threading.Event | None = None) -> int:
    cfg = load_config(args.config)
    env = Env()
    store = None
    path = cfg.state_path()
    if path is not None and not args.dry_run:
        store = StateStore(path)
        store.check_writable()
    notifiers = build_notifiers(cfg.notifiers, env.environ)
    eng = Sentinel(cfg, env, notifiers, dry_run=args.dry_run, store=store, log=_log)
    if args.dry_run:
        _log("dry-run: no notifications, no restarts, no state written")
    if args.once:
        eng.tick(force=True)
        snap = eng.snapshot()
        print(_table(snap))
        return 0 if snap["healthy"] else 1
    server = None
    if cfg.status_port is not None:
        server = StatusServer(eng.snapshot, cfg.status_host, cfg.status_port).start()
        _log(f"status on http://{cfg.status_host}:{server.port}/status")
    stop = stop or threading.Event()

    def _stop(signum: int, _frame: object) -> None:
        # SIGTERM is a requested stop, not a crash: save and exit 0
        _log(f"signal {signum}: stopping on request")
        stop.set()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
    try:
        eng.run_forever(stop)
    finally:
        eng.save()
        if server:
            server.stop()
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    if args.url:
        with urllib.request.urlopen(args.url, timeout=5) as r:
            snap = json.load(r)
    else:
        cfg = load_config(args.config or "sentinel.yaml")
        path = cfg.state_path()
        if path is None or not path.exists():
            print("no state yet (is sentinel running?)", file=sys.stderr)
            return 1
        eng = Sentinel(cfg, Env(), store=StateStore(path))
        snap = eng.snapshot()
    print(json.dumps(snap, indent=1) if args.json else _table(snap))
    return 0 if snap["healthy"] else 1


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="sentinel", description="Watch services, alert without flooding, restart within limits."
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run the checks")
    r.add_argument("config")
    r.add_argument("--dry-run", action="store_true", help="log what would be sent or restarted, do nothing")
    r.add_argument("--once", action="store_true", help="run every check once, print, exit 1 if anything is unhealthy")
    s = sub.add_parser("status", help="show check states")
    s.add_argument("config", nargs="?")
    s.add_argument("--url", help="query a running instance, e.g. http://127.0.0.1:8787/status")
    s.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    try:
        return cmd_run(args) if args.cmd == "run" else cmd_status(args)
    except (ConfigError, StateNotWritable, ValueError) as e:
        print(f"sentinel: {e}", file=sys.stderr)
        return 2
    except OSError as e:
        print(f"sentinel: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
