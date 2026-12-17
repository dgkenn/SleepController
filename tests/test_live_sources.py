"""The nightly live-source scoreboard (learning.live_sources): each source against the
reference, and whether the Pod's label is late or just wrong."""
import sqlite3

from sleepctl.learning import live_sources as ls

T0 = 1_797_300_000.0          # on the 30 s grid


def _night(n=600):
    """A reference night of 90-epoch blocks: light, deep, light, rem, ... with a little wake."""
    order = ["light", "deep", "light", "rem"]
    labels = {}
    for i in range(n):
        st = order[(i // 90) % 4]
        if i % 150 == 149:
            st = "awake"
        labels[T0 + 30.0 * i] = st
    return labels


def _row(final, source, sources=None, pod=None, age=None, personal=None):
    feats = {f"pod_stage_{c}": (None if pod is None else (1.0 if c == pod else 0.0))
             for c in ls.CLASSES}
    feats["pod_stage_age_min"] = age
    return {"night_date": "2026-12-15", "final_stage": final, "final_source": source,
            "sources": sources or {}, "personal_stage": personal, "features": feats}


def test_a_late_pod_label_scores_low_now_and_high_at_its_measured_time():
    labels = _night()
    ts = sorted(labels)
    lag = 70                                   # epochs: 35 minutes
    rows = {}
    for i, t in enumerate(ts):
        pod = labels[ts[i - lag]] if i >= lag else None
        # the controller used the Pod's late label; OpenVitals was right all along
        rows[t] = _row(pod or labels[t], "sensor" if pod else "openvitals",
                       sources={"openvitals": labels[t]}, pod=pod, age=35.0 if pod else None)
    rep = ls.build(None, labels=labels, rows=rows)
    pod = rep["pod_lagged"]
    assert pod["median_age_min"] == 35.0
    assert pod["kappa_at_measured_time"] == 1.0
    assert pod["kappa"] < 0.3
    assert rep["sources"]["openvitals"]["kappa"] == 1.0
    assert rep["sources"]["final"]["kappa"] < 0.5
    assert rep["final_by_source"]["sensor"]["kappa"] < 0.3
    assert 0.8 < rep["final_by_source"]["sensor"]["share"] < 0.9
    assert rep["nights"] == 1 and rep["epochs"] == len(ts)
    assert "Pod's label read as 'now'" in rep["note"]


def test_the_binary_scores_and_deep_share_are_reported():
    labels = _night()
    rows = {}
    for t, st in labels.items():
        # a stager that never calls deep (calls it light) but is right about wake and rem
        rows[t] = _row("light" if st == "deep" else st, "model",
                       sources={"bundled": "light" if st == "deep" else st})
    rep = ls.build(None, labels=labels, rows=rows)
    b = rep["sources"]["bundled"]
    assert b["kappa_wake"] == 1.0
    assert b["kappa_deep"] == 0.0
    assert b["deep_share"] == 0.0
    assert b["ref_deep_share"] == 0.3          # 179 deep of 596 asleep epochs in _night()
    assert rep["pod_lagged"] is None
    assert rep["best"] is None                 # one short night is not enough to name a winner


def test_best_is_named_only_with_enough_epochs_and_never_the_final_label():
    labels = _night(1800)
    rows = {t: _row(st, "openvitals", sources={"openvitals": st, "heuristic": "light"})
            for t, st in labels.items()}
    rep = ls.build(None, labels=labels, rows=rows)
    assert rep["best"] == "openvitals"


def test_nothing_logged_is_a_note_not_an_error():
    rep = ls.build(None, labels={}, rows={})
    assert rep["sources"] == {} and rep["best"] is None and "no night" in rep["note"]


def test_run_stores_what_snapshot_reads_back():
    conn = sqlite3.connect(":memory:")
    rep = ls.run(conn)                         # empty database: no tables at all
    assert rep["nights"] == 0
    assert ls.snapshot(conn)["nights"] == 0


# ------------------------------------------------------------- the gate and the controller
def _logged(labels, pod_of, ov_of, night):
    rows = {}
    for t, st in labels.items():
        rows[t] = dict(_row(pod_of(st), "sensor", sources={"openvitals": ov_of(st)},
                            pod=pod_of(st), age=30.0), night_date=night)
    return rows


def _nights(n, pod_of, ov_of):
    labels, rows = {}, {}
    for k in range(n):
        base = {t + 86400.0 * k: st for t, st in _night().items()}
        labels.update(base)
        rows.update(_logged(base, pod_of, ov_of, f"2026-12-{10 + k:02d}"))
    return labels, rows


def _blur(st):                         # a label that cannot tell deep or rem from light
    return "light" if st in ("deep", "rem") else st


def test_the_pod_label_keeps_the_lead_until_five_nights_are_compared():
    labels, rows = _nights(4, _blur, lambda st: st)
    pol = ls.build(None, labels=labels, rows=rows)["pod_policy"]
    assert pol["demote"] is False and "4/5" in pol["reason"]


def test_the_pod_label_is_demoted_once_the_estimator_wins_head_to_head():
    labels, rows = _nights(5, _blur, lambda st: st)
    rep = ls.build(None, labels=labels, rows=rows)
    h = rep["head_to_head"]["openvitals"]
    assert h["nights"] == 5 and h["nights_won"] == 5 and h["gain"] > 0.05
    assert rep["pod_policy"]["demote"] is True


def test_a_better_pod_label_keeps_the_lead():
    labels, rows = _nights(6, lambda st: st, _blur)
    rep = ls.build(None, labels=labels, rows=rows)
    assert rep["pod_policy"]["demote"] is False
    assert "keeps the lead" in rep["pod_policy"]["reason"]


def test_demote_pod_label_reads_the_stored_policy():
    conn = sqlite3.connect(":memory:")
    assert ls.demote_pod_label(conn)["demote"] is False          # nothing stored
    ls.run(conn)
    assert ls.demote_pod_label(conn)["demote"] is False


def _controller_night(monkeypatch, demoted, estimator_answers=True, **tun):
    from datetime import datetime, timedelta
    from sleepctl.config import AppConfig
    from sleepctl.controller import controller as ctl_mod, stage_prior as sp
    from sleepctl.controller.controller import SleepController
    from sleepctl.models import ContextRecord, SensorFrame, SleepStage

    def fake(frame, *a, **k):
        if not estimator_answers:
            return None
        return sp.Est(SleepStage.LIGHT, 0.6, "openvitals",
                      {"awake": 0.05, "light": 0.6, "deep": 0.25, "rem": 0.1})
    monkeypatch.setattr(ctl_mod, "estimate_sleep_stage", fake)
    cfg = AppConfig()
    for k, v in tun.items():
        setattr(cfg.tunables, k, v)
    c = SleepController(cfg)
    c.thermal.set_measured_neutral(81.0)
    c.comfort_profile = {"cool_edge_f": 79.0, "warm_edge_f": 84.0, "neutral_f": 81.0}
    c.pod_label_demoted = demoted
    entry, wake = datetime(2026, 12, 6, 23, 0), datetime(2026, 12, 7, 7, 0)
    ctx = ContextRecord(date="2026-12-06", required_wake_time=wake)
    recent, t, last = [], entry, None
    for _ in range(40):
        f = SensorFrame(timestamp=t, stage=SleepStage.REM, heart_rate=55.0, hrv=40.0,
                        respiratory_rate=13.0, movement=0.02, presence=True,
                        data_age_seconds=5.0)
        d = c.decide(f, ctx, recent[-30:], t)
        recent.append(f)
        last = (f, d, c)
        t += timedelta(minutes=1)
    return last


def test_by_default_the_pod_label_still_wins_the_tick(monkeypatch):
    from sleepctl.models import SleepStage
    f, d, c = _controller_night(monkeypatch, demoted=False)
    assert f.stage is SleepStage.REM and c._stage_source == "sensor"
    assert d.log_payload["stage_chain"]["pod_label_demoted"] is False


def test_a_demoted_pod_label_gives_way_to_the_estimator(monkeypatch):
    from sleepctl.models import SleepStage
    f, d, c = _controller_night(monkeypatch, demoted=True)
    assert c._stage_source != "sensor" and c._stage_estimated is True
    assert f.stage is not SleepStage.UNKNOWN
    assert d.log_payload["stage_chain"]["pod_label_demoted"] is True


def test_a_demoted_pod_label_is_kept_when_the_estimator_has_nothing(monkeypatch):
    from sleepctl.models import SleepStage
    f, d, c = _controller_night(monkeypatch, demoted=True, estimator_answers=False)
    assert f.stage is SleepStage.REM and c._stage_source == "sensor"


def test_the_learned_order_can_be_switched_off(monkeypatch):
    from sleepctl.models import SleepStage
    f, d, c = _controller_night(monkeypatch, demoted=True, pod_label_learned_order=False)
    assert f.stage is SleepStage.REM and c._stage_source == "sensor"
