import io
import json
import os
import threading
import urllib.error
import urllib.request

import pytest
from conftest import FakeRunner, RecordingNotifier, make_config, make_env

from sentinel import Sentinel, StateNotWritable, StateStore, StdoutNotifier, TelegramNotifier, WebhookNotifier
from sentinel.notify import Alert, build_notifiers
from sentinel.status import StatusServer


class World:
    """A systemd unit whose state the test flips; restarts are recorded and can heal it."""

    def __init__(self, state="active", heal_on_restart=False):
        self.state, self.heal = state, heal_on_restart
        self.restarts = 0

    def runner(self):
        def is_active(argv):
            return (0 if self.state == "active" else 3), self.state

        def restart(argv):
            self.restarts += 1
            if self.heal:
                self.state = "active"
            return 0, ""

        return FakeRunner({("systemctl", "is-active"): is_active, ("systemctl", "restart"): restart})


def setup(clock, world, *, dry_run=False, restart=None, store=None, **check):
    c = {"id": "api", "type": "systemd", "unit": "api", "interval": 60, **check}
    if restart is not None:
        c["restart"] = restart
    cfg = make_config([c])
    rec = RecordingNotifier()
    eng = Sentinel(cfg, make_env(clock, world.runner()), [rec], dry_run=dry_run, store=store)
    return eng, rec


def run_minutes(eng, clock, n):
    evs = []
    for _ in range(n):
        evs += eng.tick()
        clock.advance(60)
    return evs


def test_failure_alerts_once_then_backs_off(clock):
    w = World("failed")
    eng, rec = setup(clock, w)
    run_minutes(eng, clock, 3)
    assert eng.states["api"].status == "failing"
    assert [a.kind for a in rec.sent] == ["alert"] and rec.sent[0].key == "api:failing"
    run_minutes(eng, clock, 14)  # failing at minute 2; minute 16 is still inside the 15 min gap
    assert len(rec.sent) == 1
    run_minutes(eng, clock, 1)  # minute 17 = 15 min after the first alert
    assert [a.kind for a in rec.sent] == ["alert", "repeat"] and rec.sent[1].streak == 2
    assert rec.sent[0].note.endswith("15 min") and rec.sent[1].note.endswith("1 h")
    run_minutes(eng, clock, 70)
    assert len(rec.sent) == 3  # third at +1h15m


def test_recovered_sent_once_only_after_an_alert(clock):
    w = World("failed")
    eng, rec = setup(clock, w)
    run_minutes(eng, clock, 4)
    w.state = "active"
    run_minutes(eng, clock, 10)
    assert [a.kind for a in rec.sent] == ["alert", "recovered"]
    assert rec.sent[1].key == "api:recovered" and "recovered" in rec.sent[1].text()
    assert eng.states["api"].status == "ok"


def test_degraded_blip_sends_nothing(clock):
    w = World("failed")
    eng, rec = setup(clock, w)
    run_minutes(eng, clock, 1)
    w.state = "active"
    run_minutes(eng, clock, 5)
    assert rec.sent == []
    types = [e["to"] for e in eng.events if e["type"] == "transition"]
    assert types == ["degraded", "recovered", "ok"]


def test_alert_on_degraded(clock):
    w = World("failed")
    eng, rec = setup(clock, w, alert_on="degraded")
    run_minutes(eng, clock, 3)
    assert [a.key for a in rec.sent] == ["api:degraded", "api:failing"]


def test_flapping_is_suppressed_and_no_orphan_recovered(clock):
    w = World("failed")
    eng, rec = setup(clock, w, thresholds={"failing_after": 1, "recover_after": 1})
    for _ in range(6):  # fail, recover, fail, recover ... every minute
        run_minutes(eng, clock, 1)
        w.state = "active" if w.state == "failed" else "failed"
    kinds = [a.kind for a in rec.sent]
    assert kinds == ["alert", "recovered"]
    sup = [e for e in eng.events if e["type"] == "suppressed"]
    assert len(sup) == 2 and all(e["key"] == "api:failing" for e in sup)


def test_requested_stop_is_not_a_crash(clock):
    w = World("inactive")
    eng, rec = setup(clock, w)
    run_minutes(eng, clock, 30)
    assert rec.sent == [] and eng.states["api"].status == "ok" and eng.states["api"].paused
    assert [e["type"] for e in eng.events] == ["paused"]
    w.state = "active"
    run_minutes(eng, clock, 1)
    assert eng.events[-1]["type"] == "resumed"


def test_restart_heals_and_limits(clock):
    w = World("failed")
    eng, rec = setup(
        clock, w, restart={"command": "systemctl restart api", "max": 2, "window": "1h", "cooldown": "10m"}
    )
    run_minutes(eng, clock, 40)
    assert w.restarts == 2  # at minute 2 and minute 12, then the limit
    blocked = [e for e in eng.events if e["type"] == "restart_blocked"]
    assert len(blocked) == 1 and "limit" in blocked[0]["reason"]
    run_minutes(eng, clock, 40)  # minute 62: the first restart leaves the window; minute 72: the second one
    assert w.restarts == 4
    assert [round((t - eng.guards["api"].history[0]) / 60) for t in eng.guards["api"].history] == [0, 10]


def test_restart_that_heals(clock):
    w = World("failed", heal_on_restart=True)
    eng, rec = setup(clock, w, restart=True)
    run_minutes(eng, clock, 8)
    assert w.restarts == 1 and eng.states["api"].status == "ok"
    assert [a.kind for a in rec.sent] == ["alert", "recovered"]
    r = [e for e in eng.events if e["type"] == "restart"][0]
    assert r["code"] == 0 and r["command"] == ["systemctl", "restart", "api"] and r["dry"] is False


def test_dry_run_never_restarts_or_notifies(clock, tmp_path):
    w = World("failed")
    lines = []
    store = StateStore(tmp_path / "s.json")
    eng, rec = setup(clock, w, dry_run=True, restart=True, store=store)
    eng.log = lines.append
    run_minutes(eng, clock, 30)
    assert w.restarts == 0 and rec.sent == []
    assert not (tmp_path / "s.json").exists()
    assert any(e["type"] == "restart" and e["dry"] for e in eng.events)
    assert any(e["type"] == "alert" and e["dry"] for e in eng.events)
    assert any("would run systemctl restart api" in x for x in lines)
    assert any("would send api:failing" in x for x in lines)


def test_notifier_failure_is_logged_not_fatal(clock):
    class Broken:
        name = "broken"

        def send(self, alert):
            raise RuntimeError("down")

    w = World("failed")
    eng, rec = setup(clock, w)
    eng.notifiers.insert(0, Broken())
    run_minutes(eng, clock, 3)
    assert len(rec.sent) == 1
    assert [e["notifier"] for e in eng.events if e["type"] == "notify_error"] == ["broken"]


def test_state_persists_across_restart_of_the_watcher(clock, tmp_path):
    w = World("failed")
    store = StateStore(tmp_path / "s.json")
    eng, rec = setup(clock, w, store=store, restart=True)
    run_minutes(eng, clock, 3)
    assert len(rec.sent) == 1
    data = json.loads((tmp_path / "s.json").read_text())
    assert data["checks"]["api"]["status"] == "failing" and data["alerts"]["api:failing"]["streak"] == 1
    assert len(data["restarts"]["api"]) == 1
    eng2, rec2 = setup(clock, w, store=StateStore(tmp_path / "s.json"), restart=True)
    run_minutes(eng2, clock, 5)
    assert rec2.sent == []  # "already sent" survived the restart of the watcher
    assert eng2.guards["api"].history[0] == eng.guards["api"].history[0]  # restart limits survived too


def test_force_tick_and_snapshot(clock):
    w = World("active")
    eng, _ = setup(clock, w)
    eng.tick()
    assert eng.tick() == []  # not due yet
    assert eng.tick(force=True) == []
    s = eng.snapshot()
    assert s["healthy"] and s["checks"]["api"]["status"] == "ok" and s["checks"]["api"]["type"] == "systemd"
    assert s["checks"]["api"]["restarts_in_window"] is None


def test_run_forever_stops(clock):
    w = World("active")
    eng, _ = setup(clock, w)
    stop = threading.Event()
    t = threading.Thread(target=eng.run_forever, args=(stop, 0.01))
    t.start()
    stop.set()
    t.join(2)
    assert not t.is_alive() and eng.states["api"].last_run is not None


# ------------------------------------------------------------------ store
def test_store_atomic_and_corrupt(tmp_path):
    s = StateStore(tmp_path / "st.json")
    assert s.load() == {}
    s.save({"a": 1})
    assert s.load() == {"a": 1}
    assert [p.name for p in tmp_path.iterdir()] == ["st.json"]
    (tmp_path / "st.json").write_text("{nope")
    assert s.load() == {} and (tmp_path / "st.json.corrupt").exists()
    (tmp_path / "st.json").write_text("[1]")
    assert s.load() == {}


def test_store_save_cleans_up_on_error(tmp_path):
    s = StateStore(tmp_path / "st.json")
    with pytest.raises(TypeError):
        s.save({"x": object()})
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
def test_store_refuses_unwritable(tmp_path):
    f = tmp_path / "st.json"
    f.write_text("{}")
    f.chmod(0o444)
    with pytest.raises(StateNotWritable, match="not writable"):
        StateStore(f).check_writable()
    f.chmod(0o644)
    d = tmp_path / "ro"
    d.mkdir()
    d.chmod(0o555)
    try:
        with pytest.raises(StateNotWritable, match="cannot write"):
            StateStore(d / "st.json").check_writable()
    finally:
        d.chmod(0o755)


def test_store_missing_dir(tmp_path):
    with pytest.raises(StateNotWritable, match="does not exist"):
        StateStore(tmp_path / "no" / "st.json").check_writable()
    StateStore(tmp_path / "st.json").check_writable()


# ------------------------------------------------------------------ notifiers
def alert():
    return Alert("api", "failing", "api:failing", "repeat", 3, 1_800_000_000.0, "HTTP 503", "note")


def test_alert_text():
    t = alert().text()
    assert t.startswith("[FAIL] api still failing (alert 3)") and "HTTP 503" in t and "2027-01-15" in t
    assert Alert("api", "degraded", "api:degraded", "alert", 1, 0).text().startswith("[WARN] api is degraded")


def test_stdout_notifier():
    buf = io.StringIO()
    StdoutNotifier(buf).send(alert())
    assert buf.getvalue().count("\n") == 1 and " | HTTP 503" in buf.getvalue()


class FakeUrlopen:
    def __init__(self, status=200):
        self.status, self.reqs = status, []

    def __call__(self, req, timeout):
        self.reqs.append(req)
        outer = self

        class R:
            status = outer.status

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return R()


def test_webhook_notifier():
    u = FakeUrlopen()
    WebhookNotifier("http://hook/x", headers={"X-K": "v"}, urlopen=u).send(alert())
    req = u.reqs[0]
    body = json.loads(req.data)
    assert req.get_method() == "POST" and req.full_url == "http://hook/x" and req.get_header("X-k") == "v"
    assert body["key"] == "api:failing" and body["streak"] == 3 and body["text"].startswith("[FAIL]")
    with pytest.raises(RuntimeError, match="HTTP 500"):
        WebhookNotifier("http://hook", urlopen=FakeUrlopen(500)).send(alert())


def test_telegram_notifier_from_env():
    u = FakeUrlopen()
    n = TelegramNotifier.from_env({"TT": "123:abc", "TC": "-100"}, "TT", "TC", urlopen=u)
    n.send(alert())
    assert u.reqs[0].full_url == "https://api.telegram.org/bot123:abc/sendMessage"
    assert json.loads(u.reqs[0].data)["chat_id"] == "-100"
    assert "123:abc" not in repr(n)
    with pytest.raises(ValueError, match="TT and TC"):
        TelegramNotifier.from_env({}, "TT", "TC")
    with pytest.raises(ValueError):
        TelegramNotifier("", "1")


def test_build_notifiers():
    ns = build_notifiers(
        ({"type": "stdout"}, {"type": "webhook", "url": "http://h"}, {"type": "telegram"}),
        {"SENTINEL_TELEGRAM_TOKEN": "1:a", "SENTINEL_TELEGRAM_CHAT": "2"},
    )
    assert [n.name for n in ns] == ["stdout", "webhook", "telegram"]


# ------------------------------------------------------------------ status endpoint
def test_status_endpoint(clock):
    w = World("active")
    eng, _ = setup(clock, w)
    eng.tick()
    srv = StatusServer(eng.snapshot, "127.0.0.1", 0).start()
    base = f"http://127.0.0.1:{srv.port}"
    try:
        with urllib.request.urlopen(base + "/status") as r:
            s = json.load(r)
            assert r.headers["Content-Type"] == "application/json"
        assert s["checks"]["api"]["status"] == "ok"
        with urllib.request.urlopen(base + "/healthz") as r:
            assert json.load(r) == {"healthy": True}
        w.state = "failed"
        for _ in range(3):
            clock.advance(60)
            eng.tick()
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + "/healthz")
        assert e.value.code == 503
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + "/nope")
        assert e.value.code == 404
    finally:
        srv.stop()
