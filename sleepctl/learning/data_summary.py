"""The Data tab's Summary (GET /datacenter/summary, docs/DATA_TAB_V2.md section A).

One read for the first section, the freshness line under every section and every empty state:
last night in a sentence, the few things outside the owner's usual range, what is still waiting
(each with its real cause and, where it can be said honestly, when), and when each source last
delivered. Every part is best effort: one that fails is ``None``, never an error.

Plain words only: short sentences, "HH:MM" times, "7 h 12 min" durations, no jargon. Read-only
and pure apart from reads (the endpoint, not this module, starts the biomarker run). ``now`` is
local and naive so tests are deterministic. Private (values and dates).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

from sleepctl.biomarkers import sources as S
from sleepctl.timing import timed

log = logging.getLogger(__name__)

MAX_NOTABLE = 5
#: A source is "ok" while it delivered within this long (the bed and Watch only record at night).
FRESH_H = 30.0
#: Biomarkers need this many earlier values before a usual range exists (baseline.MIN_BASELINE_N).
USUAL_N = 7
#: Sort scores for the kinds that have no distance from a range (below any outside-range item).
TREND_SCORE, DRIVER_SCORE = 0.9, 0.8
#: Night tiles that a biomarker already reports.
_TILE_TWIN = {"hr_nadir": "nadir_hr", "hrv": "hrv_night_rmssd", "resp": "resp_rate_night"}
_SECTIONS = ("lastNight", "rhythms", "trends", "biomarkers", "drivers")


# ------------------------------------------------------------------ small helpers
def _local_min(t: Optional[float]) -> Optional[str]:
    return None if t is None else datetime.fromtimestamp(t).isoformat(timespec="minutes")


def _hhmm(iso: Optional[str]) -> Optional[str]:
    return iso[11:16] if iso and len(iso) >= 16 else None


def _plural(n: int, one: str, many: Optional[str] = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _when_word(d: str, now: Optional[datetime] = None) -> str:
    return datetime.strptime(d, "%Y-%m-%d").strftime("%d %b").lstrip("0")


def _num(v: float, decimals: int = 1) -> str:
    return f"{v:.{decimals}f}"


def _stamp_unix(s) -> Optional[float]:
    return S.iso_unix(s) if s else None


class _Ctx:
    """What the parts share, each loaded once; a loader that failed fails the same way again."""

    def __init__(self, conn, now: datetime, last_night: Optional[dict]):
        self.conn, self.now, self._last_night = conn, now, last_night
        self._memo: Dict[str, tuple] = {}

    def get(self, name: str, fn: Callable):
        if name not in self._memo:
            try:
                with timed("load." + name):
                    self._memo[name] = (True, fn())
            except Exception as exc:
                self._memo[name] = (False, exc)
        ok, val = self._memo[name]
        if not ok:
            raise val
        return val

    def night(self) -> Optional[str]:
        from sleepctl.learning import night_detail
        return self.get("night", lambda: (night_detail.latest_night(self.conn, self.now.date())
                                          if self._last_night is None
                                          else (self._last_night.get("date")
                                                or night_detail.latest_night(
                                                    self.conn, self.now.date()))))

    def report(self) -> dict:
        from sleepctl.learning import night_detail

        def load():
            if self._last_night is not None:
                return self._last_night
            nd = self.night()
            return night_detail.build(self.conn, nd) if nd else night_detail.empty(None)
        return self.get("report", load)

    def judged(self) -> List[dict]:
        from sleepctl.learning import night_detail
        nd = self.night()
        return self.get("judged", lambda: night_detail.judge(self.conn, self.report(), nd)
                        if nd else [])

    def bio(self) -> dict:
        from sleepctl.biomarkers import engine
        return self.get("bio", lambda: engine.summary(self.conn, today=self.now.date()))

    def bio_state(self) -> tuple:
        from sleepctl.biomarkers import engine
        return self.get("bio_state", lambda: engine._load_state(self.conn))

    def trends(self) -> dict:
        from sleepctl.learning import trends
        return self.get("trends", lambda: trends.build(self.conn, days=30,
                                                       today=self.now.date()))

    def drivers(self) -> dict:
        from sleepctl.learning import drivers
        return self.get("drivers", lambda: drivers.analyse(self.conn, today=self.now.date()))

    def sources(self) -> dict:
        return self.get("sources", lambda: _sources(self))


# ------------------------------------------------------------------ the verdict
def _verdict(ctx: _Ctx) -> Optional[dict]:
    rep = ctx.report()
    return rep.get("verdict") if isinstance(rep, dict) else None


# ------------------------------------------------------------------ notable
def _bio_notable(m: dict, now: datetime) -> Optional[dict]:
    from sleepctl.biomarkers.catalog import BY_KEY, NIGHT_KEYS
    st, lat, base = m.get("status"), m.get("latest"), m.get("baseline") or {}
    if st not in ("high", "low") or not lat or base.get("median") is None:
        return None
    dec = BY_KEY[m["key"]].decimals if m["key"] in BY_KEY else 1
    unit = (" " + m["unit"]) if m.get("unit") and m["unit"] not in ("x",) else ""
    v = lat["value"]
    half = max((base["high"] - base["low"]) / 2.0, 1e-9)
    score = abs(v - base["median"]) / half
    try:
        age = (now.date() - date.fromisoformat(lat["date"])).days
    except Exception:
        age = 99
    if m["key"] in NIGHT_KEYS:
        when = "last night" if age <= 2 else f"on {_when_word(lat['date'], now)}"
    else:
        when = "today" if age == 0 else "yesterday" if age == 1 else f"on {_when_word(lat['date'], now)}"
    good_dir = m.get("good_direction")
    if good_dir in ("higher", "lower"):
        favourable = (st == "high") == (good_dir == "higher")
        tone = "good" if favourable else "attention"
    else:
        tone = "attention"
    text = (f"{_num(v, dec)}{unit} {when}; your usual is {_num(base['low'], dec)} to "
            f"{_num(base['high'], dec)}.")
    return {"score": score, "kind": "biomarker", "key": m["key"], "title": m["name"],
            "text": text, "tone": tone, "open": "biomarker"}


def _night_notable(j: dict) -> dict:
    from sleepctl.learning import night_detail as nd
    unit = j["unit"]
    t = lambda v: nd.tile_text(unit, v)   # noqa: E731
    fav = j["better"] * (1 if j["side"] == "high" else -1)
    tone = "good" if fav > 0 else "attention" if fav < 0 else "info"
    word = "more" if j["side"] == "high" else "less"
    text = f"{t(j['value'])} last night, {word} than usual; your usual is {t(j['low'])} to {t(j['high'])}."
    return {"score": j["dev"], "kind": "night", "key": j["tile"], "title": j["label"],
            "text": text, "tone": tone, "open": "night"}


def _trend_notables(tr: dict) -> List[dict]:
    out = []
    metrics = tr.get("metrics") or {}
    for key in tr.get("order") or []:
        m = metrics.get(key) or {}
        d = m.get("direction")
        if d not in ("improving", "worsening", "rising", "falling"):
            continue
        label = (m.get("label") or key)
        word = {"improving": "has been getting better", "worsening": "has been getting worse",
                "rising": "has been rising", "falling": "has been falling"}[d]
        tone = {"improving": "good", "worsening": "attention"}.get(d, "info")
        out.append({"score": TREND_SCORE, "kind": "trend", "key": key, "title": label,
                    "text": f"{label} {word} over the last 30 days.", "tone": tone,
                    "open": "trend"})
    out.sort(key=lambda e: e["tone"] != "attention")
    return out[:2]


def _driver_notable(dr: dict) -> Optional[dict]:
    for f in dr.get("findings") or []:
        if f.get("sentence"):
            return {"score": DRIVER_SCORE, "kind": "driver", "key": f.get("factor"),
                    "title": f.get("factor_label") or "What moves you", "text": f["sentence"],
                    "tone": "attention" if f.get("worse") else "good", "open": "drivers"}
    return None


def _notable(ctx: _Ctx) -> List[dict]:
    return [{k: v for k, v in e.items() if k != "score"} for e in _notable_scored(ctx)]


def _notable_scored(ctx: _Ctx) -> List[dict]:
    """The notable items with their ``score`` (distance outside the usual range, 1 = its edge),
    most unusual first, at most ``MAX_NOTABLE``."""
    items: List[dict] = []
    bio_keys = set()
    try:
        for m in ctx.bio().get("markers") or []:
            e = _bio_notable(m, ctx.now)
            if e:
                items.append(e)
                bio_keys.add(e["key"])
    except Exception:
        pass
    try:
        for j in ctx.judged():
            if j["side"] and _TILE_TWIN.get(j["tile"]) not in bio_keys:
                items.append(_night_notable(j))
    except Exception:
        pass
    try:
        items += _trend_notables(ctx.trends())
    except Exception:
        pass
    try:
        e = _driver_notable(ctx.drivers())
        if e:
            items.append(e)
    except Exception:
        pass
    items.sort(key=lambda e: -e["score"])
    return items[:MAX_NOTABLE]


# ------------------------------------------------------------------ in range
def _in_range(ctx: _Ctx) -> Optional[dict]:
    ms = [m for m in ctx.bio().get("markers") or [] if m.get("status") in ("normal", "high", "low")]
    if not ms:
        return None
    return {"count": sum(1 for m in ms if m["status"] == "normal"), "of": len(ms)}


# ------------------------------------------------------------------ waiting
def _classify(reason: str) -> tuple:
    """(group id, why, when) for the engine's reason a biomarker has no usual range or value."""
    r = (reason or "").lower()
    if "earlier values" in r or "earlier nights" in r:
        return "usual", None, None
    if "of the last 7 days with hourly step data" in r:
        return ("steps", "They need hourly step counts on 5 of the last 7 days. Your iPhone "
                "sends them.", None)
    if "pairs of consecutive recorded nights" in r or "free and" in r or "of the last 7 nights" in r:
        return ("nights", "They need more recorded nights in a row.", None)
    if "workout" in r:
        return ("workout", "They need a workout of 10 minutes or more that lifts your heart rate "
                "to 100 beats a minute.", None)
    if "heart rate in" in r or "daytime heart rate" in r:
        return ("daytime_hr", "They need heart rate readings through most of the day from your "
                "Watch.", "After a day with the Watch on.")
    if ("beat" in r or "clean" in r or "anchors" in r or "breathing waveform" in r
            or "hrv" in r):
        return ("beats", "They need beat-by-beat heart data from a night with the Watch on, "
                "and none has been recorded yet.", "After your next night with the Watch on.")
    if "main sleep episode" in r:
        return ("episode", "They need a night of at least 2 hours of sleep, and none is "
                "recorded yet.", "After your next night.")
    if r.startswith("error"):
        return ("error", "They stopped with an error (" + r.split(":", 1)[-1].strip() + ").",
                "It retries by itself.")
    if "no value in the last" in r:
        return "old", "Their newest value is more than 30 days old.", None
    if "apple" in r or "spo2" in r or r.startswith("no ") or "reading" in r:
        return ("apple", "Apple Health has not sent these readings yet. They come from the "
                "Watch or iPhone.", "When Apple Health sends them.")
    return "other", "There is not enough data yet.", None


def _usual_have(reason: str) -> int:
    import re
    m = re.search(r"\(have (\d+)\)", reason or "")
    return int(m.group(1)) if m else 0


def _waiting_biomarkers(ctx: _Ctx) -> List[dict]:
    ms = ctx.bio().get("markers") or []
    waiting = [m for m in ms if m.get("status") == "insufficient"]
    if not waiting:
        return []
    never = ctx.bio_state()[0] is None
    if never:
        s = _bio_section_pending(ctx)
        return [{"what": _plural(len(waiting), "biomarker"), "keys": [m["key"] for m in waiting],
                 "why": s["why"], "when": s["when"]}]
    groups: Dict[str, dict] = {}
    for m in waiting:
        reason = m.get("insufficient_reason") or ""
        gid, why, when = _classify(reason)
        g = groups.setdefault(gid, {"keys": [], "why": why, "when": when, "have": []})
        g["keys"].append(m["key"])
        if gid == "usual":
            g["have"].append(_usual_have(reason))
    out = []
    for gid, g in groups.items():
        if gid == "usual":
            have = g["have"]
            lo_, hi_ = min(have), max(have)
            you = f"you have {hi_}" if lo_ == hi_ else f"you have {lo_} to {hi_}"
            g["why"] = (f"They need {USUAL_N} earlier readings from the same source to learn "
                        f"your usual; {you}.")
            g["when"] = ("In about " + _plural(max(1, USUAL_N - hi_), "day") + ".")
        name = None
        if len(g["keys"]) == 1:
            from sleepctl.biomarkers.catalog import BY_KEY
            name = BY_KEY[g["keys"][0]].name if g["keys"][0] in BY_KEY else None
        why = g["why"]
        if len(g["keys"]) == 1:      # "They need" -> "It needs"
            for a, b in (("They need ", "It needs "), ("They stopped", "It stopped"),
                         ("Their newest", "Its newest"), ("these readings", "this reading")):
                why = why.replace(a, b)
        out.append({"what": name or _plural(len(g["keys"]), "biomarker"), "keys": g["keys"],
                    "why": why, "when": g["when"]})
    out.sort(key=lambda w: -len(w["keys"]))
    return out


def _waiting(ctx: _Ctx) -> List[dict]:
    out: List[dict] = []
    try:
        out += _waiting_biomarkers(ctx)
    except Exception:
        pass
    try:
        secs = ctx.get("sections", lambda: _sections(ctx))
    except Exception:
        secs = {}
    names = {"lastNight": "Last night", "rhythms": "Rhythms", "trends": "Trends",
             "drivers": "What moves you"}
    for k, label in names.items():
        s = (secs or {}).get(k)
        if s and s.get("state") != "ready" and s.get("why"):
            out.append({"what": label, "keys": [k], "why": s["why"], "when": s.get("when")})
    return out


# ------------------------------------------------------------------ sources
def _scalar(conn, sql: str, args: tuple = ()):
    try:
        r = conn.execute(sql, args).fetchone()
        return r[0] if r else None
    except Exception:
        return None


def _ok(t: Optional[float], now: datetime) -> bool:
    return t is not None and 0 <= now.timestamp() - t <= FRESH_H * 3600


def _health_source(ctx: _Ctx) -> dict:
    conn, now = ctx.conn, ctx.now
    top = S.utc_iso(now.timestamp())
    since3 = S.utc_iso(now.timestamp() - 3 * 86400)
    since24 = S.utc_iso(now.timestamp() - 86400)
    t = None
    # when the last upload arrived; stamps that are not times (a test's tag) are skipped
    for sql in ("SELECT MAX(received) FROM apple_health WHERE ts >= ? AND ts <= ? AND "
                "received LIKE '2%'",
                "SELECT MAX(received) FROM health_sleep WHERE start >= ? AND start <= ? AND "
                "received LIKE '2%'"):
        r = _stamp_unix(_scalar(conn, sql, (since3, top)))
        if r is not None and r <= now.timestamp() + 60:
            t = r if t is None else max(t, r)
    if t is None:      # nothing says when it arrived: when the newest reading was taken
        t = _stamp_unix(_scalar(conn, "SELECT MAX(ts) FROM apple_health WHERE ts <= ?", (top,)))
    n24 = _scalar(conn, "SELECT COUNT(*) FROM apple_health WHERE ts >= ? AND ts <= ?",
                  (since24, top)) or 0
    return {"last_received": _local_min(t), "points_24h": int(n24), "ok": _ok(t, now)}


def _bed_source(ctx: _Ctx) -> dict:
    conn, now = ctx.conn, ctx.now
    nd = _scalar(conn, "SELECT MAX(night_date) FROM raw_samples")
    t = None
    if nd:
        t = _stamp_unix(_scalar(conn, "SELECT MAX(COALESCE(sample_ts, ts)) FROM raw_samples "
                                "WHERE night_date = ?", (nd,)))
    if t is None:
        try:
            from sleepctl.learning.night_metrics import eight_sessions
            ends = [s["end"] for s in eight_sessions(
                conn, (now.date() - timedelta(days=3)).isoformat()) if s["end"] <= now.timestamp()]
            t = max(ends) if ends else None
        except Exception:
            t = None
    return {"last_sample": _local_min(t), "ok": _ok(t, now)}


def _watch_source(ctx: _Ctx) -> dict:
    conn, now = ctx.conn, ctx.now
    top = S.utc_iso(now.timestamp())
    since7 = S.utc_iso(now.timestamp() - 7 * 86400)
    cands = [_stamp_unix(_scalar(conn, "SELECT ts FROM sensor_samples ORDER BY id DESC LIMIT 1")),
             _stamp_unix(_scalar(conn, "SELECT MAX(ts) FROM apple_health WHERE metric = "
                                 "'heart_rate' AND ts >= ? AND ts <= ?", (since7, top)))]
    cands = [c for c in cands if c is not None and c <= now.timestamp() + 60]
    t = max(cands) if cands else None
    return {"last_seen": _local_min(t), "ok": _ok(t, now)}


def _bio_source(ctx: _Ctx) -> dict:
    from sleepctl.biomarkers import engine
    from sleepctl.biomarkers.catalog import MARKERS
    ts, state = ctx.bio_state()
    err = (state or {}).get("last_error")
    running = engine._running.locked()
    if running:
        st = "running"
    elif err:
        st = "failed"
    elif ts is None:
        st = "pending"
    else:
        st = "ready"
    try:
        with_data = sum(1 for m in ctx.bio().get("markers") or [] if m.get("latest"))
    except Exception:
        with_data = 0
    last = None
    if ts:
        u = _stamp_unix(ts)
        last = _local_min(u)
    return {"last_run": last, "state": st, "error": str(err)[:80] if err else None,
            "with_data": with_data, "of": len(MARKERS)}


def _drivers_source(ctx: _Ctx) -> dict:
    from sleepctl.learning import smalln
    dr = ctx.drivers()
    ready = bool(dr.get("comparisons")) or bool(dr.get("findings"))
    return {"state": "ready" if ready else "pending", "nights": int(dr.get("nights") or 0),
            "needed": 2 * smalln.MIN_N}


def _part(fn: Callable, ctx: _Ctx):
    try:
        with timed("part." + getattr(fn, "__name__", "?").strip("<>_")):
            return fn(ctx)
    except Exception as exc:
        log.debug("data summary part failed: %s", type(exc).__name__)
        return None


def _sources(ctx: _Ctx) -> dict:
    return {"health": _part(_health_source, ctx), "bed": _part(_bed_source, ctx),
            "watch": _part(_watch_source, ctx), "biomarkers": _part(_bio_source, ctx),
            "drivers": _part(_drivers_source, ctx)}


# ------------------------------------------------------------------ sections
def _last_at(*isos) -> Optional[str]:
    vals = [i for i in isos if i]
    return max(vals) if vals else None


def _from_label(health: bool, bed: bool) -> Optional[str]:
    return " + ".join(x for x, on in (("Watch", health), ("bed", bed)) if on) or None


def _bio_section_pending(ctx: _Ctx) -> dict:
    """The biomarkers section's state while nothing has been worked out yet."""
    h = (ctx.sources() or {}).get("health") or {}
    last = h.get("last_received")
    if last:
        today = ctx.now.date().isoformat()
        when_ = (f"last at {_hhmm(last)}" if last[:10] == today else
                 f"last on {_when_word(last[:10], ctx.now)} at {_hhmm(last)}")
        return {"state": "pending",
                "why": f"Apple Health data is arriving ({when_}). Biomarkers are worked out each "
                       "morning and when you open this tab.",
                "when": "Within a few minutes."}
    return {"state": "pending",
            "why": "No Apple Health data has reached the box yet, and biomarkers need it.",
            "when": "After the first upload from your iPhone."}


def _sections(ctx: _Ctx) -> dict:
    src = ctx.sources() or {}
    h, b = src.get("health") or {}, src.get("bed") or {}
    health_on, bed_on = bool(h.get("last_received")), bool(b.get("last_sample"))
    newest = _last_at(h.get("last_received"), b.get("last_sample"))
    both = _from_label(health_on, bed_on)
    out: Dict[str, Optional[dict]] = {}

    # last night
    def last_night() -> dict:
        rep = ctx.report()
        has = bool(rep.get("date")) and (rep.get("source") is not None
                                         or rep.get("asleep_min") is not None)
        if not has:
            return {"state": "pending",
                    "why": "No night is recorded yet. The bed and your Watch each add one after "
                           "a night's sleep.",
                    "when": "After tomorrow morning's close-out.", "updated": None, "from": None}
        end = (rep.get("in_bed") or {}).get("end")
        used = set((rep.get("stage_source_mix") or {}).keys())
        used |= {(rep.get(k) or {}).get("source") for k in ("hr", "hrv", "resp")}
        watch = bool(used & {"apple", "apple_sdnn", "consensus"})
        bed = bool(used & {"ours", "eightsleep", "consensus"})
        return {"state": "ready", "why": None, "when": None, "updated": end or newest,
                "from": _from_label(watch, bed) or both}
    out["lastNight"] = _part(lambda c: last_night(), ctx)

    # rhythms
    def rhythms() -> dict:
        has_apple = bool(_scalar(ctx.conn, "SELECT 1 FROM apple_health WHERE metric IN "
                                 "('heart_rate', 'steps_hourly', 'time_in_daylight') LIMIT 1"))
        has_bed = bool(_scalar(ctx.conn, "SELECT 1 FROM raw_samples LIMIT 1"))
        if not (has_apple or has_bed):
            return {"state": "pending",
                    "why": "No hourly readings have reached the box yet. Heart rate, steps and "
                           "daylight come from Apple Health; temperatures from the bed.",
                    "when": "After the first night of readings.", "updated": None, "from": None}
        return {"state": "ready", "why": None, "when": None, "updated": newest,
                "from": _from_label(has_apple, has_bed)}
    out["rhythms"] = _part(lambda c: rhythms(), ctx)

    # trends
    def trends() -> dict:
        tr = ctx.trends()
        if not tr.get("metrics_with_data"):
            return {"state": "pending",
                    "why": "No nights are recorded yet, so there is nothing to compare.",
                    "when": "After tomorrow morning's close-out.", "updated": None, "from": None}
        return {"state": "ready", "why": None, "when": None, "updated": newest, "from": both}
    out["trends"] = _part(lambda c: trends(), ctx)

    # biomarkers
    def biomarkers() -> dict:
        bs = src.get("biomarkers") or _bio_source(ctx)
        base = {"updated": bs.get("last_run"), "from": both}
        if bs["state"] == "failed":
            return dict(base, state="failed", when=None,
                        why=f"The biomarker job stopped: {bs['error']}. It retries by itself.")
        if bs["state"] == "running":
            return dict(base, state="pending", when="Within a few minutes.",
                        why="The biomarker job is running now.")
        if bs["state"] == "pending":
            return dict(base, **_bio_section_pending(ctx))
        if not bs["with_data"]:
            return dict(base, state="pending", when=None,
                        why="The biomarker job ran, but no biomarker has a value yet. They need "
                            "heart and breathing readings from a night with the Watch on.")
        return dict(base, state="ready", why=None, when=None)
    out["biomarkers"] = _part(lambda c: biomarkers(), ctx)

    # what moves you
    def drivers() -> dict:
        d = src.get("drivers") or _drivers_source(ctx)
        base = {"updated": newest, "from": "Your nights and daily log"}
        if d["state"] == "ready":
            return dict(base, state="ready", why=None, when=None)
        left = max(1, d["needed"] - d["nights"])
        return dict(base, state="pending",
                    why=f"It compares nights with and without each habit, and needs "
                        f"{d['needed']} nights; you have {d['nights']}.",
                    when=f"In about {_plural(left, 'night')}.")
    out["drivers"] = _part(lambda c: drivers(), ctx)
    return out


# ------------------------------------------------------------------ build
def build(repo_or_conn, now: Optional[datetime] = None,
          last_night: Optional[dict] = None) -> dict:
    """The summary (docs/DATA_TAB_V2.md A). ``repo_or_conn``: a Repo (its ``.conn``) or a
    connection. ``last_night``: the last-night report the caller already built (else built
    here). Never raises: a part that fails is ``None``."""
    from sleepctl.learning import night_metrics
    with night_metrics.shared():
        return _build(repo_or_conn, now, last_night)


def _build(repo_or_conn, now: Optional[datetime], last_night: Optional[dict]) -> dict:
    conn = getattr(repo_or_conn, "conn", repo_or_conn)
    now = (now or datetime.now()).replace(second=0, microsecond=0)
    ctx = _Ctx(conn, now, last_night)

    def part(fn):
        return _part(fn, ctx)
    night = part(lambda c: c.night())
    out = {"generated": now.isoformat(timespec="minutes"), "night": night,
           "verdict": part(_verdict), "notable": part(_notable), "in_range": part(_in_range),
           "waiting": None, "sources": part(lambda c: c.sources()),
           "sections": part(lambda c: c.get("sections", lambda: _sections(c)))}
    out["waiting"] = part(_waiting)
    return out


__all__ = ["build", "MAX_NOTABLE"]
