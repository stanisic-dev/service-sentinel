import pytest

from sentinel import DEGRADED, FAILING, OK, RECOVERED, CheckState, Escalator, Thresholds, dedup_key, gap_after
from sentinel.alerts import DEFAULT_CAP, DEFAULT_SCHEDULE
from sentinel.restart import RestartConfig, RestartGuard

TH = Thresholds(degraded_after=1, failing_after=3, recover_after=2)


def feed(st, seq, th=TH):
    out = []
    for i, ok in enumerate(seq):
        out.append(st.observe(ok, float(i), th))
    return out


def test_full_cycle_ok_degraded_failing_recovered_ok():
    st = CheckState()
    changes = feed(st, [False, False, False, True, True, True])
    assert changes == [DEGRADED, None, FAILING, None, RECOVERED, OK]
    assert st.status == OK and st.failures == 0 and st.successes == 3


def test_recovered_is_emitted_once():
    st = CheckState()
    changes = feed(st, [False] * 3 + [True] * 10)
    assert changes.count(RECOVERED) == 1 and changes.count(OK) == 1


def test_degraded_recovers_without_failing():
    st = CheckState()
    assert feed(st, [False, True, True, True]) == [DEGRADED, None, RECOVERED, OK]


def test_single_success_does_not_reset_failing():
    st = CheckState()
    feed(st, [False, False, False])
    assert st.observe(True, 10, TH) is None and st.status == FAILING
    assert st.observe(False, 11, TH) is None and st.status == FAILING
    assert st.failures == 1


def test_failure_after_recovered_with_high_degrade_threshold_goes_ok():
    th = Thresholds(degraded_after=2, failing_after=2, recover_after=1)
    st = CheckState()
    assert feed(st, [False, False, True], th) == [None, FAILING, RECOVERED]
    assert st.observe(False, 9, th) == OK


def test_new_incident_from_recovered_clears_alerted_flag():
    st = CheckState()
    feed(st, [False] * 3 + [True] * 2)
    st.incident_alerted = True
    assert st.observe(False, 50, TH) == DEGRADED
    assert st.incident_alerted is False and st.worst == DEGRADED


def test_paused_holds_counters():
    st = CheckState()
    feed(st, [False, False])
    assert st.observe(False, 5, TH, paused=True, detail="inactive") is None
    assert st.paused and st.failures == 2 and st.status == DEGRADED


def test_ok_resets_incident():
    st = CheckState()
    feed(st, [False] * 3)
    st.incident_alerted = True
    feed(st, [True] * 3)
    assert st.incident_alerted is False and st.worst == OK


def test_state_roundtrip_and_bad_status():
    st = CheckState(status=FAILING, failures=4)
    assert CheckState.from_dict(st.to_dict()) == st
    assert CheckState.from_dict({"status": "weird", "junk": 1}).status == OK


@pytest.mark.parametrize("kw", [{"degraded_after": 0}, {"recover_after": 0}, {"degraded_after": 3, "failing_after": 2}])
def test_bad_thresholds(kw):
    with pytest.raises(ValueError):
        Thresholds(**kw)


# ------------------------------------------------------------------ escalation
def test_gap_schedule_and_cap():
    assert gap_after(0) == 0
    assert [gap_after(n) for n in range(1, 7)] == [900, 3600, 14400, 57600, 86400, 86400]
    assert gap_after(2, (10, 10**6), cap=500) == 500
    assert DEFAULT_SCHEDULE == (900, 3600, 14400, 57600) and DEFAULT_CAP == 86400


def test_escalator_sends_at_growing_gaps():
    e = Escalator()
    t, sent = 0.0, []
    while t <= 3 * 86400:
        if e.decide("api:failing", t).send:
            sent.append(t)
        t += 60
    gaps = [b - a for a, b in zip(sent, sent[1:], strict=False)]
    assert sent[0] == 0
    assert gaps[:5] == [900, 3600, 14400, 57600, 86400]


def test_escalator_suppresses_with_next_allowed():
    e = Escalator()
    assert e.decide("k:failing", 100).send
    d = e.decide("k:failing", 200)
    assert not d.send and d.next_allowed == 1000 and d.streak == 1


def test_streak_resets_after_quiet_period():
    e = Escalator()
    for t in (0, 900, 4500):
        assert e.decide("k:failing", t).send
    assert e.keys["k:failing"].streak == 3
    d = e.decide("k:failing", 4500 + 48 * 3600)
    assert d.send and d.streak == 1
    assert not e.decide("k:failing", 4500 + 48 * 3600 + 60).send


def test_streak_not_reset_just_before_quiet_period():
    e = Escalator()
    e.decide("k:failing", 0)
    d = e.decide("k:failing", 48 * 3600 - 1)
    assert d.send and d.streak == 2


def test_keys_independent_and_roundtrip():
    e = Escalator()
    assert e.decide("a:failing", 0).send and e.decide("b:failing", 0).send
    f = Escalator()
    f.load(e.to_dict())
    assert not f.decide("a:failing", 10).send


def test_dedup_key_is_stable_and_counter_free():
    keys = {dedup_key("api", FAILING) for _ in range(100)}
    assert keys == {"api:failing"}
    assert dedup_key("api", RECOVERED) == "api:recovered"
    for bad in ("", "a:b"):
        with pytest.raises(ValueError):
            dedup_key(bad, FAILING)
    with pytest.raises(ValueError):
        dedup_key("api", "failing 3x")


# ------------------------------------------------------------------ restarts
def test_restart_guard_cooldown_and_window():
    g = RestartGuard(RestartConfig(("x",), max=2, window=3600, cooldown=300))
    assert g.allowed(0) == (True, "")
    g.record(0)
    ok, why = g.allowed(100)
    assert not ok and why.startswith("cool-down")
    assert g.allowed(300)[0]
    g.record(300)
    ok, why = g.allowed(900)
    assert not ok and why.startswith("limit")
    assert g.allowed(3600)[0]  # the first restart left the window
    assert g.history == [300]
