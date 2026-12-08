"""YAML config: checks, alert schedule, notifiers. Secrets never live here; they come from the environment."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .alerts import DEFAULT_CAP, DEFAULT_QUIET_RESET, DEFAULT_SCHEDULE
from .restart import RestartConfig
from .state import Thresholds


class ConfigError(ValueError):
    pass


_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(v: Any) -> float:
    """30, 30.5, "45s", "15m", "4h", "2d" -> seconds."""
    if isinstance(v, bool):
        raise ConfigError(f"bad duration {v!r}")
    if isinstance(v, int | float):
        if v < 0:
            raise ConfigError(f"negative duration {v!r}")
        return float(v)
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*", str(v))
    if not m:
        raise ConfigError(f"bad duration {v!r}")
    return float(m.group(1)) * _UNITS[m.group(2)]


@dataclass(frozen=True)
class CheckSpec:
    id: str
    params: dict
    interval: float
    thresholds: Thresholds
    restart: RestartConfig | None = None
    alert_on: str = "failing"


@dataclass(frozen=True)
class AlertSpec:
    schedule: tuple[float, ...] = DEFAULT_SCHEDULE
    cap: float = DEFAULT_CAP
    quiet_reset: float = DEFAULT_QUIET_RESET


@dataclass(frozen=True)
class Config:
    checks: tuple[CheckSpec, ...]
    alerts: AlertSpec = AlertSpec()
    notifiers: tuple[dict, ...] = ({"type": "stdout"},)
    state_file: str | None = "sentinel-state.json"
    status_host: str = "127.0.0.1"
    status_port: int | None = 8787
    base_dir: Path = field(default=Path("."))

    def state_path(self) -> Path | None:
        if self.state_file is None:
            return None
        p = Path(self.state_file)
        return p if p.is_absolute() else self.base_dir / p


_REQUIRED = {
    "http": ("url",),
    "tcp": ("host", "port"),
    "systemd": ("unit",),
    "file_fresh": ("path", "max_age"),
    "command": ("command",),
}
_ID = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_SECRET_KEYS = ("token", "bot_token", "password", "secret", "chat_id")


def _check(raw: dict, defaults: dict) -> CheckSpec:
    if not isinstance(raw, dict):
        raise ConfigError("each check must be a mapping")
    cid = str(raw.get("id", ""))
    if not _ID.fullmatch(cid):
        raise ConfigError(f"check id {cid!r} must be 1-64 of letters, digits, _ . -")
    kind = raw.get("type")
    if kind not in _REQUIRED:
        raise ConfigError(f"{cid}: unknown type {kind!r} (one of {', '.join(_REQUIRED)})")
    for k in _REQUIRED[kind]:
        if k not in raw:
            raise ConfigError(f"{cid}: {kind} check needs {k!r}")
    merged = {**defaults, **raw}
    p: dict[str, Any] = {k: v for k, v in raw.items() if k not in ("id", "interval", "restart", "thresholds")}
    p["timeout"] = parse_duration(merged.get("timeout", 10))
    if kind == "http":
        es = raw.get("expect_status", 200)
        p["expect_status"] = tuple(int(x) for x in (es if isinstance(es, list) else [es]))
    elif kind == "tcp":
        p["port"] = int(raw["port"])
    elif kind == "file_fresh":
        p["max_age"] = parse_duration(raw["max_age"])
    elif kind == "command":
        cmd = raw["command"]
        p["command"] = tuple(shlex.split(cmd) if isinstance(cmd, str) else map(str, cmd))
        p["ok_codes"] = tuple(int(x) for x in raw.get("ok_codes", [0]))
    try:
        th_raw = {**defaults.get("thresholds", {}), **raw.get("thresholds", {})}
        th = Thresholds(**{k: int(v) for k, v in th_raw.items()})
    except (TypeError, ValueError) as e:
        raise ConfigError(f"{cid}: thresholds: {e}") from None
    restart = None
    r = raw.get("restart")
    if r is True:
        if kind != "systemd":
            raise ConfigError(f"{cid}: restart: true only works for systemd checks; give a command")
        r = {"command": ["systemctl"] + (["--user"] if raw.get("user") else []) + ["restart", raw["unit"]]}
    if r:
        if not isinstance(r, dict) or "command" not in r:
            raise ConfigError(f"{cid}: restart needs a command")
        cmd = r["command"]
        restart = RestartConfig(
            command=tuple(shlex.split(cmd) if isinstance(cmd, str) else map(str, cmd)),
            max=int(r.get("max", 3)),
            window=parse_duration(r.get("window", "1h")),
            cooldown=parse_duration(r.get("cooldown", "5m")),
            timeout=parse_duration(r.get("timeout", 60)),
        )
    alert_on = merged.get("alert_on", "failing")
    if alert_on not in ("failing", "degraded"):
        raise ConfigError(f"{cid}: alert_on must be failing or degraded")
    return CheckSpec(cid, p, parse_duration(merged.get("interval", 30)), th, restart, alert_on)


def parse_config(data: Any, base_dir: Path | str = ".") -> Config:
    if not isinstance(data, dict):
        raise ConfigError("config must be a mapping")
    defaults = data.get("defaults") or {}
    raw_checks = data.get("checks") or []
    if not raw_checks:
        raise ConfigError("no checks configured")
    checks = tuple(_check(c, defaults) for c in raw_checks)
    ids = [c.id for c in checks]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise ConfigError(f"duplicate check ids: {', '.join(dupes)}")
    a = data.get("alerts") or {}
    alerts = AlertSpec(
        schedule=tuple(parse_duration(x) for x in a.get("schedule", DEFAULT_SCHEDULE)),
        cap=parse_duration(a.get("cap", DEFAULT_CAP)),
        quiet_reset=parse_duration(a.get("quiet_reset", DEFAULT_QUIET_RESET)),
    )
    notifiers = tuple(data.get("notifiers") or [{"type": "stdout"}])
    for n in notifiers:
        if not isinstance(n, dict) or n.get("type") not in ("stdout", "webhook", "telegram"):
            raise ConfigError(f"bad notifier {n!r}")
        if n["type"] == "webhook" and "url" not in n:
            raise ConfigError("webhook notifier needs a url")
        if n["type"] == "telegram":
            leaked = [k for k in _SECRET_KEYS if k in n]
            if leaked:
                raise ConfigError(
                    f"telegram notifier: {', '.join(leaked)} must not be in the config; "
                    "set token_env / chat_env to the names of environment variables instead"
                )
    port = data.get("status_port", 8787)
    return Config(
        checks=checks,
        alerts=alerts,
        notifiers=notifiers,
        state_file=data.get("state_file", "sentinel-state.json"),
        status_host=str(data.get("status_host", "127.0.0.1")),
        status_port=None if port is None or port is False else int(port),
        base_dir=Path(base_dir),
    )


def load_config(path: str | Path) -> Config:
    p = Path(path)
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise ConfigError(f"{p}: {e}") from None
    return parse_config(data, p.parent)
