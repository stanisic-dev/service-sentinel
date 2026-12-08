"""Restart limits: at most `max` restarts per sliding window, and a cool-down after each one."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class RestartConfig:
    command: tuple[str, ...]
    max: int = 3
    window: float = 3600.0
    cooldown: float = 300.0
    timeout: float = 60.0


@dataclass
class RestartGuard:
    cfg: RestartConfig
    history: list[float] = field(default_factory=list)

    def allowed(self, now: float) -> tuple[bool, str]:
        self.history = [t for t in self.history if now - t < self.cfg.window]
        if self.history and now - self.history[-1] < self.cfg.cooldown:
            left = self.cfg.cooldown - (now - self.history[-1])
            return False, f"cool-down, {left:.0f}s left"
        if len(self.history) >= self.cfg.max:
            return False, f"limit reached, {self.cfg.max} restarts in {self.cfg.window:.0f}s"
        return True, ""

    def record(self, now: float) -> None:
        self.history.append(now)
