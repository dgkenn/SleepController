"""Which sensors covered a night, minute by minute: the Apple Watch, the nightstand phone, or
nothing. Fix #5 (2026-12-15): the Watch streamed only 01:37-06:28 of a 23:00-07:21 night and
nothing said so. Read by the night export (``night_export.build_night_export``), the morning
card (``services.morning_card``) and the morning report.

  watch          a worn Watch window (``/watch/ingest``): actigraphy or a heart-rate row from
                 ``apple_watch`` that is not marked not worn
  watch_off_wrist  the Watch sent windows but said it was off the wrist
  phone          the nightstand phone (ios/App/NightstandMonitor.swift): its 1 Hz loudness or
                 sonar chunks (``/signals/ingest``, source ``iphone``) or its labelled events
                 (``/nightstand/ingest``)
  sonar          the phone's sonar breathing (a subset of phone)
  neither        a minute of the night with no Watch and no phone

The night is the session's span in ``raw_samples`` (controller not idle). Never raises.
"""

from __future__ import annotations

from datetime import datetime, timezone

WATCH_SOURCE = "apple_watch"
PHONE_SOURCE = "iphone"
#: A stretch without the Watch at least this long is listed as a gap.
GAP_MIN = 10
MAX_GAPS = 8


def _unix(ts) -> float | None:
    """An ISO stamp as unix seconds (a naive stamp is local time, like ``raw_samples.ts``)."""
    try:
        return datetime.fromisoformat(str(ts)).timestamp()
    except Exception:
        return None


def _iso_utc(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def _local_hhmm(minute: int) -> str:
    return datetime.fromtimestamp(minute * 60).strftime("%H:%M")


def night_span(conn, night_date: str) -> tuple[float, float] | None:
    """(start, end) unix seconds of the night's session: the first and last ``raw_samples`` row
    with the controller running, else of all its rows; None without any."""
    for sql in ("SELECT MIN(ts), MAX(ts) FROM raw_samples WHERE night_date = ? AND "
                "controller_state IS NOT NULL AND LOWER(controller_state) NOT IN ('idle', '')",
                "SELECT MIN(ts), MAX(ts) FROM raw_samples WHERE night_date = ?"):
        try:
            row = conn.execute(sql, (str(night_date),)).fetchone()
        except Exception:
            continue
        if row and row[0] and row[1]:
            lo, hi = _unix(row[0]), _unix(row[1])
            if lo is not None and hi is not None and hi > lo:
                return lo, hi
    return None


def _iso_minutes(conn, sql: str, args: tuple, lo: float, hi: float) -> set:
    out = set()
    try:
        for (ts,) in conn.execute(sql, args):
            t = _unix(ts)
            if t is not None and lo <= t <= hi:
                out.add(int(t // 60))
    except Exception:
        pass
    return out


def _chunk_minutes(conn, kinds: tuple, lo: float, hi: float) -> set:
    """Minutes covered by the phone's signal chunks of these kinds (each spans n/channels/rate)."""
    out = set()
    try:
        rows = conn.execute(
            "SELECT t0, rate_hz, channels, n FROM signal_chunks WHERE source = ? AND kind IN (%s) "
            "AND t0 >= ? AND t0 <= ?" % ",".join("?" * len(kinds)),
            (PHONE_SOURCE, *kinds, lo - 3600, hi)).fetchall()
    except Exception:
        return out
    for t0, rate, ch, n in rows:
        try:
            t0, rate, ch, n = float(t0), float(rate or 0), int(ch or 1), int(n or 0)
        except (TypeError, ValueError):
            continue
        if rate <= 0 or n <= 0:
            continue
        a, b = max(t0, lo), min(t0 + n / max(ch, 1) / rate, hi)
        m = int(a // 60)
        while m * 60 <= b:
            out.add(m)
            m += 1
    return out


def coverage(conn, lo: float, hi: float) -> dict:
    """Minutes of [lo, hi] (unix s) covered by the Watch, the phone, both, neither."""
    lo_iso, hi_iso = _iso_utc(lo - 60), _iso_utc(hi + 60)
    night = set(range(int(lo // 60), int(hi // 60) + 1))
    watch = _iso_minutes(conn, "SELECT ts FROM actigraphy WHERE source = ? AND ts >= ? AND ts <= ?",
                         (WATCH_SOURCE, lo_iso, hi_iso), lo, hi)
    watch |= _iso_minutes(conn, "SELECT ts FROM sensor_samples WHERE source = ? AND ts >= ? AND "
                                "ts <= ? AND COALESCE(not_worn, 0) = 0",
                          (WATCH_SOURCE, lo_iso, hi_iso), lo, hi)
    off_wrist = _iso_minutes(conn, "SELECT ts FROM sensor_samples WHERE source = ? AND ts >= ? "
                                   "AND ts <= ? AND not_worn = 1",
                             (WATCH_SOURCE, lo_iso, hi_iso), lo, hi) - watch
    sonar = _chunk_minutes(conn, ("sonar",), lo, hi)
    phone = _chunk_minutes(conn, ("audio_level", "sonar"), lo, hi)
    phone |= _iso_minutes(conn, "SELECT ts FROM night_events WHERE source = ? AND ts >= ? AND "
                                "ts <= ?", (PHONE_SOURCE, lo_iso, hi_iso), lo, hi)
    watch &= night
    phone &= night
    sonar &= night
    off_wrist &= night
    neither = night - watch - phone
    total = len(night)
    # stretches without the Watch, longest first, with what (if anything) covered them
    gaps = []
    run: list = []
    for m in sorted(night) + [None]:
        if m is not None and m not in watch:
            run.append(m)
            continue
        if len(run) >= GAP_MIN:
            covered = sum(1 for x in run if x in phone)
            gaps.append({"from": _local_hhmm(run[0]), "to": _local_hhmm(run[-1] + 1),
                         "min": len(run), "phone_min": covered,
                         "covered_by": ("phone" if covered >= 0.8 * len(run)
                                        else "nothing" if covered == 0 else "partly phone")})
        run = []
    gaps.sort(key=lambda g: -g["min"])
    return {
        "start": datetime.fromtimestamp(lo).isoformat(timespec="minutes"),
        "end": datetime.fromtimestamp(hi).isoformat(timespec="minutes"),
        "total_min": total,
        "watch_min": len(watch),
        "watch_off_wrist_min": len(off_wrist),
        "phone_min": len(phone),
        "phone_only_min": len(phone - watch),
        "sonar_min": len(sonar),
        "neither_min": len(neither),
        "watch_pct": round(100.0 * len(watch) / total, 1) if total else None,
        "gaps": gaps[:MAX_GAPS],
    }


def for_night(conn, night_date: str) -> dict | None:
    """``coverage`` over the night's session span, or None when the night has no samples."""
    try:
        span = night_span(conn, night_date)
        return coverage(conn, *span) if span else None
    except Exception:
        return None


def sentence(cov: dict | None) -> str | None:
    """One line for the morning when the Watch missed a real part of the night, else None."""
    if not cov or not cov.get("total_min") or cov["total_min"] < 60:
        return None
    missed = cov["total_min"] - cov["watch_min"]
    if missed < 15:
        return None

    def h(m: int) -> str:
        return f"{m / 60:.1f} h" if m >= 60 else f"{m} min"

    out = f"The Watch measured {h(cov['watch_min'])} of the {h(cov['total_min'])} night"
    bits = []
    if cov.get("phone_only_min"):
        bits.append(f"the phone covered {h(cov['phone_only_min'])} of the rest")
    if cov.get("neither_min"):
        bits.append(f"nothing measured {h(cov['neither_min'])}")
    if cov.get("watch_off_wrist_min"):
        bits.append(f"it was off the wrist for {h(cov['watch_off_wrist_min'])}")
    if bits:
        out += "; " + ", ".join(bits)
    gaps = [g for g in cov.get("gaps") or [] if g.get("covered_by") != "phone"]
    if gaps:
        g = gaps[0]
        out += f" (longest gap {g['from']}-{g['to']})"
    return out + "."
