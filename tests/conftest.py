from __future__ import annotations

import pytest

from sentinel import Env, parse_config


class FakeClock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> float:
        self.t += s
        return self.t


class FakeRunner:
    """Answers commands from a dict of argv-prefix -> (code, output); records every call."""

    def __init__(self, answers: dict | None = None) -> None:
        self.answers = answers or {}
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], timeout: float) -> tuple[int, str]:
        self.calls.append(list(argv))
        for prefix, ans in self.answers.items():
            if tuple(argv[: len(prefix)]) == prefix:
                return ans(argv) if callable(ans) else ans
        return 0, ""


class RecordingNotifier:
    name = "rec"

    def __init__(self) -> None:
        self.sent = []

    def send(self, alert) -> None:
        self.sent.append(alert)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def make_config(checks, **top):
    return parse_config({"checks": checks, "state_file": None, "status_port": None, **top})


def make_env(clock, runner=None, **kw) -> Env:
    return Env(clock=clock, run=runner or FakeRunner(), environ={}, **kw)
