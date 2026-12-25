"""A personal stager that passes its gate must actually supply the live label, even over the
Pod's label, and hand back when it later fails. Synthetic model."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

np = pytest.importorskip("numpy")

from sleepctl.config import AppConfig
from sleepctl.controller.controller import SleepController
from sleepctl.ml import personal_stager as ps
from sleepctl.models import SensorFrame, SleepStage
from sleepctl.storage.repository import Repository

T0 = datetime(2026, 11, 3, 23, 0, 0)


@pytest.fixture(autouse=True)
def _clean():
    ps.set_live_model(None)
    yield
    ps.set_live_model(None)


def _model(stage):
    """A really fitted model that always says ``stage``."""
    X = np.full((40, len(ps.FEATURE_NAMES)), 1.0)
    y = np.full(40, ps.CLASSES.index(stage), dtype=int)
    return ps.fit_model(X, y, ps.FEATURE_NAMES)


def _tick(c, i):
    f = SensorFrame(timestamp=T0 + timedelta(minutes=i), heart_rate=60.0, presence=True,
                    stage=SleepStage.LIGHT, stage_confidence=0.9, movement=0.0, data_age_seconds=1.0)
    c.decide(f, None, [], f.timestamp)
    return f


def _store(repo, enabled, stage="rem"):
    ps._kv_set(repo.conn, {"enabled": enabled, "model": _model(stage)})
    ps.refresh_live_model(repo.conn)


def test_an_enabled_model_leads_and_hands_back(tmp_path):
    repo = Repository(str(tmp_path / "p.db"))
    c = SleepController(AppConfig())
    _store(repo, False)
    assert _tick(c, 0).stage is SleepStage.LIGHT            # shadow: the Pod's label stays
    _store(repo, True)
    f = _tick(c, 1)
    assert str(getattr(f, "stage_source", "")).startswith("personal"), f.stage
    _store(repo, False)                                     # it later fails its gate
    f = _tick(c, 2)
    assert f.stage is SleepStage.LIGHT and not str(getattr(f, "stage_source", "") or "")


def test_once_leading_it_is_still_compared_with_the_chain_not_itself(tmp_path):
    """Else the night after it takes over it scores zero gain against its own labels and
    switches itself off."""
    repo = Repository(str(tmp_path / "p.db"))
    ps.ensure_schema(repo.conn)
    labels = {}
    for i in range(130):
        t = T0 + timedelta(seconds=30 * i)
        ps.log_epoch(repo.conn, night_date="2026-11-03", now_unix=t.timestamp(),
                     ts_local=t.isoformat(), feats={n: 1.0 for n in ps.FEATURE_NAMES if not n.startswith("pod_stage_")},
                     sources={"openvitals": "deep"}, final_stage="rem", final_source="personal",
                     final_conf=0.6, estimator_ran=True, personal=("rem", 0.6),
                     personal_live=True)
        labels[t.timestamp()] = "rem"
    [night] = ps.training_nights(repo.conn, labels)
    assert set(night["live"]) == {"deep"}


def test_a_marker_sets_the_live_label_awake_for_its_window():
    c = SleepController(AppConfig())
    _tick(c, 0)
    c.note_marker(T0 + timedelta(minutes=1))
    f = _tick(c, 1)
    assert f.stage is SleepStage.AWAKE and str(f.stage_source).endswith("+marker")
    assert _tick(c, 5).stage is SleepStage.LIGHT
