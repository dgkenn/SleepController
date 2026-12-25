"""The Polar armband as an AUTOMATIC BACKUP for the Watch (docs/NO_WATCH.md).

Until now the armband was all or nothing: ``SLEEPCTL_VERITY=1`` in a file only the owner edits,
and while it was on its samples won against the Watch's. This module makes it a runtime setting
(``settings_kv`` ``verity_backup``): ``auto`` (the default, the owner's choice 2026-12-25)
or ``off`` (only when somebody chose it).

In ``auto`` the forwarder runs (the watchdog launches it when ``.run/verity.auto`` exists; this
module keeps that file in step with the setting) but its samples are USED only while the Watch has
no fresh heart rate. They are never fused with the Watch's as if one device: the live cardiac
channel is one writer at a time, and history rows keep their ``source``.

Hysteresis, so the two never flap:

* take over: no worn Watch heart rate for ``WATCH_FRESH_S`` (150 s), and at least ``HOLDOFF_S``
  (300 s) since the last hand-back;
* hand back: the Watch is back, meaning ``RETURN_SAMPLES`` (3) worn heart-rate samples inside
  ``RETURN_WINDOW_S`` (120 s). One stray sample is not "back" (the Watch sends batches).

While on standby the armband's samples are dropped at ``services.ingest_hr`` (nothing stored,
nothing published); its link and battery reports still go through. Only the armband
(``source == "verity"``, or an unnamed heart-rate broadcaster the forwarder picked up,
``ble_hr``) is gated, and only in ``auto``. A backup band nobody is wearing is not a fault:
:func:`backup_only` keeps its checks and notifications quiet.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

MODES = ("off", "auto")
MODE_KV = "verity_backup"
STATE_KV = "verity_backup_state"
RUN_FILE = "verity.auto"

WATCH_FRESH_S = 150.0
RETURN_SAMPLES = 3
RETURN_WINDOW_S = 120.0
HOLDOFF_S = 300.0
_SEEN_EVERY_S = 30.0


def _kv(repo, key):
    try:
        row = repo.conn.execute("SELECT value FROM settings_kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None
    except Exception:
        return None


def _put(repo, key, value) -> None:
    repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, json.dumps(value)))
    repo.conn.commit()


def get_mode(repo) -> str:
    v = _kv(repo, MODE_KV)
    return v if v in MODES else "auto"


def backup_only(run_dir: Optional[str] = None) -> bool:
    """The forwarder is running only as the backup (``SLEEPCTL_VERITY`` did not switch the band
    on): not wearing or charging it is normal."""
    from app.diagnostics import strap_enabled
    path = os.path.join(run_dir, RUN_FILE) if run_dir else _run_file()
    return os.path.exists(path) and not strap_enabled()


def standing_by(repo) -> bool:
    """Backup only, and not the source right now: nothing about it is worth a notification."""
    return backup_only() and not (_kv(repo, STATE_KV) or {}).get("active")


def _run_file() -> str:
    from app import bridge
    return os.path.join(bridge.run_dir(), RUN_FILE)


def sync_file(repo) -> None:
    """Make ``.run/verity.auto`` exist exactly when the setting is ``auto`` (the watchdog reads
    it, like ``.run/readonly``). Never raises."""
    try:
        path = _run_file()
        if get_mode(repo) == "auto":
            if not os.path.exists(path):
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("armband backup: auto\n")
        elif os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


def set_mode(repo, mode: str) -> str:
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    _put(repo, MODE_KV, mode)
    if mode == "off":
        _put(repo, STATE_KV, {"active": False})
    sync_file(repo)
    return mode


def _watch_fresh(repo, now: datetime):
    """``(count within RETURN_WINDOW_S, count within WATCH_FRESH_S)`` of worn Watch heart-rate
    rows. ts is stored UTC iso, so string comparison orders it."""
    try:
        cut_fresh = (now - timedelta(seconds=WATCH_FRESH_S)).astimezone(timezone.utc).isoformat()
        cut_ret = (now - timedelta(seconds=RETURN_WINDOW_S)).astimezone(timezone.utc).isoformat()
        rows = repo.conn.execute(
            "SELECT ts FROM sensor_samples WHERE source='apple_watch' AND hr IS NOT NULL "
            "AND COALESCE(not_worn,0)=0 AND ts >= ? ORDER BY ts DESC LIMIT 50",
            (cut_fresh,)).fetchall()
        ts = [r[0] for r in rows]
        return sum(1 for t in ts if t >= cut_ret), len(ts)
    except Exception:
        return 0, 0


def gate(repo, source: str, now: Optional[datetime] = None) -> dict:
    """``{"use": bool, "state": "off" | "standby" | "backup"}`` for one incoming sample of
    ``source``. Updates the hysteresis state. Never raises; any failure means "use it" (the
    behaviour from before this feature)."""
    now = now or datetime.now(timezone.utc)
    try:
        if source not in ("verity", "ble_hr") or get_mode(repo) != "auto":
            return {"use": True, "state": "off"}
        st = _kv(repo, STATE_KV) or {}
        active = bool(st.get("active"))
        in_return, in_fresh = _watch_fresh(repo, now)
        t_iso = now.astimezone(timezone.utc).isoformat()
        if active:
            if in_return >= RETURN_SAMPLES:
                st = {"active": False, "handed_back": t_iso, "last_seen": st.get("last_seen")}
                _put(repo, STATE_KV, st)
                active = False
        elif in_fresh == 0:
            hb = st.get("handed_back")
            held = True
            if hb:
                try:
                    held = ((now - datetime.fromisoformat(hb)).total_seconds() >= HOLDOFF_S)
                except Exception:
                    held = True
            if held:
                st = {"active": True, "since": t_iso, "handed_back": hb,
                      "last_seen": st.get("last_seen")}
                _put(repo, STATE_KV, st)
                active = True
        _note_seen(repo, st, now)
        return {"use": active, "state": "backup" if active else "standby"}
    except Exception:
        return {"use": True, "state": "off"}


def _note_seen(repo, st: dict, now: datetime) -> None:
    """Remember when the armband last sent (at most every 30 s), so the status can say it is
    healthy on standby."""
    try:
        last = st.get("last_seen")
        if last and (now - datetime.fromisoformat(last)).total_seconds() < _SEEN_EVERY_S:
            return
        st = dict(st)
        st["last_seen"] = now.astimezone(timezone.utc).isoformat()
        _put(repo, STATE_KV, st)
    except Exception:
        pass


def state(repo, now: Optional[datetime] = None) -> dict:
    """What /status and the settings screen show: ``{"mode", "state", "since", "last_seen",
    "seen_age_s"}``; state is off / standby / backup (``off`` when the setting is off)."""
    now = now or datetime.now(timezone.utc)
    mode = get_mode(repo)
    st = _kv(repo, STATE_KV) or {}
    out = {"mode": mode, "state": "off", "since": None, "last_seen": st.get("last_seen"),
           "seen_age_s": None}
    if mode == "auto":
        out["state"] = "backup" if st.get("active") else "standby"
        out["since"] = st.get("since") if st.get("active") else st.get("handed_back")
    try:
        if st.get("last_seen"):
            out["seen_age_s"] = round(
                (now - datetime.fromisoformat(st["last_seen"])).total_seconds(), 1)
    except Exception:
        pass
    return out
