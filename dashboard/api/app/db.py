"""Dashboard database layer.

Reuses the sleepctl SQLite database (same file) so the dashboard reads/writes the exact same
dataset the controller does. Adds the dashboard-only tables (users, sessions, notes, alerts,
settings, runtime_state, commands, data_sync, push_subscriptions) on top of the sleepctl
schema. ``Repository`` (from sleepctl) is used for all sleep-data reads.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Callable, Optional

from sleepctl.storage import schema as engine_schema
from sleepctl.storage.repository import Repository

from app.config import settings

_DASHBOARD_DDL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT DEFAULT 'owner',
    created TEXT
);
-- The WAKE REVIEW: what the sleeper says about the night, filled in the moment they end the
-- session. Two things nothing else can supply: how the night actually FELT (every learner
-- otherwise scores itself), and a verdict on each awakening the detector believes it found.
-- A confirmed one is a declared-awake instant exactly like a marker gesture; a denied one is
-- a declared-ASLEEP instant at a moment the detector called wake, which is the only source of
-- false-alarm evidence the system has ever had.
CREATE TABLE IF NOT EXISTS wake_review (
    night_date TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    rested INTEGER,            -- 1..5, 5 = fully rested
    temperature TEXT,          -- too_cold | bit_cold | right | bit_warm | too_warm
    onset_feel TEXT,           -- fast | normal | slow
    note TEXT,
    verdicts TEXT              -- JSON [{"ts","verdict"}] verdict: yes | no | unsure
);
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,
    text TEXT,
    created TEXT
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    type TEXT,
    severity TEXT,
    message TEXT,
    acknowledged INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS settings_kv (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS settings_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT, key TEXT, old_value TEXT, new_value TEXT
);
-- Singleton live snapshot written by the control daemon, read by the API/SSE.
CREATE TABLE IF NOT EXISTS runtime_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    updated TEXT,
    state TEXT, objective TEXT, mode TEXT,
    target_temp_f REAL, bed_temp_f REAL, room_temp_f REAL,
    stage TEXT, confidence REAL,
    target_level INTEGER, daemon_alive INTEGER,
    extra TEXT
);
-- Override queue: API enqueues, daemon applies on its next tick.
CREATE TABLE IF NOT EXISTS commands (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT, type TEXT, payload TEXT,
    status TEXT DEFAULT 'pending', applied_ts TEXT
);
CREATE TABLE IF NOT EXISTS data_sync (
    source TEXT PRIMARY KEY,
    last_sync TEXT, status TEXT, message TEXT
);
-- Singleton: latest phone/independent-sensor sample (iPhone accelerometer → BCG-derived
-- HR/HRV/movement). API writes it from /bcg/ingest; the daemon's BridgeWearableSource reads it.
CREATE TABLE IF NOT EXISTS live_sensor (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    updated TEXT, hr REAL, hrv REAL, movement REAL, source TEXT
);
-- Singleton: latest DEDICATED cardiac sample from a separate BLE HR sensor (e.g. a Polar Verity
-- Sense armband forwarded by scripts/verity_forwarder.py). Kept SEPARATE from live_sensor so the
-- Verity's authoritative HR/HRV and the iPhone accelerometer's movement never clobber each other:
-- bridge.read_fused_sensor MERGES the two channels per-field (Verity authoritative for HR/HRV,
-- phone authoritative for movement, each gated by its own freshness). Zero device risk — an
-- independent sensor; the Pod is never touched. ``hr`` bpm, ``hrv`` = RMSSD ms from RR intervals.
CREATE TABLE IF NOT EXISTS live_cardiac (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    updated TEXT, hr REAL, hrv REAL, source TEXT
);
-- INDEPENDENT bed-temperature sensor (e.g. a BLE thermometer under the sheet). The Pod's own
-- sensed bed temp comes from the trends session timeseries and is NULL on 100% of samples on
-- this deployment (6514 in two days) -- the same account limitation that makes `presence` null
-- -- so ThermalPlanner.resolve has never once closed its loop and every thermal decision has
-- been open-loop feedforward. This table lets ANY external sensor supply the measurement the
-- Pod will not, closing the loop without the vendor API.
CREATE TABLE IF NOT EXISTS live_bed_temp (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    updated TEXT, temp_f REAL, source TEXT
);
-- One row per night recording HOW you were woken (stage, how early, window, forced), joined
-- with the morning check-in grogginess to personalize the wake tuning.
CREATE TABLE IF NOT EXISTS wake_log (
    date TEXT PRIMARY KEY,
    woke_from_stage TEXT, minutes_early REAL, window_min INTEGER,
    forced INTEGER, p_wake REAL, wake_thermal_f REAL, created TEXT,
    onset_warm_f REAL, night_type TEXT,
    onset_cold_settle_f REAL, warm_pulse_on INTEGER
);
CREATE TABLE IF NOT EXISTS push_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    endpoint TEXT UNIQUE, p256dh TEXT, auth TEXT, created TEXT
);
-- Timestamped thermal-response samples captured every control tick WHILE the bed is actively
-- heating/cooling toward a target (|target-device| > 3). Feeds fine-tuning of the controller's
-- lead-time / pre-compensation model; parked-at-setpoint ticks are skipped to keep it lean.
CREATE TABLE IF NOT EXISTS thermal_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    device_level INTEGER,      -- actual Pod water-side level
    target_level INTEGER,      -- commanded/accepted target level
    delta_level INTEGER,       -- target_level - device_level (signed gap; +=needs warming, -=needs cooling)
    direction TEXT,            -- 'heating' | 'cooling' | 'hold'
    bed_temp_f REAL,
    room_temp_f REAL,          -- key for the ambient-limited cooling model
    state TEXT,                -- controller state (induction/maintenance/...)
    session_mode TEXT          -- night | induce | nap_*
);
CREATE INDEX IF NOT EXISTS idx_thermal_samples_ts ON thermal_samples(ts);
-- Append-only history of phone/independent-sensor (accelerometer-derived BCG) samples. The
-- ``live_sensor`` table above is a singleton overwritten on every /bcg/ingest so the daemon can
-- read "latest" cheaply; this table instead accumulates every sample overnight so there's a
-- time-series dataset for later model training / nightly learning. Pruned to a rolling window
-- on write (see ``bridge.append_sensor_sample``) so it can't grow forever; the underlying SQLite
-- file is already covered by the off-box encrypted backup, so this history is durably saved
-- off-box automatically regardless of local retention.
CREATE TABLE IF NOT EXISTS sensor_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    hr REAL, hrv REAL, movement REAL, source TEXT,
    fs REAL,                   -- sample rate (Hz) of the accel batch this sample was derived from
    n_samples INTEGER          -- raw accel readings ingested in this batch
);
CREATE INDEX IF NOT EXISTS idx_sensor_samples_ts ON sensor_samples(ts);
-- Append-only RAW beat-to-beat RR intervals from the dedicated cardiac sensor (Polar Verity
-- Sense / H10). ``sensor_samples`` keeps only a single derived HRV scalar (RMSSD) per batch, but
-- EVERY other HRV metric -- SDNN, pNN50, Poincare SD1/SD2, LF/HF -- is computable only from the
-- raw intervals, and they cannot be recovered after the fact. Since the whole point is a model
-- tailored to THIS user, these nights are irreplaceable training data, so we persist the raw
-- series: one row per ingest batch, intervals as a compact JSON array of milliseconds.
CREATE TABLE IF NOT EXISTS rr_intervals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,          -- ingest time (UTC ISO) of this batch
    rr_ms TEXT NOT NULL,       -- JSON array of RR intervals, milliseconds
    n INTEGER,                 -- count in the batch
    source TEXT
);
CREATE INDEX IF NOT EXISTS idx_rr_intervals_ts ON rr_intervals(ts);
-- Append-only ACTIGRAPHY COUNTS from the wearable's OWN triaxial accelerometer (the Polar Verity
-- Sense streams ACC over Polar's PMD BLE service). Columns deliberately mirror the reduction in
-- scripts/reduce_motion_activity.py -- the same PIM/ZCM/MAD/std/peak definitions used to build the
-- training set -- so live counts are directly comparable to training counts rather than merely
-- similar. This is a DIFFERENT signal from sensor_samples.movement, which is the iPhone's
-- unitless 0..1 index; keeping them apart avoids silently mixing incompatible scales.
CREATE TABLE IF NOT EXISTS actigraphy (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    pim REAL, zcm INTEGER, mad REAL, std REAL, pmax REAL,
    n INTEGER,                 -- raw accel samples in the batch
    fs REAL,                   -- accelerometer sample rate (Hz)
    -- RHYTHMIC LOCOMOTION over the rolling window. Every other column here is an AMPLITUDE
    -- measure, and amplitude cannot tell a big postural turn in bed from walking across the
    -- room -- measured, the turn registers LARGER. Cadence can, and because no wake signal
    -- reads periodicity, gait is usable as INDEPENDENT evidence of being awake and out of bed:
    -- the objective anchor the validation layer has had no source for.
    gait INTEGER, cadence_hz REAL, gait_conc REAL,
    -- DELIBERATE marker gesture: the user shook their arm to declare "awake right now". Every
    -- other anchor is inferred; this one is declared, which is the only kind that can settle a
    -- disagreement between two inferences.
    marker INTEGER, marker_hz REAL,
    marker_kind TEXT,          -- "shake" (sustained 4-7 Hz) or "snap" (double tap on the band)
    source TEXT
);
CREATE INDEX IF NOT EXISTS idx_actigraphy_ts ON actigraphy(ts);
-- Apple Watch data pushed from the iPhone by Health Auto Export (app/apple_health.py). The app
-- re-sends overlapping windows, so both tables are keyed for idempotent upserts. Kept on the box
-- only: none of it goes into the public health snapshot or the night exports.
CREATE TABLE IF NOT EXISTS apple_health (
    ts TEXT NOT NULL,          -- ISO-8601 with offset, as the phone stamped it
    metric TEXT NOT NULL,      -- heart_rate, heart_rate_variability, respiratory_rate, ...
    value REAL,                -- the point value (avg when the export is aggregated)
    extra TEXT,                -- JSON: min/max/units/source when present
    received TEXT NOT NULL,
    PRIMARY KEY (ts, metric)
);
-- Sleep stages from every app that writes them into Apple Health (Apple's own, Bevel, ...), one
-- row per stage segment, keyed WITH the writing app so two apps' identical segments both stay.
-- (Replaces the first cut, apple_sleep, whose key had no source.)
CREATE TABLE IF NOT EXISTS health_sleep (
    start TEXT NOT NULL,       -- UTC ISO-8601
    end TEXT NOT NULL,
    stage TEXT NOT NULL,       -- core / deep / rem / awake / asleep / in_bed
    source TEXT NOT NULL DEFAULT '',
    received TEXT NOT NULL,
    PRIMARY KEY (start, end, stage, source)
);
CREATE INDEX IF NOT EXISTS idx_health_sleep_end ON health_sleep(end);
-- Sleep events sent by the iPhone's Shortcuts automations (app/automation.py): wind down,
-- bedtime, waking up, plus the alarm time read off the phone. One row per call, with what the
-- box did about it.
CREATE TABLE IF NOT EXISTS automation_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    event TEXT NOT NULL,
    alarm TEXT,                -- HH:MM as parsed, or NULL
    alarm_raw TEXT,            -- what the phone sent, for debugging a parse
    actions TEXT,              -- JSON list of what was queued / skipped and why
    source TEXT
);
CREATE INDEX IF NOT EXISTS idx_commands_status ON commands(status);
CREATE INDEX IF NOT EXISTS idx_notes_date ON notes(date);
CREATE INDEX IF NOT EXISTS idx_alerts_ack ON alerts(acknowledged);
"""


# Idempotent column adds for tables that predate a column (CREATE TABLE IF NOT EXISTS won't add
# columns to an existing table). Each entry: (table, column, type).
_MIGRATIONS = [
    # Spectral concentration of the RSA breathing estimate, so the fused breathing rate can
    # weigh the beat-interval and accelerometer estimates against each other.
    ("live_cardiac", "respiratory_conc", "REAL"),
    ("wake_log", "onset_warm_f", "REAL"),
    ("wake_log", "night_type", "TEXT"),
    ("wake_log", "onset_cold_settle_f", "REAL"),
    ("wake_log", "warm_pulse_on", "INTEGER"),
    # Data-quality guards for the Polar Verity Sense feed (see app/services.py's
    # assess_cardiac_quality): 0/1/NULL flags + a short human-readable reason, persisted per
    # sample so the excluded-sample audit trail survives restarts and is queryable.
    ("sensor_samples", "hr_frozen", "INTEGER"),
    ("sensor_samples", "not_worn", "INTEGER"),
    ("sensor_samples", "quality_reason", "TEXT"),
    # RSA-derived respiratory rate (see sleepctl.controller.respiration). The Pod's own
    # respiration is paywalled on a membership-less account, but breathing modulates the
    # beat-to-beat intervals the Verity does provide, so it is recoverable -- and it restores
    # the two sleep-onset signals (respiration_slowed / respiration_regular) that could
    # otherwise NEVER fire. NULL whenever it is not confidently measurable.
    ("live_cardiac", "respiratory_rate", "REAL"),
    # Accelerometer-DERIVED respiration (forwarder-side, from the rolling 52 Hz magnitude
    # window). Stored beside the RSA-derived value so the two INDEPENDENT estimates can be
    # compared: they fail differently (RSA collapses under sympathetic arousal, accelerometry
    # under gross movement), so agreement is much stronger evidence than either alone.
    ("actigraphy", "resp_brpm", "REAL"),
    # Rhythmic locomotion -- the independent wake anchor. See the actigraphy DDL above.
    ("actigraphy", "gait", "INTEGER"),
    ("actigraphy", "cadence_hz", "REAL"),
    ("actigraphy", "gait_conc", "REAL"),
    ("actigraphy", "marker", "INTEGER"),
    ("actigraphy", "marker_hz", "REAL"),
    ("actigraphy", "marker_kind", "TEXT"),
    ("actigraphy", "resp_conc", "REAL"),
    # Gravity direction on the band per batch (g): how the arm lies, which on an upper-arm band
    # tracks the trunk. Posture changes and breathing detectability both follow from it.
    ("actigraphy", "gx", "REAL"),
    ("actigraphy", "gy", "REAL"),
    ("actigraphy", "gz", "REAL"),
    ("sensor_samples", "respiratory_rate", "REAL"),
    # breathing regularity from the bed's live feed (eight_live.LiveState.breathing): high in
    # deep sleep, low in REM -- a bed-only staging feature
    ("sensor_samples", "breath_regularity", "REAL"),
]


def _apply_migrations(conn: sqlite3.Connection) -> None:
    for table, col, typ in _MIGRATIONS:
        try:
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if col not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        except Exception:
            pass  # table may not exist yet on a brand-new DB; the DDL above creates it current
    conn.commit()


def connect(path: str | None = None) -> sqlite3.Connection:
    """Open the shared DB with the engine schema + dashboard tables applied."""
    # check_same_thread=False: FastAPI runs sync dependency setup/teardown across different
    # threadpool threads, and each request uses its own connection (no shared concurrent use).
    conn = engine_schema.connect(path or settings.db_path, check_same_thread=False)
    conn.executescript(_DASHBOARD_DDL)
    _apply_migrations(conn)
    _carry_apple_sleep(conn)
    conn.commit()
    return conn


def _carry_apple_sleep(conn: sqlite3.Connection) -> None:
    """Copy rows from the first-cut ``apple_sleep`` table (no source in its key) into
    ``health_sleep``, so stages uploaded before the upgrade still reach the comparison.
    Idempotent: re-running copies nothing new."""
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='apple_sleep'"
                        ).fetchone() is None:
            return
        conn.execute("INSERT OR IGNORE INTO health_sleep (start, end, stage, source, received) "
                     "SELECT start, end, stage, COALESCE(source, ''), received FROM apple_sleep")
    except sqlite3.Error:
        pass


# Set once ``init_schema()`` has run (see ``main.py``'s startup event). Guards ``get_repo()``
# against re-running the full engine DDL + dashboard DDL + migrations (a executescript of a
# dozen CREATE TABLE/INDEX statements plus several PRAGMA table_info migration checks) on every
# API request, SSE tick, and /bcg/ingest call -- previously that ran once per call on a hot path.
_schema_initialized = False


def init_schema(path: str | None = None) -> None:
    """Run the engine schema + dashboard DDL/migrations ONCE. Call at API startup (and the
    daemon's own init, via the lazy fallback in ``get_repo()`` below) so tables are guaranteed to
    exist before the first request/tick -- not re-verified on every single one. Idempotent (safe
    to call more than once, e.g. from tests that import ``app.db`` directly)."""
    global _schema_initialized
    conn = connect(path)
    conn.close()
    _schema_initialized = True


# Indexes the reads need on the big tables, built once by ``ensure_read_indexes``. Not in the
# DDL above: on a box with months of Apple Health data a build takes seconds and holds the write
# lock, and the API and the daemon both run that DDL at start.
#
# apple_health is keyed (ts, metric), so a read of ONE metric over a span walked every metric
# in it: the real box gets about 36,000 rows a day (heart rate every few seconds, walking
# metrics), and with 180 days of that the Data tab's Summary took 18 s, Nights compared 38 s and
# Records 28 s, past the app's 20 s limit: the tab showed its loading bar and nothing else
# (2026-12-17). With (metric, ts) the slowest Data-tab read took 2 s.
READ_INDEXES: list[tuple[str, str]] = [
    ("idx_apple_health_metric_ts",
     "CREATE INDEX IF NOT EXISTS idx_apple_health_metric_ts ON apple_health(metric, ts)"),
    # one night of the bed's minute-by-minute record (app/bed_report.py)
    ("idx_state_history_ts",
     "CREATE INDEX IF NOT EXISTS idx_state_history_ts ON state_history(ts)"),
]


def ensure_read_indexes(path: str | None = None,
                        log: Optional[Callable[[str], None]] = None) -> list[str]:
    """Build the missing ``READ_INDEXES``; returns the names built. Instant once they exist.
    Its own connection, which waits up to 2 min for the write lock."""
    conn = sqlite3.connect(path or settings.db_path, timeout=120)
    try:
        have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        built = []
        for name, sql in READ_INDEXES:
            table = sql.split(" ON ", 1)[1].split("(", 1)[0].strip()
            if name in have or table not in tables:
                continue
            t0 = time.time()
            conn.execute(sql)
            conn.commit()
            built.append(name)
            if log:
                log(f"index {name} built in {time.time() - t0:.1f} s")
        return built
    finally:
        conn.close()


def get_repo() -> Repository:
    """A sleepctl Repository over the shared DB, for per-request/per-tick use.

    Schema/DDL/migrations are NOT re-run here: ``init_schema()`` (called once at API/daemon
    startup) already guarantees the tables exist, so each call just opens a lightweight
    connection (see ``schema.connect_light``) instead of repeating an ``executescript`` +
    migration pass. The lazy call below is a safety net for any path that reaches ``get_repo()``
    before startup has run (e.g. a script importing ``app.db`` directly) so correctness never
    depends on call order.
    """
    if not _schema_initialized:
        init_schema()
    return Repository(settings.db_path, check_same_thread=False, ensure_schema=False)
