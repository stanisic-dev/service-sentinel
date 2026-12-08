"""service-sentinel: watch services, change state carefully, alert without flooding, restart within limits."""

from .alerts import Escalator, dedup_key, gap_after
from .checks import CheckResult, Env, run_check
from .config import Config, ConfigError, load_config, parse_config, parse_duration
from .engine import Sentinel
from .notify import StdoutNotifier, TelegramNotifier, WebhookNotifier
from .restart import RestartGuard
from .state import DEGRADED, FAILING, OK, RECOVERED, CheckState, Thresholds
from .store import StateNotWritable, StateStore

__all__ = [
    "DEGRADED",
    "FAILING",
    "OK",
    "RECOVERED",
    "CheckResult",
    "CheckState",
    "Config",
    "ConfigError",
    "Env",
    "Escalator",
    "RestartGuard",
    "Sentinel",
    "StateNotWritable",
    "StateStore",
    "StdoutNotifier",
    "TelegramNotifier",
    "Thresholds",
    "WebhookNotifier",
    "dedup_key",
    "gap_after",
    "load_config",
    "parse_config",
    "parse_duration",
    "run_check",
]

__version__ = "0.1.0"
