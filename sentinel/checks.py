"""Check types. Every piece of I/O comes from an Env, so tests can swap the clock, the network and the shell."""

from __future__ import annotations

import os
import socket
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

Runner = Callable[[list[str], float], tuple[int, str]]


def run_command(argv: list[str], timeout: float) -> tuple[int, str]:
    """Run without a shell. Returns (exit code, combined output); -1 on timeout or a missing binary."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return -1, f"timed out after {timeout:g}s"
    except OSError as e:
        return -1, str(e)
    return p.returncode, (p.stdout + p.stderr).strip()


def _mtime(path: str) -> float:
    return os.stat(path).st_mtime


@dataclass
class Env:
    clock: Callable[[], float] = time.time
    run: Runner = run_command
    urlopen: Callable[..., Any] = urllib.request.urlopen
    connect: Callable[..., Any] = socket.create_connection
    mtime: Callable[[str], float] = _mtime
    environ: dict[str, str] = field(default_factory=lambda: dict(os.environ))


@dataclass
class CheckResult:
    ok: bool
    detail: str = ""
    paused: bool = False  # a requested stop: hold the state, do not alert


def _http(c: dict, env: Env) -> CheckResult:
    req = urllib.request.Request(c["url"], method=c.get("method", "GET"), headers={"User-Agent": "service-sentinel"})
    try:
        with env.urlopen(req, timeout=c["timeout"]) as resp:
            status, body = resp.status, resp.read(65536)
    except urllib.error.HTTPError as e:
        status, body = e.code, (e.read() or b"")
    expect = c["expect_status"]
    if status not in expect:
        return CheckResult(False, f"HTTP {status}, expected {'/'.join(map(str, expect))}")
    needle = c.get("body_contains")
    if needle and needle not in body.decode("utf-8", "replace"):
        return CheckResult(False, f"HTTP {status}, body lacks {needle!r}")
    return CheckResult(True, f"HTTP {status}")


def _tcp(c: dict, env: Env) -> CheckResult:
    with env.connect((c["host"], c["port"]), timeout=c["timeout"]):
        pass
    return CheckResult(True, f"{c['host']}:{c['port']} open")


def _systemd(c: dict, env: Env) -> CheckResult:
    argv = ["systemctl"] + (["--user"] if c.get("user") else []) + ["is-active", c["unit"]]
    _code, out = env.run(argv, c["timeout"])
    state = (out.strip().splitlines() or ["unknown"])[-1].strip()
    if state == "active":
        return CheckResult(True, "active")
    if state in ("inactive", "deactivating") and not c.get("stopped_is_failure", False):
        # stopped on request (SIGTERM, systemctl stop): not a crash
        return CheckResult(False, f"{state} (stopped on request)", paused=True)
    if state in ("activating", "reloading"):
        return CheckResult(False, state, paused=True)
    return CheckResult(False, state)


def _file_fresh(c: dict, env: Env) -> CheckResult:
    try:
        age = env.clock() - env.mtime(c["path"])
    except FileNotFoundError:
        return CheckResult(False, "file missing")
    if age > c["max_age"]:
        return CheckResult(False, f"stale, {age / 60:.0f} min old (max {c['max_age'] / 60:.0f})")
    return CheckResult(True, f"{age / 60:.0f} min old")


def _command(c: dict, env: Env) -> CheckResult:
    code, out = env.run(list(c["command"]), c["timeout"])
    tail = out.splitlines()[-1][:200] if out else ""
    if code in c.get("ok_codes", (0,)):
        return CheckResult(True, f"exit {code}")
    return CheckResult(False, f"exit {code}" + (f": {tail}" if tail else ""))


CHECKS: dict[str, Callable[[dict, Env], CheckResult]] = {
    "http": _http,
    "tcp": _tcp,
    "systemd": _systemd,
    "file_fresh": _file_fresh,
    "command": _command,
}


def run_check(c: dict, env: Env) -> CheckResult:
    """Run one check config; any exception becomes a failed result with the reason."""
    try:
        return CHECKS[c["type"]](c, env)
    except Exception as e:  # a check must never take the watcher down
        reason = getattr(e, "reason", None) or e
        return CheckResult(False, f"{type(e).__name__}: {reason}")
