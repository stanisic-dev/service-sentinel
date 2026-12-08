"""Notifiers. Each one takes an Alert; a failing notifier is logged by the engine, never fatal."""

from __future__ import annotations

import json
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Any, Protocol, TextIO

ICON = {"ok": "OK", "degraded": "WARN", "failing": "FAIL", "recovered": "RECOVERED"}


@dataclass(frozen=True)
class Alert:
    check: str
    status: str
    key: str
    kind: str  # "alert" (state change), "repeat" (still failing), "recovered"
    streak: int
    time: float
    detail: str = ""
    note: str = ""

    def text(self) -> str:
        when = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(self.time))
        head = f"[{ICON.get(self.status, self.status.upper())}] {self.check}"
        if self.kind == "repeat":
            head += f" still {self.status} (alert {self.streak})"
        elif self.kind == "recovered":
            head += " recovered"
        else:
            head += f" is {self.status}"
        lines = [head, self.detail, self.note, when]
        return "\n".join(x for x in lines if x)


class Notifier(Protocol):
    name: str

    def send(self, alert: Alert) -> None: ...


class StdoutNotifier:
    name = "stdout"

    def __init__(self, stream: TextIO | None = None) -> None:
        self.stream = stream

    def send(self, alert: Alert) -> None:
        out = self.stream or sys.stdout
        out.write(alert.text().replace("\n", " | ") + "\n")
        out.flush()


def _post(urlopen: Callable[..., Any], url: str, payload: dict, timeout: float, headers: Mapping[str, str]) -> None:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "service-sentinel", **headers},
    )
    with urlopen(req, timeout=timeout) as resp:
        if not 200 <= resp.status < 300:
            raise RuntimeError(f"HTTP {resp.status}")


class WebhookNotifier:
    """POSTs the alert as JSON: every Alert field plus "text"."""

    name = "webhook"

    def __init__(self, url: str, timeout: float = 10.0, headers: Mapping[str, str] | None = None, urlopen=None) -> None:
        self.url, self.timeout, self.headers = url, timeout, dict(headers or {})
        self.urlopen = urlopen or urllib.request.urlopen

    def send(self, alert: Alert) -> None:
        _post(self.urlopen, self.url, {**asdict(alert), "text": alert.text()}, self.timeout, self.headers)


class TelegramNotifier:
    """Bot API sendMessage. Token and chat id come from environment variables, never from the config file."""

    name = "telegram"

    def __init__(
        self, token: str, chat_id: str, timeout: float = 10.0, urlopen=None, api: str = "https://api.telegram.org"
    ) -> None:
        if not token or not chat_id:
            raise ValueError("telegram notifier needs a bot token and a chat id")
        self.token, self.chat_id, self.timeout, self.api = token, chat_id, timeout, api
        self.urlopen = urlopen or urllib.request.urlopen

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str],
        token_env: str = "SENTINEL_TELEGRAM_TOKEN",
        chat_env: str = "SENTINEL_TELEGRAM_CHAT",
        **kw: Any,
    ) -> TelegramNotifier:
        token, chat = environ.get(token_env, ""), environ.get(chat_env, "")
        if not token or not chat:
            raise ValueError(f"set {token_env} and {chat_env} in the environment for the telegram notifier")
        return cls(token, chat, **kw)

    def send(self, alert: Alert) -> None:
        url = f"{self.api}/bot{urllib.parse.quote(self.token, safe=':')}/sendMessage"
        _post(
            self.urlopen,
            url,
            {"chat_id": self.chat_id, "text": alert.text(), "disable_web_page_preview": True},
            self.timeout,
            {},
        )

    def __repr__(self) -> str:  # never print the token
        return f"TelegramNotifier(chat_id={self.chat_id!r})"


def build_notifiers(specs: tuple[dict, ...], environ: Mapping[str, str], urlopen=None) -> list[Notifier]:
    out: list[Notifier] = []
    for s in specs:
        kind = s["type"]
        if kind == "stdout":
            out.append(StdoutNotifier())
        elif kind == "webhook":
            out.append(WebhookNotifier(s["url"], float(s.get("timeout", 10)), s.get("headers"), urlopen))
        else:
            out.append(
                TelegramNotifier.from_env(
                    environ,
                    s.get("token_env", "SENTINEL_TELEGRAM_TOKEN"),
                    s.get("chat_env", "SENTINEL_TELEGRAM_CHAT"),
                    timeout=float(s.get("timeout", 10)),
                    urlopen=urlopen,
                )
            )
    return out
