import socket
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import FakeRunner, make_env

from sentinel import ConfigError, load_config, parse_config, parse_duration, run_check
from sentinel.checks import run_command


@pytest.fixture
def web():
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            code = {"/health": 200, "/down": 503, "/text": 200}.get(self.path, 404)
            body = b"status: ok" if self.path == "/health" else b"nothing here"
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def spec(**raw):
    return parse_config({"checks": [{"id": "c", **raw}], "state_file": None}).checks[0].params


def test_http_ok_status_body(clock, web):
    env = make_env(clock)
    assert run_check(spec(type="http", url=web + "/health", body_contains="ok"), env).ok
    r = run_check(spec(type="http", url=web + "/text", body_contains="ok"), env)
    assert not r.ok and "body lacks" in r.detail
    r = run_check(spec(type="http", url=web + "/down"), env)
    assert not r.ok and r.detail == "HTTP 503, expected 200"
    assert run_check(spec(type="http", url=web + "/down", expect_status=[200, 503]), env).ok


def test_http_connection_refused(clock):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    r = run_check(spec(type="http", url=f"http://127.0.0.1:{port}/", timeout=2), make_env(clock))
    assert not r.ok and r.detail.startswith("URLError")


def test_http_error_with_empty_body(clock):
    def urlopen(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 500, "boom", {}, None)

    r = run_check(spec(type="http", url="http://x/"), make_env(clock, urlopen=urlopen))
    assert not r.ok and "HTTP 500" in r.detail


def test_tcp(clock):
    lst = socket.socket()
    lst.bind(("127.0.0.1", 0))
    lst.listen()
    port = lst.getsockname()[1]
    try:
        assert run_check(spec(type="tcp", host="127.0.0.1", port=port), make_env(clock)).ok
    finally:
        lst.close()
    r = run_check(spec(type="tcp", host="127.0.0.1", port=port, timeout=1), make_env(clock))
    assert not r.ok and "Error" in r.detail


def test_systemd_states(clock):
    states = {
        "active": (True, False),
        "failed": (False, False),
        "inactive": (False, True),
        "activating": (False, True),
        "": (False, False),
    }
    for out, (ok, paused) in states.items():
        runner = FakeRunner({("systemctl",): (0 if out == "active" else 3, out)})
        r = run_check(spec(type="systemd", unit="api.service", user=True), make_env(clock, runner))
        assert (r.ok, r.paused) == (ok, paused), out
        assert runner.calls[0] == ["systemctl", "--user", "is-active", "api.service"]
    runner = FakeRunner({("systemctl",): (3, "inactive")})
    r = run_check(spec(type="systemd", unit="api", stopped_is_failure=True), make_env(clock, runner))
    assert not r.ok and not r.paused


def test_file_fresh(clock, tmp_path):
    f = tmp_path / "export.csv"
    f.write_text("x")
    env = make_env(clock, mtime=lambda p: clock.t - 600)
    assert run_check(spec(type="file_fresh", path=str(f), max_age="15m"), env).ok
    env = make_env(clock, mtime=lambda p: clock.t - 3600)
    r = run_check(spec(type="file_fresh", path=str(f), max_age="15m"), env)
    assert not r.ok and r.detail.startswith("stale, 60 min")
    r = run_check(spec(type="file_fresh", path=str(tmp_path / "nope"), max_age=60), make_env(clock))
    assert not r.ok and r.detail == "file missing"


def test_file_fresh_real_mtime(tmp_path):

    f = tmp_path / "a"
    f.write_text("x")
    from sentinel import Env

    assert run_check(spec(type="file_fresh", path=str(f), max_age=60), Env()).ok


def test_command(clock):
    runner = FakeRunner({("check-disk",): (1, "line1\n/ is 97% full")})
    r = run_check(spec(type="command", command="check-disk --root"), make_env(clock, runner))
    assert not r.ok and r.detail == "exit 1: / is 97% full"
    assert runner.calls == [["check-disk", "--root"]]
    runner = FakeRunner({("x",): (2, "")})
    assert run_check(spec(type="command", command=["x"], ok_codes=[0, 2]), make_env(clock, runner)).ok
    assert (
        run_check(spec(type="command", command=["y"]), make_env(clock, FakeRunner({("y",): (5, "")}))).detail
        == "exit 5"
    )


def test_run_command_real():
    assert run_command(["true"], 5) == (0, "")
    code, out = run_command(["sh", "-c", "echo hi; exit 3"], 5)
    assert (code, out) == (3, "hi")
    assert run_command(["sleep", "5"], 0.2) == (-1, "timed out after 0.2s")
    code, out = run_command(["/nonexistent-binary-xyz"], 1)
    assert code == -1 and out


# ------------------------------------------------------------------ config
def test_parse_duration():
    assert parse_duration(30) == 30 and parse_duration(1.5) == 1.5
    assert [parse_duration(x) for x in ("45s", "15m", "4h", "2d", "10")] == [45, 900, 14400, 172800, 10]
    for bad in ("5w", "abc", -1, True):
        with pytest.raises(ConfigError):
            parse_duration(bad)


def test_full_config(tmp_path):
    p = tmp_path / "s.yaml"
    p.write_text(
        """
state_file: st.json
status_port: 0
defaults: {interval: 1m, timeout: 3, thresholds: {failing_after: 4}}
alerts: {schedule: [10m, 30m], cap: 2h, quiet_reset: 1d}
notifiers:
  - {type: stdout}
  - {type: webhook, url: "http://hook"}
  - {type: telegram, token_env: TG_T, chat_env: TG_C}
checks:
  - {id: web, type: http, url: "http://a/", expect_status: [200, 204], interval: 15}
  - {id: worker, type: systemd, unit: w.service, restart: true, alert_on: degraded}
  - {id: job, type: command, command: "run-job --check", restart: {command: "svc restart job", max: 2, window: 30m, cooldown: 2m}}
  - {id: db, type: tcp, host: localhost, port: "5432", thresholds: {failing_after: 2, degraded_after: 2}}
  - {id: export, type: file_fresh, path: /data/x, max_age: 2h}
"""
    )
    c = load_config(p)
    assert c.state_path() == tmp_path / "st.json"
    assert c.status_port == 0 and c.alerts.schedule == (600, 1800) and c.alerts.cap == 7200
    web, worker, job, db, export = c.checks
    assert web.interval == 15 and web.params["expect_status"] == (200, 204) and web.params["timeout"] == 3
    assert worker.interval == 60 and worker.restart.command == ("systemctl", "restart", "w.service")
    assert worker.alert_on == "degraded" and worker.thresholds.failing_after == 4
    assert job.restart.command == ("svc", "restart", "job") and job.restart.window == 1800
    assert job.params["command"] == ("run-job", "--check")
    assert db.params["port"] == 5432 and db.thresholds.degraded_after == 2
    assert export.params["max_age"] == 7200


def test_config_defaults_and_absolute_state():
    c = parse_config(
        {
            "checks": [{"id": "a", "type": "tcp", "host": "h", "port": 1}],
            "state_file": "/tmp/x.json",
            "status_port": None,
        }
    )
    assert c.status_port is None and str(c.state_path()) == "/tmp/x.json"
    assert c.notifiers == ({"type": "stdout"},)
    c2 = parse_config(
        {"checks": [{"id": "a", "type": "systemd", "unit": "u", "user": True, "restart": True}], "state_file": None}
    )
    assert c2.state_path() is None and c2.checks[0].restart.command == ("systemctl", "--user", "restart", "u")


@pytest.mark.parametrize(
    "data,msg",
    [
        ([], "mapping"),
        ({}, "no checks"),
        ({"checks": ["x"]}, "mapping"),
        ({"checks": [{"id": "bad id", "type": "tcp"}]}, "check id"),
        ({"checks": [{"id": "a", "type": "ping"}]}, "unknown type"),
        ({"checks": [{"id": "a", "type": "tcp", "host": "h"}]}, "needs 'port'"),
        ({"checks": [{"id": "a", "type": "tcp", "host": "h", "port": 1}] * 2}, "duplicate"),
        (
            {"checks": [{"id": "a", "type": "tcp", "host": "h", "port": 1, "thresholds": {"failing_after": 0}}]},
            "thresholds",
        ),
        ({"checks": [{"id": "a", "type": "tcp", "host": "h", "port": 1, "thresholds": {"nope": 1}}]}, "thresholds"),
        ({"checks": [{"id": "a", "type": "tcp", "host": "h", "port": 1, "restart": True}]}, "only works for systemd"),
        ({"checks": [{"id": "a", "type": "tcp", "host": "h", "port": 1, "restart": {"max": 1}}]}, "needs a command"),
        ({"checks": [{"id": "a", "type": "tcp", "host": "h", "port": 1, "alert_on": "ok"}]}, "alert_on"),
        (
            {"checks": [{"id": "a", "type": "tcp", "host": "h", "port": 1}], "notifiers": [{"type": "sms"}]},
            "bad notifier",
        ),
        (
            {"checks": [{"id": "a", "type": "tcp", "host": "h", "port": 1}], "notifiers": [{"type": "webhook"}]},
            "needs a url",
        ),
        (
            {
                "checks": [{"id": "a", "type": "tcp", "host": "h", "port": 1}],
                "notifiers": [{"type": "telegram", "token": "123:abc"}],
            },
            "must not be in the config",
        ),
    ],
)
def test_config_errors(data, msg):
    with pytest.raises(ConfigError, match=msg):
        parse_config(data)


def test_bad_yaml(tmp_path):
    p = tmp_path / "x.yaml"
    p.write_text("checks: [\n")
    with pytest.raises(ConfigError):
        load_config(p)
