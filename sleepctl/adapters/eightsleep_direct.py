"""Tier 0(b): a BESPOKE, direct Eight Sleep Pod 2 cloud client (no pyEight dependency).

Why this exists: pyEight re-authenticates far more than the API requires, fetches the
full user/device payload on every tick regardless of what actually changed, and mixes a
slow batch/processed physiology feed with the fast device-state feed. This module talks to
the cloud API directly, matching the endpoints/payloads reconnoitred live against
production (verified 2026-07):

- Auth:     ``POST https://auth-api.8slp.net/v1/tokens``           (~860ms; ~20h token life)
- Device:   ``GET  https://client-api.8slp.net/v1/devices/{id}``   (~150ms; safe every few s)
- Identify: ``GET  https://client-api.8slp.net/v1/users/me``       (once, at connect())
- Trends:   ``GET  https://client-api.8slp.net/v1/users/{id}/trends``  (batch, minutes lag)
- Control:  ``PUT/POST https://app-api.8slp.net/v1/...``            (temperature/away/priming/alarms)

Design:
  * ONE persistent ``aiohttp.ClientSession`` (``trust_env=True`` for corporate/dev proxies;
    harmless where no proxy exists), created in ``connect()``, closed in ``close()``.
  * A token cache (access + refresh + expiry) persisted to a 0600 file next to the user's
    credentials, refreshed near expiry (5 min buffer) via ``grant_type=refresh_token``,
    falling back to a full password grant only when refresh fails or no cache exists.
  * Two independently-cadenced reads: ``update_device()`` (fast, every control tick) and
    ``update_physiology()`` (throttled to ~60s by default; internally a no-op if called
    again before the interval elapses). ``update()`` composes both, matching the pyEight
    adapter's ``update(user=True, device=True)`` signature so it drops in unchanged.
  * A single ``_request()`` chokepoint for every HTTP call: attaches the bearer token,
    enforces a per-client minimum request spacing, retries 429/5xx/timeout/connection
    errors with exponential backoff (deterministic index-derived jitter -- no ``random``,
    so retries are reproducible in tests and logs), and never raises out of the read path
    (``update_device``/``update_physiology`` log a warning and keep the last-known-good
    cache on failure). Control/actuation calls DO propagate errors -- the live daemon's
    per-tick error handler already tolerates and logs those.

This is a DROP-IN replacement for ``sleepctl.adapters.eightsleep_cloud.EightSleepClient``:
same public method names/signatures (``connect``, ``update``, ``read_frame``,
``device_status``, ``set_heating_level``, ``set_smart_level``, ``turn_on_side``,
``turn_off_side``, ``set_away_mode``, ``prime_pod``, ``increment_level``,
``set_thermal_alarm``, ``set_wake_alarm``, ``fetch_night_summary``, ``probe``,
``capabilities``, ``get_current_level``, ``now``, ``close``). See
``sleepctl/adapters/eightsleep_cloud.py`` for the reference interface (not imported here,
by design, to avoid coupling two adapters under concurrent development -- the stage map and
SensorFrame construction are re-implemented locally, tiny as they are).

## Live smoke (manual)

Never hit the network from automated tests. To sanity-check this module against the REAL
API by hand::

    python - <<'PY'
    import asyncio
    from sleepctl.adapters.credentials import load_credentials
    from sleepctl.adapters.eightsleep_direct import EightSleepDirectClient

    async def main():
        creds = load_credentials()
        client = EightSleepDirectClient(
            creds.email, creds.password, creds.timezone, creds.side,
            creds.client_id, creds.client_secret,
        )
        await client.connect()          # auth (cached after first run) + /users/me + device + trends
        await client.update()
        print(client.device_status())
        print(client.read_frame())
        await client.close()

    asyncio.run(main())
    PY

First run pays the ~860ms auth cost and writes ``~/.config/sleepctl/eight_token.json``
(0600); subsequent runs within ~20h skip straight to the ~150ms device GET.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from sleepctl.models import NightSummary, SensorFrame, SleepStage

_LOGGER = logging.getLogger(__name__)


# --------------------------------------------------------------------------------------
# Endpoints + known public client credentials (these are NOT user secrets -- pyEight and
# every other community client ship them; they identify the "app", not the account).
# --------------------------------------------------------------------------------------

AUTH_URL = "https://auth-api.8slp.net/v1/tokens"
CLIENT_API_URL = "https://client-api.8slp.net/v1"
APP_API_URL = "https://app-api.8slp.net/v1"

KNOWN_CLIENT_ID = "0894c7f33bb94800a03f1f4df13a4f38"
KNOWN_CLIENT_SECRET = "f0954a3ed5763ba3d06834c73731a32f15f168f47d4f164751275def86db0c76"

DEFAULT_TOKEN_CACHE_PATH = Path.home() / ".config" / "sleepctl" / "eight_token.json"

TOKEN_EXPIRY_BUFFER_S = 300.0   # re-auth if the cached token expires within 5 min
DEFAULT_PHYSIOLOGY_INTERVAL_S = 60.0
# Sensed physiology (trends timeseries) is per-minute + laggy. Beyond this age we treat a sensed
# sample as too old to close the thermal loop on -> null it so control falls to safe open-loop.
# Matches the pyEight bed-presence 10-min window: a sample older than this is not "now".
PHYSIOLOGY_STALE_S = 1200.0
# Measured on the Pod 3 (2026-12-01): heart rate / HRV come as 5-minute points that become
# visible 5-10 min after their timestamp, so the newest one is 5-19 min old when read. At the
# old 10-minute limit most reads were thrown away as stale; 20 min keeps every point once.

#: plausible ranges for Eight Sleep's per-5-min values (it also sends the string "None", and its
#: ``hrv`` field read implausible hundreds of ms while the sleeper was still awake and moving)
_PLAUSIBLE = {"heartRate": (30.0, 150.0), "rmssd": (3.0, 250.0), "hrv": (3.0, 250.0),
              "respiratoryRate": (4.0, 40.0), "tempBedC": (5.0, 45.0), "tempRoomC": (0.0, 45.0)}


def clean_series(series, key: str) -> list:
    """``[[iso, value], ...]`` from a trends timeseries, minus non-numbers and values outside
    :data:`_PLAUSIBLE` for that key."""
    lo, hi = _PLAUSIBLE.get(key, (float("-inf"), float("inf")))
    out = []
    for pt in series or []:
        try:
            t, v = pt[0], float(pt[1])
        except (TypeError, ValueError, IndexError):
            continue
        if math.isfinite(v) and lo <= v <= hi:
            out.append((t, v))
    return out
DEFAULT_MIN_REQUEST_INTERVAL_S = 0.15
DEFAULT_MAX_RETRIES = 3
DEFAULT_TIMEOUT_S = 20.0

# Deterministic pseudo-jitter table, keyed by retry index -- NOT ``random``, so backoff
# timing is reproducible in logs/tests. Values are small (tens of ms) added on top of the
# exponential base so simultaneous retries across ticks don't perfectly lock-step.
_JITTER_TABLE_S = (0.03, 0.11, 0.07, 0.15, 0.02, 0.09)
_BACKOFF_BASE_S = 0.25


def _backoff_delay(attempt: int) -> float:
    base = _BACKOFF_BASE_S * (2 ** attempt)
    jitter = _JITTER_TABLE_S[attempt % len(_JITTER_TABLE_S)]
    return base + jitter


# --------------------------------------------------------------------------------------
# Typed errors
# --------------------------------------------------------------------------------------



def choose_device(current: str, ids: list, statuses: dict, override: Optional[str] = None):
    """Which Pod to drive when the account has several. Returns (device_id, reason).

    An explicit ``EIGHT_DEVICE_ID`` wins. Otherwise the app's current Pod if it is online; else
    the online Pod heard from most recently; else the app's current one (nothing is online)."""
    if override and override.strip():
        return override.strip(), "set by EIGHT_DEVICE_ID"
    def online(did):
        return bool((statuses.get(did) or {}).get("online"))
    if online(current):
        return current, "the app's current Pod (online)"
    live = [d for d in ids if online(d)]
    if live:
        live.sort(key=lambda d: str((statuses.get(d) or {}).get("lastHeard") or ""), reverse=True)
        return live[0], "online (the app's current Pod is offline)"
    return current, "the app's current Pod (no Pod online)"


_POD_STAGES = {"awake": "awake", "light": "light", "deep": "deep", "rem": "rem"}


def session_segments(days: list) -> list:
    """Eight Sleep's own hypnogram from a trends response: ``[{start, end, stage}]`` in UTC ISO.

    Each session carries ``ts`` (its start) and ``stages`` -- consecutive ``{stage, duration}``
    runs in seconds. "out" (out of bed) is dropped: it is not a sleep stage to compare."""
    out = []
    for day in days or []:
        for sess in (day or {}).get("sessions") or []:
            t0 = _parse_iso((sess or {}).get("ts"))
            if t0 is None:
                continue
            t = t0
            for run in (sess or {}).get("stages") or []:
                try:
                    dur = float((run or {}).get("duration") or 0)
                except (TypeError, ValueError):
                    continue
                if dur <= 0:
                    continue
                end = t + timedelta(seconds=dur)
                stage = _POD_STAGES.get(str((run or {}).get("stage") or "").lower())
                if stage:
                    out.append({"start": t.isoformat(), "end": end.isoformat(), "stage": stage})
                t = end
    return out


def device_model(dev: dict) -> Optional[str]:
    """A short model label from a device record (field names vary by Pod generation)."""
    if not isinstance(dev, dict):
        return None
    sensor = dev.get("sensorInfo") or {}
    # not hubInfo or serials: this label is published in the public health snapshot
    for v in (dev.get("modelString"), sensor.get("skuName")):
        if isinstance(v, str) and v.strip():
            return v.strip()[:40]
    return None


class EightSleepAuthError(Exception):
    """Authentication (password or refresh grant) failed."""


class EightSleepRequestError(Exception):
    """A request failed after exhausting retries (429/5xx/timeout/connection error)."""


class EightSleepReadOnlyError(Exception):
    """A write was refused because the client is read-only (the daemon's dry-run).

    The backstop behind the daemon's per-call-site ``dry_run`` checks: with two controllers
    possible (the home PC and a cloud server during a hand-over), "read-only" has to hold even
    for a write path that forgot to check. Not an ``EightSleepRequestError``: nothing was sent,
    so nothing should be retried or reported as a cloud failure."""


class EightSleepPermanentError(EightSleepRequestError):
    """A request was DEFINITIVELY refused and must not be retried -- a non-429 4xx.

    Subclasses ``EightSleepRequestError`` so every existing ``except EightSleepRequestError``
    still catches it; this only lets the retry loop tell "the server said no" apart from "the
    request didn't get through". Retrying a 403/404 cannot change the answer: it burns four API
    calls plus backoff and, worse, ends in a ``giving up on ...`` WARNING that lands in
    ``daemon.err`` -- which ``diagnostics._check_recent_errors`` then reports, pushing the whole
    system to DEGRADED for something that is a permanent, expected, correctly-handled condition
    (e.g. Eight Sleep's ``403 Subscription required`` on schedule/alarm writes).
    """


# --------------------------------------------------------------------------------------
# Small pure helpers (stage map / temp conversion / iso parsing) -- deliberately NOT
# imported from eightsleep_cloud.py to keep the two adapters decoupled.
# --------------------------------------------------------------------------------------

_STAGE_MAP = {
    "awake": SleepStage.AWAKE,
    "out": SleepStage.AWAKE,
    "light": SleepStage.LIGHT,
    "deep": SleepStage.DEEP,
    "rem": SleepStage.REM,
}


def map_stage(raw: Optional[str]) -> SleepStage:
    """Map an Eight Sleep sleep-stage string to SleepStage (tolerant of case/prefix)."""
    if not raw:
        return SleepStage.UNKNOWN
    key = raw.lower().split(":")[-1].strip()
    if key in _STAGE_MAP:
        return _STAGE_MAP[key]
    for token, stage in (("deep", SleepStage.DEEP), ("rem", SleepStage.REM),
                         ("light", SleepStage.LIGHT), ("awake", SleepStage.AWAKE),
                         ("out", SleepStage.AWAKE)):
        if token in key:
            return stage
    return SleepStage.UNKNOWN


def _c_to_f(celsius: Optional[float]) -> Optional[float]:
    if celsius is None:
        return None
    try:
        return float(celsius) * 9.0 / 5.0 + 32.0
    except (TypeError, ValueError):
        return None


def _parse_iso(value: Any) -> Optional[datetime]:
    """Parse an Eight Sleep ISO timestamp (may end in 'Z') to a tz-aware UTC datetime."""
    if not value:
        return None
    try:
        v = str(value).strip()
        if v.endswith("Z"):
            v = v[:-1] + "+00:00"
        dt = datetime.fromisoformat(v)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def _safe(fn, default=None):
    """Call ``fn``, returning ``default`` on ANY error -- a single missing/odd field in a
    partial cloud payload must never crash a whole tick."""
    try:
        return fn()
    except Exception:
        return default


# --------------------------------------------------------------------------------------
# Token cache (0600 file next to the user's credentials)
# --------------------------------------------------------------------------------------


@dataclass
class _TokenState:
    access_token: str
    refresh_token: str
    expires_at: float          # epoch seconds
    user_id: str
    token_type: str = "bearer"

    def to_json(self) -> dict:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
            "user_id": self.user_id,
            "token_type": self.token_type,
        }

    @classmethod
    def from_json(cls, data: dict) -> Optional["_TokenState"]:
        try:
            return cls(
                access_token=data["access_token"],
                refresh_token=data.get("refresh_token", ""),
                expires_at=float(data["expires_at"]),
                user_id=data.get("user_id", ""),
                token_type=data.get("token_type", "bearer"),
            )
        except (KeyError, TypeError, ValueError):
            return None


class SideNotSeparateError(RuntimeError):
    """The other side of the bed has no user of its own, so it cannot be set on its own."""


class EightSleepDirectClient:
    """Bespoke async client for the Eight Sleep cloud API (Pod 2), talking directly to the
    documented endpoints instead of going through pyEight. Drop-in for
    ``eightsleep_cloud.EightSleepClient`` -- same public surface."""

    def __init__(
        self,
        email: str,
        password: str,
        timezone: str = "UTC",
        side: str = "left",
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        *,
        token_cache_path: Optional[str] = None,
        physiology_interval_s: float = DEFAULT_PHYSIOLOGY_INTERVAL_S,
        min_request_interval_s: float = DEFAULT_MIN_REQUEST_INTERVAL_S,
        max_retries: int = DEFAULT_MAX_RETRIES,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        session: Any = None,
    ) -> None:
        self.email = email
        self.password = password
        self.timezone = timezone
        self.side = side
        # The side you sleep on (a setting), used while the account holds BOTH sides.
        self.sleep_side: Optional[str] = None
        self._room_est_side: Optional[str] = None
        self.client_id = client_id or KNOWN_CLIENT_ID
        self.client_secret = client_secret or KNOWN_CLIENT_SECRET

        self._token_cache_path = Path(token_cache_path) if token_cache_path else DEFAULT_TOKEN_CACHE_PATH
        self._physiology_interval_s = physiology_interval_s
        self._min_request_interval_s = min_request_interval_s
        self.max_retries = max_retries
        self._timeout_s = timeout_s

        self._session = session
        self._owns_session = False
        # True: every request but a GET (and the sign-in) is refused (EightSleepReadOnlyError).
        self.read_only = False
        self._last_request_mono: float = 0.0

        self._token: Optional[_TokenState] = None
        self._user_id: Optional[str] = None
        self._device_id: Optional[str] = None

        self._device: dict = {}
        self._device_ts: Optional[datetime] = None
        self._physiology: dict = {}
        self._physiology_ts: Optional[datetime] = None
        # What Eight Sleep's sleep-data feed (trends) actually returns on this account, so a
        # subscription change shows up in the log and the health snapshot at once: the
        # timeseries keys seen with data, whether sleep stages / in-bed times come back, and
        # the last error if the feed was refused.
        self.sensor_inventory: dict = {"trends_keys": [], "stages": False, "presence": False,
                                       "trends_error": None, "checked": None}
        self._history_ts: Optional[datetime] = None
        from sleepctl.controller.room_from_water import RoomFromWater
        self._room_est = RoomFromWater()
        # Eight Sleep's real-time bed-sensor feed (eight_live): seconds-fresh movement + presence.
        from sleepctl.adapters.eight_live import LiveState
        self.live = LiveState()
        self._live_task = None
        self._last_update: Optional[datetime] = None

        self._alarm_id: Optional[str] = None

    # ------------------------------------------------------------------ lifecycle
    async def connect(self) -> None:  # pragma: no cover - requires live device
        if self._session is None:
            import aiohttp  # imported lazily so the module always imports without it

            self._session = aiohttp.ClientSession(trust_env=True)
            self._owns_session = True

        await self._ensure_token()

        me = await self._request("GET", f"{CLIENT_API_URL}/users/me")
        user_obj = (me or {}).get("user", {}) or {}
        current_device = user_obj.get("currentDevice") or {}
        device_id = current_device.get("id")
        if not device_id:
            devices = user_obj.get("devices") or []
            device_id = devices[0] if devices else None
        if not device_id:
            raise RuntimeError(
                "Signed in to Eight Sleep, but no Pod is registered to this account yet. "
                "Finish setup in the Eight Sleep app first, then retry."
            )
        self._device_id = str(device_id)
        # More than one Pod on the account (an upgrade: the new Pod added beside the old one).
        # ``currentDevice`` can stay on the old, unplugged Pod, which reads as "online: false"
        # forever -- so look at each and drive the one that is actually there.
        self._device_ids = [str(d) for d in (user_obj.get("devices") or []) if d]
        self.sensor_inventory["devices_on_account"] = max(len(self._device_ids), 1)
        await self._pick_device()
        # Only adopt the API's side when it is a real physical side. It also
        # returns ``solo``/``away`` (away mode), which must NOT overwrite the
        # configured physical side -- otherwise device reads target keys that do
        # not exist and the controller goes blind (see _corrected_side).
        api_side = (current_device.get("side") or "").lower()
        self.sensor_inventory["api_side"] = api_side or None
        if api_side in ("left", "right"):
            self.side = api_side
        if self._token is not None and self._token.user_id:
            self._user_id = self._token.user_id
        else:
            self._user_id = user_obj.get("userId") or user_obj.get("id")

        # Warm both caches so the very first read_frame()/device_status() has real data.
        await self.update_device()
        await self.update_physiology(force=True)
        self.start_live_stream()

    def start_live_stream(self) -> None:
        """Open the real-time feed in the background (``SLEEPCTL_EIGHT_LIVE=0`` turns it off)."""
        if os.environ.get("SLEEPCTL_EIGHT_LIVE", "1").strip().lower() in ("0", "false", "off"):
            return
        if self._live_task is not None or self._session is None:
            return
        try:
            from sleepctl.adapters.eight_live import LiveRecorder, run_live_stream
            rec_dir = os.environ.get("SLEEPCTL_EIGHT_LIVE_DIR") or getattr(self, "live_record_dir", None)
            recorder = LiveRecorder(rec_dir) if rec_dir else None
            self._live_task = asyncio.get_running_loop().create_task(
                run_live_stream(self._session, self._ensure_token, lambda: self._device_id,
                                self.live, recorder=recorder))
        except RuntimeError:
            self._live_task = None          # no running loop (sync callers / tests)

    async def close(self) -> None:  # pragma: no cover - requires live device
        task, self._live_task = getattr(self, "_live_task", None), None
        if task is not None:
            task.cancel()
        if self._owns_session and self._session is not None:
            await self._session.close()
        self._session = None

    def now(self) -> datetime:
        """Current wall-clock time (the live dashboard daemon calls ``client.now()``)."""
        return datetime.now()

    # ------------------------------------------------------------------ auth / token cache
    def _load_token_cache(self) -> Optional[_TokenState]:
        try:
            if not self._token_cache_path.exists():
                return None
            data = json.loads(self._token_cache_path.read_text(encoding="utf-8"))
            return _TokenState.from_json(data)
        except (OSError, ValueError):
            return None

    def _save_token_cache(self, token: _TokenState) -> None:
        try:
            self._token_cache_path.parent.mkdir(parents=True, exist_ok=True)
            self._token_cache_path.write_text(json.dumps(token.to_json(), indent=2), encoding="utf-8")
            os.chmod(self._token_cache_path, 0o600)
        except OSError as exc:  # pragma: no cover - filesystem edge case
            _LOGGER.warning("failed to persist Eight Sleep token cache: %r", exc)

    async def _authenticate(self, grant: str) -> None:
        """``grant``: 'password' or 'refresh_token'. Raises EightSleepAuthError on failure."""
        body = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "grant_type": grant,
        }
        if grant == "refresh_token":
            if not self._token or not self._token.refresh_token:
                raise EightSleepAuthError("no refresh_token available")
            body["refresh_token"] = self._token.refresh_token
        else:
            body["username"] = self.email
            body["password"] = self.password

        try:
            resp = await self._request("POST", AUTH_URL, json_body=body, auth=False)
        except EightSleepRequestError as exc:
            raise EightSleepAuthError(f"{grant} grant failed: {exc}") from exc

        if not resp or "access_token" not in resp:
            raise EightSleepAuthError(f"malformed auth response: {resp!r}")

        expires_in = float(resp.get("expires_in", 72000))
        prior_refresh = self._token.refresh_token if self._token else ""
        prior_user = self._token.user_id if self._token else ""
        self._token = _TokenState(
            access_token=resp["access_token"],
            refresh_token=resp.get("refresh_token") or prior_refresh,
            expires_at=time.time() + expires_in,
            user_id=str(resp.get("userId") or prior_user or ""),
            token_type=resp.get("token_type", "bearer"),
        )
        self._save_token_cache(self._token)

    async def _ensure_token(self) -> str:
        """Return a valid bearer token, refreshing/re-authenticating only when necessary."""
        if self._token is None:
            self._token = self._load_token_cache()

        now = time.time()
        if self._token and now + TOKEN_EXPIRY_BUFFER_S < self._token.expires_at:
            return self._token.access_token

        if self._token and self._token.refresh_token:
            try:
                await self._authenticate("refresh_token")
                return self._token.access_token
            except EightSleepAuthError as exc:
                _LOGGER.info("refresh_token grant failed (%r); falling back to password grant", exc)

        await self._authenticate("password")
        return self._token.access_token

    # ------------------------------------------------------------------ HTTP chokepoint
    async def _throttle(self) -> None:
        now = time.monotonic()
        wait = self._min_request_interval_s - (now - self._last_request_mono)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_request_mono = time.monotonic()

    async def _http_call(self, method: str, url: str, params, json_body, headers):
        assert self._session is not None, "connect() must be called (or a session injected) first"
        async with self._session.request(
            method, url, params=params, json=json_body, headers=headers, timeout=self._timeout_s,
        ) as resp:
            status = getattr(resp, "status", None)
            try:
                data = await resp.json(content_type=None)
            except TypeError:
                # Some fakes/older aiohttp signatures don't accept content_type kw.
                data = await resp.json()
            except Exception:
                data = None
            return status, data

    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[dict] = None,
        json_body: Optional[dict] = None,
        auth: bool = True,
    ) -> Optional[dict]:
        """Single chokepoint for every HTTP call: auth header, throttling, retry/backoff,
        error typing. Raises ``EightSleepRequestError`` after exhausting retries -- callers
        on the read path (``update_device``/``update_physiology``) catch this and keep
        stale data rather than propagating into the control loop."""
        if self.read_only and method.upper() != "GET" and url != AUTH_URL:
            # the path's last part only: the URL carries the account's user id
            raise EightSleepReadOnlyError(f"read-only: {method} .../{url.rstrip('/').rsplit('/', 1)[-1]} "
                                          "not sent")
        headers = {"content-type": "application/json", "accept": "application/json"}
        last_exc: Optional[BaseException] = None

        for attempt in range(self.max_retries + 1):
            try:
                await self._throttle()
                if auth:
                    token = await self._ensure_token()
                    headers["authorization"] = f"Bearer {token}"

                status, data = await self._http_call(method, url, params, json_body, headers)

                if status == 401 and auth:
                    # Token may have been revoked/expired server-side ahead of our clock;
                    # drop the cache and force one re-auth, then retry (not counted as a
                    # "failure" attempt against the caller's error path).
                    self._token = None
                    continue

                if status == 429 or (status is not None and status >= 500):
                    raise EightSleepRequestError(f"{method} {url} -> HTTP {status}")
                if status is not None and status >= 400:
                    # Non-429 4xx: the server gave a definitive answer. Retrying cannot change
                    # it, so fail fast and quietly rather than after 4 attempts + a "giving up"
                    # WARNING that pollutes daemon.err (401 never reaches here -- it is handled
                    # above by dropping the cached token and re-authing).
                    raise EightSleepPermanentError(f"{method} {url} -> HTTP {status}: {data!r}")

                return data if data is not None else {}

            except EightSleepPermanentError:
                raise
            except EightSleepRequestError as exc:
                last_exc = exc
            except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
                last_exc = exc
            except Exception as exc:  # aiohttp.ClientError et al (kept generic: aiohttp is
                # an optional import, so we can't reference its exception types at module
                # scope without forcing the dependency on every caller).
                last_exc = exc

            if attempt < self.max_retries:
                await asyncio.sleep(_backoff_delay(attempt))

        _LOGGER.warning("giving up on %s %s after %d attempt(s): %r",
                       method, url, self.max_retries + 1, last_exc)
        raise EightSleepRequestError(f"{method} {url} failed: {last_exc!r}") from last_exc

    # ------------------------------------------------------------------ fast path: device
    def _corrected_side(self) -> str:
        """Resolve to a real physical device key prefix (``left``/``right``).

        The device only ever exposes ``left*``/``right*`` heating keys. But
        ``currentDevice.side`` can report non-physical values -- ``solo`` (single
        occupant) and, critically, ``away`` while away mode is active. Returning
        those verbatim makes every read target a key that does not exist
        (``awayTargetHeatingLevel`` -> ``None``), silently blinding the whole
        controller. Anything that is not ``left``/``right`` collapses to ``left``
        (the primary key on a solo pod).

        The device's own record of who is on each side comes first: writes are user-scoped and
        land there, so a read from anywhere else describes somebody else's side. Until
        2026-12-22 the side was fixed at start-up; the account moved from both sides to "left"
        and the controller watched a switched-off right side for two nights."""
        assigned = self.assigned_side()
        if assigned in ("left", "right"):
            return assigned
        if assigned == "both":
            mine = (getattr(self, "sleep_side", None) or "").lower()
            if mine in ("left", "right"):
                return mine
        s = (getattr(self, "side", None) or "").lower()
        return s if s in ("left", "right") else "left"

    def assigned_side(self) -> Optional[str]:
        """Which side this account is on, from the newest device read: ``left``, ``right``,
        ``both`` (in "solo" mode the Pod lists the same user twice), or None when unknown."""
        d = getattr(self, "_device", None) or {}
        uid = str(getattr(self, "_user_id", None) or "")
        mine = [sd for sd in ("left", "right") if uid and str(d.get(f"{sd}UserId") or "") == uid]
        return "both" if len(mine) == 2 else (mine[0] if mine else None)

    # ------------------------------------------------------------------ the other side
    def _other_side(self) -> tuple:
        """``(side, user_id)`` of the other half of the bed; ``user_id`` is None unless a second
        person is on it (the API sets temperatures per user, so only then is it separate)."""
        other = "right" if self._corrected_side() == "left" else "left"
        if self.assigned_side() not in ("left", "right"):
            return other, None
        uid = str((self._device or {}).get(f"{other}UserId") or "")
        return other, (uid if uid and uid != str(self._user_id or "") else None)

    def other_side_status(self) -> dict:
        d = self._device or {}
        side, uid = self._other_side()
        on = d.get(f"{side}NowHeating")
        return {"side": side, "separate": uid is not None,
                "level": d.get(f"{side}HeatingLevel"),
                "target_level": d.get(f"{side}TargetHeatingLevel"),
                "on": on if isinstance(on, bool) else None}

    async def set_other_side_level(self, level: int, duration_s: int = 0) -> None:
        """Set the other side's level through ITS user. Raises ``SideNotSeparateError`` when
        nobody else is on that side: the same write would move your own side instead."""
        side, uid = self._other_side()
        if uid is None:
            raise SideNotSeparateError(f"no separate Eight Sleep user on the {side} side")
        level = self._clamp(level)
        url = f"{APP_API_URL}/users/{uid}/temperature"
        await self._request("PUT", url, json_body={"currentState": {"type": "smart"}})
        await self._request("PUT", url, json_body={"currentLevel": level})
        await self._request("PUT", url, json_body={
            "timeBased": {"level": level, "durationSeconds": int(duration_s)}})

    async def turn_off_other_side(self) -> None:
        side, uid = self._other_side()
        if uid is None:
            raise SideNotSeparateError(f"no separate Eight Sleep user on the {side} side")
        await self._request("PUT", f"{APP_API_URL}/users/{uid}/temperature",
                            json_body={"currentState": {"type": "off"}})

    def _note_sides(self) -> None:
        self.sensor_inventory["assigned_side"] = self.assigned_side()
        self.sensor_inventory["reading_side"] = self._corrected_side()

    async def _pick_device(self) -> None:
        """With several Pods on the account, drive the one that is plugged in (choose_device)."""
        ids = list(getattr(self, "_device_ids", None) or [])
        self._device_recheck_at = time.monotonic()
        if len(ids) <= 1 and not os.environ.get("EIGHT_DEVICE_ID"):
            return
        statuses = {}
        for did in ids:
            try:
                got = await self._request("GET", f"{CLIENT_API_URL}/devices/{did}")
                statuses[did] = got.get("result", got) if isinstance(got, dict) else {}
            except Exception:
                statuses[did] = {}
        chosen, why = choose_device(self._device_id, ids, statuses,
                                    os.environ.get("EIGHT_DEVICE_ID"))
        if chosen != self._device_id:
            _LOGGER.warning("Eight Sleep: %d Pods on the account; switching to the one that is %s",
                            len(ids), why)
            self._device_id = chosen
            self._device = statuses.get(chosen) or self._device
        self.sensor_inventory["device_choice"] = why
        self.sensor_inventory["device_model"] = device_model(statuses.get(chosen) or {})

    async def _refresh_device_list(self) -> None:
        """Re-read the account's Pods (``/users/me``) and pick again. Never raises."""
        self._device_recheck_at = time.monotonic()
        try:
            me = await self._request("GET", f"{CLIENT_API_URL}/users/me")
        except Exception as exc:
            _LOGGER.warning("device list refresh failed: %r", exc)
            return
        user_obj = (me or {}).get("user", {}) or {}
        ids = [str(d) for d in (user_obj.get("devices") or []) if d]
        current = str((user_obj.get("currentDevice") or {}).get("id") or "")
        if not ids and not current:
            return
        self._device_ids = ids or [current]
        self.sensor_inventory["devices_on_account"] = max(len(self._device_ids), 1)
        if self._device_id not in self._device_ids:
            _LOGGER.warning("Eight Sleep: the driven Pod is no longer on the account; "
                            "switching to the account's current Pod")
            self._device_id = current or self._device_ids[0]
            self.sensor_inventory["device_choice"] = "the account's current Pod (the old one was removed)"
        await self._pick_device()

    #: while the driven Pod reads offline and another is on the account, look again this often
    DEVICE_RECHECK_S = 300

    async def update_device(self) -> None:
        """Fast device-state GET (~150ms live; rate-limit-tolerant at a few-second cadence).
        On failure, logs and keeps the last-known-good ``self._device`` (never raises)."""
        if not self._device_id:
            return
        try:
            data = await self._request("GET", f"{CLIENT_API_URL}/devices/{self._device_id}")
        except EightSleepRequestError as exc:
            _LOGGER.warning("device update failed, using stale data: %r", exc)
            # The Pod may have been replaced (removed from the account, a new one added) while
            # this process ran: re-read the account's Pods now and then instead of polling a
            # device that is gone for good.
            if time.monotonic() - getattr(self, "_device_recheck_at", 0.0) >= self.DEVICE_RECHECK_S:
                await self._refresh_device_list()
            return
        result = data.get("result", data) if isinstance(data, dict) else None
        if not isinstance(result, dict):
            return
        self._device = result
        self._device_ts = datetime.now()
        self._note_sides()
        model = device_model(result)
        if model:
            self.sensor_inventory["device_model"] = model
        # A newly plugged-in Pod comes online after start-up: switch to it without a restart.
        if (result.get("online") is False and len(getattr(self, "_device_ids", None) or []) > 1
                and time.monotonic() - getattr(self, "_device_recheck_at", 0.0)
                >= self.DEVICE_RECHECK_S):
            try:
                await self._pick_device()
            except Exception as exc:          # never let the re-check break the device read
                _LOGGER.warning("device re-check failed: %r", exc)

    # ------------------------------------------------------------ slow path: physiology
    def _extract_latest_physiology(self, days: list) -> dict:
        if not days:
            return {}
        sessions = (days[-1] or {}).get("sessions") or []
        if not sessions:
            return {}
        session = sessions[-1] or {}
        day = days[-1] or {}
        ts = session.get("timeseries") or {}

        def _last(key: str):
            arr = clean_series(ts.get(key), key)
            return arr[-1][1] if arr else None

        def _last_ts(key: str):
            arr = clean_series(ts.get(key), key)
            return arr[-1][0] if arr else None

        # HRV: RMSSD, the series Eight Sleep's own nightly HRV score is built from and the measure
        # every other HRV source here reports; its ``hrv`` series only when RMSSD is absent.
        hrv_key = "rmssd" if clean_series(ts.get("rmssd"), "rmssd") else "hrv"
        hr_hist = []
        for t, v in clean_series(ts.get("heartRate"), "heartRate")[-24:]:     # last 2 hours
            d = _parse_iso(t)
            if d is not None:
                hr_hist.append((d.timestamp(), v))

        # This session's whole record at its own times, for ml.bed_stager.
        series = {}
        for name, key in (("hr", "heartRate"), ("hrv", hrv_key), ("rr", "respiratoryRate"),
                          ("tnt", "tnt")):
            pts = [(_parse_iso(t), v) for t, v in clean_series(ts.get(key), key)]
            series[name] = [(d.timestamp(), v) for d, v in pts if d is not None]

        stages = session.get("stages") or []
        stage = stages[-1].get("stage") if stages else None
        sample_ts = _last_ts("heartRate") or _last_ts(hrv_key) or _last_ts("respiratoryRate")
        # The session's toss-and-turn / short-awake / snoring so far, AS THEY ARRIVE (the
        # personal stager's lagged Pod inputs, ml.personal_stager). Extra keys only: nothing
        # else reads them, and any oddity in the feed just leaves them None.
        extras = {"tnt_1h": None, "short_awakes_1h": None, "snore_s": None, "heavy_snore_s": None}
        try:
            newest = _parse_iso(sample_ts)
            for key, out_key in (("tnt", "tnt_1h"), ("shortAwakes", "short_awakes_1h")):
                pts = clean_series(ts.get(key), key)
                if not pts:
                    continue
                n = 0.0
                for t, v in pts:
                    d = _parse_iso(t)
                    if d is not None and (newest is None or (newest - d).total_seconds() <= 3600):
                        n += float(v)
                extras[out_key] = n
            for key, out_key in (("snoreDuration", "snore_s"),
                                 ("heavySnoreDuration", "heavy_snore_s")):
                v = session.get(key, day.get(key))
                if isinstance(v, (int, float)) and math.isfinite(float(v)):
                    extras[out_key] = float(v)
        except Exception:
            pass

        return {
            **extras,
            "heart_rate": _last("heartRate"),
            "hrv": _last(hrv_key),
            "hrv_metric": hrv_key,
            "hr_history": hr_hist,
            "series": series,
            "respiratory_rate": _last("respiratoryRate"),
            "bed_temp_c": _last("tempBedC"),
            "room_temp_c": _last("tempRoomC"),
            # its own timestamp: the room changes slowly, so a reading too old for the
            # physiology gate is still a good bedroom temperature (room_reading)
            "room_time": _last_ts("tempRoomC"),
            # ...and the bed SURFACE's own (the shadow surface loop pairs each late sample with
            # the command at its own time: controller.surface_loop)
            "bed_time": _last_ts("tempBedC"),
            "tnt": _last("tnt"),
            "stage": stage,
            # The session's whole hypnogram so far ([{start, end, stage}], UTC ISO). Eight Sleep
            # stages it 30-40 min late; the controller backfills the night with it and nowcasts
            # the current stage from its newest run (controller.stage_prior).
            "stage_segments": session_segments([{"sessions": [session]}]),
            "presence_start": session.get("presenceStart") or day.get("presenceStart"),
            "presence_end": session.get("presenceEnd") or day.get("presenceEnd"),
            # Eight Sleep still adding to this session (False once it has closed it)
            "session_open": bool(session.get("incomplete") or day.get("incomplete")),
            "sample_time": sample_ts,
        }

    @staticmethod
    def _inventory(days: list) -> dict:
        """Which data the trends feed carried in these days' sessions (keys with data)."""
        keys, stages, presence = set(), False, False
        for day in days or []:
            for session in (day or {}).get("sessions") or []:
                for k, arr in ((session or {}).get("timeseries") or {}).items():
                    if arr:
                        keys.add(k)
                stages = stages or bool((session or {}).get("stages"))
                presence = presence or bool((session or {}).get("presenceStart"))
        return {"trends_keys": sorted(keys), "stages": stages, "presence": presence}

    async def _refresh_history(self, now: datetime) -> None:
        """Diagnostics: which of the last 7 nights Eight Sleep recorded (day -> session count),
        which side of the Pod this account is assigned to, and whether away mode is on. Counts,
        dates and flags only -- no physiology. Never raises."""
        try:
            data = await self._request(
                "GET", f"{CLIENT_API_URL}/users/{self._user_id}/trends",
                params={"tz": self.timezone,
                        "from": (now.date() - timedelta(days=7)).isoformat(),
                        "to": (now.date() + timedelta(days=1)).isoformat(),
                        "include-all-sessions": "true", "model-version": "v2"})
            days = (data or {}).get("days") or []
            self.history_days = days            # the daemon keeps each night (eight_nights)
            self.sensor_inventory["nights_7d"] = [
                {"day": (d or {}).get("day"), "sessions": len((d or {}).get("sessions") or [])}
                for d in days]
            self.sensor_inventory["day_keys"] = sorted({k for d in days for k in (d or {})})
            # The Pod's own staging of each recorded night: a rater in the morning comparison.
            self.pod_hypnogram = session_segments(days)
        except Exception as exc:
            self.sensor_inventory["nights_7d_error"] = str(exc)[:160]
        # The other session feed (what pyEight / Home Assistant read): if trends is empty but
        # this has sessions, the data exists and our trends query is what misses it.
        try:
            iv = await self._request("GET", f"{CLIENT_API_URL}/users/{self._user_id}/intervals")
            sessions = (iv or {}).get("intervals") or []
            self.sensor_inventory["intervals"] = {
                "n": len(sessions),
                "latest_ts": (sessions[0] or {}).get("ts") if sessions else None,
                "keys": sorted({k for x in sessions[:3] for k in ((x or {}).get("timeseries") or {})})}
        except Exception as exc:
            self.sensor_inventory["intervals"] = {"error": str(exc)[:160]}
        self._note_sides()
        try:
            self.sensor_inventory["away"] = await self.is_away()
        except Exception:
            pass

    async def backfill_history(self, days_back: int = 365, chunk_days: int = 30) -> list:
        """Every night Eight Sleep has for this account, ``days_back`` days back, in
        ``chunk_days`` windows (sessions with their heart rate / HRV / breathing series and
        stages). Returns the day records; also refreshes ``pod_hypnogram``. Never raises."""
        out = []
        end = datetime.now().date() + timedelta(days=1)
        start = end - timedelta(days=days_back)
        cur = start
        while cur < end:
            nxt = min(end, cur + timedelta(days=chunk_days))
            try:
                data = await self._request(
                    "GET", f"{CLIENT_API_URL}/users/{self._user_id}/trends",
                    params={"tz": self.timezone, "from": cur.isoformat(), "to": nxt.isoformat(),
                            "include-all-sessions": "true", "model-version": "v2"})
                out += [d for d in (data or {}).get("days") or [] if d and d.get("sessions")]
            except Exception as exc:
                _LOGGER.info("Eight Sleep history backfill %s..%s failed: %r", cur, nxt, exc)
            cur = nxt
        if out:
            self.pod_hypnogram = session_segments(out)
        return out

    # -- the paced history backfill's two READ-ONLY calls (sleepctl.learning.eight_backfill) --
    async def fetch_trends_window(self, start, end) -> list:
        """GET the trends days in ``[start, end)`` (dates): sessions with their stages and
        heart rate / HRV / breathing / temperature series. Raises on a failed request (the
        backfill keeps its cursor and retries later). Never writes anything."""
        data = await self._request(
            "GET", f"{CLIENT_API_URL}/users/{self._user_id}/trends",
            params={"tz": self.timezone, "from": start.isoformat(), "to": end.isoformat(),
                    "include-all-sessions": "true", "model-version": "v2"})
        return [d for d in (data or {}).get("days") or [] if isinstance(d, dict)]

    async def fetch_intervals_page(self, next_token=None) -> tuple:
        """GET one page of the intervals feed: ``(intervals, next_token)``; ``next_token`` is
        None on the last page. Raises on a failed request. Never writes anything."""
        data = await self._request(
            "GET", f"{CLIENT_API_URL}/users/{self._user_id}/intervals",
            params={"next": next_token} if next_token else None)
        ivs = [x for x in (data or {}).get("intervals") or [] if isinstance(x, dict)]
        return ivs, (data or {}).get("next") or None

    async def update_physiology(self, force: bool = False) -> None:
        """Throttled trends GET (~60s cadence by default; batch/processed, lags minutes).
        A no-op if the interval hasn't elapsed unless ``force=True``. On failure, logs and
        keeps the last-known-good ``self._physiology`` (never raises)."""
        now = datetime.now()
        if not force and self._physiology_ts is not None:
            if (now - self._physiology_ts).total_seconds() < self._physiology_interval_s:
                return
        if not self._user_id:
            return

        today = now.date()
        params = {
            "tz": self.timezone,
            "from": (today - timedelta(days=1)).isoformat(),
            "to": (today + timedelta(days=1)).isoformat(),
            # The API rejects requesting BOTH include-main and include-all-sessions
            # (HTTP 400 "Should only request one ...") -- which silently emptied physiology
            # on every poll. Request all sessions (covers naps + the main night session).
            "include-all-sessions": "true",
            "model-version": "v2",
        }
        try:
            data = await self._request("GET", f"{CLIENT_API_URL}/users/{self._user_id}/trends", params=params)
        except EightSleepRequestError as exc:
            _LOGGER.warning("physiology update failed, using stale data: %r", exc)
            self.sensor_inventory.update(trends_error=str(exc)[:160], checked=now.isoformat())
            return

        days = (data or {}).get("days", [])
        self._physiology = self._extract_latest_physiology(days)
        self._physiology_ts = now
        self.sensor_inventory.update(self._inventory(days), trends_error=None,
                                     checked=now.isoformat())
        # The night's history (and the Pod's own hypnogram for the morning comparison) every 3 h,
        # but every 20 min in the morning, when last night's session is being finalised.
        every_s = 1200 if 5 <= now.hour < 13 else 3 * 3600
        if self._history_ts is None or (now - self._history_ts).total_seconds() > every_s:
            self._history_ts = now
            await self._refresh_history(now)

    async def update(self, user: bool = True, device: bool = True) -> None:
        """Drop-in for the pyEight adapter's ``update(user, device)``. ``device`` refreshes
        the fast device GET every call; ``user`` refreshes physiology, but that fetch is
        internally throttled to ``physiology_interval_s`` regardless of call cadence -- so a
        fast telemetry loop calling ``update(device=False)`` frequently is cheap and safe."""
        if device:
            await self.update_device()
        if user:
            await self.update_physiology()
        mono = time.monotonic()
        if mono - getattr(self, "_app_alarm_mono", -1e9) >= 600:
            self._app_alarm_mono = mono
            await self.refresh_app_alarm()
        self._last_update = datetime.now()

    # ------------------------------------------------------------------------- sensing
    def bed_movement_live(self) -> bool:
        """Is the frame's movement the bed's own real-time signal (the live feed is flowing)?"""
        live = getattr(self, "live", None)
        return bool(live is not None and live.fresh())

    def room_reading(self) -> Optional[tuple]:
        """The bedroom temperature from the Pod's own room sensor: ``(°F, utc datetime)`` of the
        newest ``tempRoomC`` sample, however old (the caller decides how old is still useful).

        Eight Sleep only reports it inside a recorded session, 35-70 minutes late. A bedroom
        moves a degree or two an hour at most, so an hour-old reading is still the room, which is
        why this is NOT gated on physiology freshness the way ``read_frame.room_temp_f`` is."""
        phys = getattr(self, "_physiology", None) or {}
        c, ts = phys.get("room_temp_c"), phys.get("room_time")
        if c is None or ts is None:
            return None
        try:
            f = float(c) * 9.0 / 5.0 + 32.0
            d = _parse_iso(ts) if not isinstance(ts, datetime) else ts
        except Exception:
            return None
        if d is None or not math.isfinite(f) or not (40.0 <= f <= 100.0):
            return None
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return (round(f, 1), d)

    def bed_surface_reading(self) -> Optional[tuple]:
        """The bed SURFACE temperature from the Pod's cover sensor: ``(°F, utc datetime)`` of the
        newest ``tempBedC`` sample, however old. Like the room it arrives 35-70 min late, so
        ``read_frame.bed_temp_f`` (gated on physiology freshness, 20 min) is almost always None
        on this feed; this is the populated source, for the SHADOW surface loop only
        (controller.surface_loop) -- it is never the control law's feedback."""
        phys = getattr(self, "_physiology", None) or {}
        c, ts = phys.get("bed_temp_c"), phys.get("bed_time")
        if c is None or ts is None:
            return None
        try:
            f = float(c) * 9.0 / 5.0 + 32.0
            d = _parse_iso(ts) if not isinstance(ts, datetime) else ts
        except Exception:
            return None
        if d is None or not math.isfinite(f) or not (50.0 <= f <= 115.0):
            return None
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return (round(f, 2), d)

    def bed_breathing(self) -> Optional[dict]:
        """Breathing rate/regularity from the live feed (``eight_live.LiveState.breathing``)."""
        live = getattr(self, "live", None)
        try:
            b = live.breathing() if live is not None else None
        except Exception:
            return None
        if not b or not 6.0 <= b["rate"] <= 30.0:
            return None
        # median of the last 5 estimates: about one window in 30 still reads the 2x echo
        hist = getattr(self, "_breath_hist", None)
        if hist is None:
            from collections import deque
            hist = self._breath_hist = deque(maxlen=5)
        hist.append(b["rate"])
        rates = sorted(hist)
        return {"rate": rates[len(rates) // 2], "regularity": b["regularity"]}

    def _live_movement(self) -> Optional[float]:
        live = getattr(self, "live", None)
        return live.movement() if live is not None else None

    def _fused_presence(self, now_utc: datetime) -> Optional[bool]:
        """The live feed decides when it is running (seconds fresh); else the trends heart rate
        (30-40 minutes behind). See ``eight_live.LiveState.presence``."""
        live = getattr(self, "live", None)
        if live is not None:
            self.sensor_inventory["live"] = live.summary()
            p = live.presence()
            self.sensor_inventory["session_gap_min"] = self.eight_session_gap_min(now_utc, p)
            if p is not None:
                return p
        return self._presence(now_utc)

    def eight_session_gap_min(self, now_utc: datetime, live_presence: Optional[bool]) -> Optional[float]:
        """Minutes since Eight Sleep CLOSED its session while the bed still reads occupied, else
        None. Its presence call can drop a sleeper who never left (2026-12-01: closed at 00:08,
        the live feed read a person continuously after it); its heart rate, HRV, breathing and
        stages then stop until it opens a new session, so the controller must lean on the Watch
        and the bed's own signals. Nothing to report before the night's first session."""
        phys = self._physiology or {}
        if live_presence is not True or phys.get("session_open") or not phys.get("presence_end"):
            return None
        end = _parse_iso(phys.get("presence_end"))
        if end is None:
            return None
        gap = (now_utc - end).total_seconds() / 60.0
        return round(gap, 1) if 15.0 <= gap <= 16 * 60 else None

    async def fetch_watch_records(self, kind: str, start_utc: datetime,
                                  end_utc: datetime) -> list:
        """The Apple Watch samples Eight Sleep has synced from Apple Health (its app reads
        HealthKit on the phone): ``[(utc_iso, value, source_app)]``. ``kind`` is Eight Sleep's
        record type -- ``heart_rate`` or ``hrv`` (SDNN, ms); sleep stages are synced but NOT
        served (``sleep_stage`` is always empty). Paginated by ``nextToken``. Never raises."""
        out, token, pages = [], None, 0
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        while pages < 200:
            params = {"types": kind, "from": start_utc.strftime(fmt), "to": end_utc.strftime(fmt)}
            if token:
                params["nextToken"] = token
            try:
                r = await self._request(
                    "GET", f"{APP_API_URL}/users/{self._user_id}/health-integrations/metrics",
                    params=params)
            except Exception as exc:
                _LOGGER.info("health-sync %s fetch failed: %r", kind, exc)
                break
            pages += 1
            for rec in (r or {}).get("records") or []:
                d = (rec or {}).get("data") or {}
                t, v = d.get("startTime") or rec.get("timestamp"), d.get("value")
                try:
                    out.append((str(t), float(v), str(((rec or {}).get("source") or {}).get("app") or "")))
                except (TypeError, ValueError):
                    continue
            token = (r or {}).get("nextToken")
            if not token:
                break
        return out

    def _presence(self, now_utc: datetime) -> Optional[bool]:
        """Bed presence, or ``None`` when we genuinely cannot tell.

        NO physiology at all means we have NO INFORMATION -- it must not be reported as a
        confident "not in bed". This distinction is load-bearing downstream: ``False`` is
        treated as a positive bed-exit signal, and in particular
        ``LiveDaemon._read_frame_fused`` fuses the wearable only ``if frame.presence is not
        False`` (unknown still fuses, precisely "so we never lose data to a missing reading").

        On an account without an Autopilot membership the trends physiology pipeline is empty
        forever, so returning False here made presence permanently False -- which silently
        disabled Verity fusion entirely and left the controller with no HR/movement at all on
        exactly the setup the wearable exists to support. Report None instead: fusion proceeds,
        no false bed-exit fires, and the state machine still refuses to auto-enter INDUCTION on
        unknown presence (that requires an explicit "help me fall asleep"/nap, which forces it).
        """
        sample_dt = _parse_iso(self._physiology.get("sample_time"))
        if sample_dt is None or self._physiology.get("heart_rate") is None:
            return None
        age = (now_utc - sample_dt).total_seconds()
        if age < 600:
            return True
        # The trends feed runs 30-40 min behind: a sample 10-60 min old says nothing about now.
        # Reporting False there switched off the Watch's fusion and the live stage whenever the
        # live feed was quiet (2026-12-15 audit). Only a gap past an hour reads as out of bed.
        return False if age > 3600 else None

    def read_frame(self) -> SensorFrame:
        """Build a SensorFrame from the cached device + physiology reads (no network call)."""
        now = datetime.now()
        now_utc = datetime.now(timezone.utc)
        phys = self._physiology or {}
        device = self._device or {}
        side = self._corrected_side()

        device_level = device.get(f"{side}HeatingLevel")
        target_level = device.get(f"{side}TargetHeatingLevel")
        # The hub's water, settled after hours switched off, is the room (room_from_water).
        side_on = device.get(f"{side}NowHeating")
        if self._room_est_side not in (None, side):
            from sleepctl.controller.room_from_water import RoomFromWater
            self._room_est = RoomFromWater()    # that history was the other side's water
        self._room_est_side = side
        self._room_est.observe(now, device_level, side_on if isinstance(side_on, bool) else None)

        sample_dt = _parse_iso(phys.get("sample_time"))
        # SENSED-physiology freshness. The trends pipeline is session-gated: it is EMPTY for the
        # first ~15-30 min each night (no session yet) and can go stale if a session ends. We must
        # never close the thermal loop on absent/stale sensed data, so we gate every sensed field
        # on the age of its own sample. When not fresh -> null the sensed fields; the controller
        # then falls to safe OPEN-LOOP control (induction/maintenance targets still applied) rather
        # than either (a) closing on a stale/fake signal or (b) hard-freezing. ``data_age_seconds``
        # reports DEVICE freshness (poll recency), which is what should gate a true telemetry-freeze
        # HOLD -- distinct from "no session yet", which is normal and must not freeze induction.
        phys_fresh = sample_dt is not None and (now_utc - sample_dt).total_seconds() <= PHYSIOLOGY_STALE_S
        # Breathing: the bed's live feed (seconds old) first; Eight Sleep's value is hourly at
        # best and stops whenever it closes its session.
        breath = self.bed_breathing()
        if breath is not None:
            resp, resp_src = breath["rate"], "pod_live"
        else:
            resp = phys.get("respiratory_rate") if phys_fresh else None
            resp_src = "eightsleep" if resp is not None else None
        device_age = (now - self._last_update).total_seconds() if self._last_update else None

        frame = SensorFrame(
            timestamp=self._physiology_ts or now,
            stage=map_stage(phys.get("stage")) if phys_fresh else map_stage(None),
            stage_confidence=None,
            heart_rate=phys.get("heart_rate") if phys_fresh else None,
            hrv=phys.get("hrv") if phys_fresh else None,
            respiratory_rate=resp,
            movement=self._live_movement(),
            presence=self._fused_presence(now_utc),
            # SENSED tempBedC/tempRoomC only when fresh; else None -> open-loop (never circular).
            bed_temp_f=_c_to_f(phys.get("bed_temp_c")) if phys_fresh else None,
            room_temp_f=_c_to_f(phys.get("room_temp_c")) if phys_fresh else None,
            commanded_level=device_level,
            device_level=device_level,
            target_level=target_level,
            data_age_seconds=device_age,
            room_temp_est_f=self._room_est.estimate(now),
        )
        # which estimator supplied the breathing rate (sleep_onset compares like with like)
        frame.respiratory_rate_source = resp_src
        # Eight Sleep's 5-min heart rate as the stager's trailing history (a streaming wearable's
        # dense series replaces it in the daemon). Only while the newest point is current.
        if phys_fresh and phys.get("hr_history"):
            frame.hr_history = list(phys["hr_history"])
        # Eight Sleep's late stages, attached WHATEVER their freshness: they are history, and
        # the controller judges their age itself (backfill + nowcast). Toss-and-turn count of
        # the newest 5-min point, only while that point is fresh.
        segs = phys.get("stage_segments")
        if segs:
            frame.pod_stage_segments = list(segs)
        if phys_fresh and phys.get("tnt") is not None:
            frame.pod_tnt = phys.get("tnt")
        return frame

    def device_status(self) -> dict:
        """Rich live device health for the dashboard -- water/priming/online/schedule state
        plus the actual vs. commanded heating level, straight off the fast device GET."""
        d = self._device or {}
        side = self._corrected_side()
        target = d.get(f"{side}TargetHeatingLevel")
        now_active = d.get(f"{side}NowHeating")
        kelvin = d.get(f"{side}Kelvin") or {}
        sensor_info = d.get("sensorInfo") or {}
        return {
            "side": side,
            "assigned_side": self.assigned_side(),
            "online": d.get("online"),
            "has_water": d.get("hasWater"),
            "priming": d.get("priming"),
            "needs_priming": d.get("needsPriming"),
            "last_prime": d.get("lastPrime"),
            "last_low_water": d.get("lastLowWater"),
            "device_level": d.get(f"{side}HeatingLevel"),
            "device_target_level": target,
            "now_heating": bool(now_active) and target is not None and target > 0,
            "now_cooling": bool(now_active) and target is not None and target < 0,
            "side_on": now_active if isinstance(now_active, bool) else None,
            "external_schedule": {
                "activity": kelvin.get("currentActivity"),
                "target_level": kelvin.get("currentTargetLevel"),
                "active": kelvin.get("active"),
            },
            "sensor_connected": sensor_info.get("connected"),
            "firmware_version": d.get("firmwareVersion"),
            "last_heard": d.get("lastHeard"),
            "temp_available": d.get("isTemperatureAvailable"),
            "alarm": self._alarm_cache_readback(),
            "simulated": False,
        }

    def _alarm_cache_readback(self) -> Optional[dict]:
        return None  # populated on demand by set_wake_alarm's resolve step; best-effort only

    def get_current_level(self) -> int:
        return int((self._device or {}).get(f"{self._corrected_side()}HeatingLevel") or 0)

    # ------------------------------------------------------------------------- acting
    @staticmethod
    def _clamp(level: int) -> int:
        return max(-100, min(100, int(level)))

    async def set_heating_level(self, level: int, duration_s: int = 0) -> None:
        """Set the immediate heating level (turns the side on first, matching the app)."""
        level = self._clamp(level)
        await self.turn_on_side()
        url = f"{APP_API_URL}/users/{self._user_id}/temperature"
        await self._request("PUT", url, json_body={"currentLevel": level})
        await self._request("PUT", url, json_body={"timeBased": {"level": level, "durationSeconds": duration_s}})

    async def set_smart_level(self, level: int, sleep_stage: str) -> None:
        """Set the per-stage smart level (bedTimeLevel/initialSleepLevel/finalSleepLevel)."""
        possible = ("bedTimeLevel", "initialSleepLevel", "finalSleepLevel")
        if sleep_stage not in possible:
            raise ValueError(f"Invalid sleep stage {sleep_stage!r}. Should be one of {possible}")
        url = f"{APP_API_URL}/users/{self._user_id}/temperature"
        data = await self._request("GET", url)
        smart = (data or {}).get("smart", {}) or {}
        smart[sleep_stage] = self._clamp(level)
        await self._request("PUT", url, json_body={"smart": smart})

    #: The Pod's own sleep-phase levels: still applied at each phase change with Autopilot off.
    PHASE_LEVEL_KEYS = ("bedTimeLevel", "initialSleepLevel", "finalSleepLevel")

    async def park_phase_levels(self, level: int, tolerance: int = 2) -> dict:
        """Set the Pod's three sleep-phase levels to ``level`` in one write (only when one is
        more than ``tolerance`` away). With Autopilot off the Pod still jumps the bed to these
        at each phase change: 2026-12-03 00:19 "smart:initial" -> -20 and 04:22 "smart:final"
        -> +20 (temp-events ``actionType: smart``), each overridden by the pod guard ~50 s
        later. Parked at the controller's own level, a phase change moves nothing.
        Returns {"changed", "before", "level"}; ``smart.enabled`` is left as it is."""
        level = self._clamp(level)
        url = f"{APP_API_URL}/users/{self._user_id}/temperature"
        data = await self._request("GET", url)
        smart = dict((data or {}).get("smart", {}) or {})
        before = {k: smart.get(k) for k in self.PHASE_LEVEL_KEYS}
        if all(isinstance(v, (int, float)) and abs(int(v) - level) <= tolerance
               for v in before.values()):
            return {"changed": False, "before": before, "level": level}
        for k in self.PHASE_LEVEL_KEYS:
            smart[k] = level
        await self._request("PUT", url, json_body={"smart": smart})
        return {"changed": True, "before": before, "level": level}

    async def set_autopilot(self, enabled: bool) -> None:
        """Enable/disable Eight Sleep's Autopilot schedule for this side.

        Autopilot's dynamic *bedtime* engine (``currentState.type == 'smart:bedtime'``)
        continuously re-writes ``currentLevel`` to its own escalating targets, which
        overrides our commands within ~45 s. Setting ``smart.enabled = false`` is the
        validated way to take exclusive control **while the pod keeps actuating** --
        unlike away mode, which idles the device (target 0, no heating). Steering the
        static stage levels (``bedTimeLevel`` etc.) does *not* work: the dynamic engine
        ignores them and reasserts its own target (verified live).

        Stage levels are preserved (we GET the current ``smart`` object and only flip
        ``enabled``), so re-enabling restores the user's Autopilot exactly.
        """
        errors = []
        url = f"{APP_API_URL}/users/{self._user_id}/temperature"
        try:
            data = await self._request("GET", url)
            smart = dict((data or {}).get("smart", {}) or {})
            smart["enabled"] = bool(enabled)
            await self._request("PUT", url, json_body={"smart": smart})
        except Exception as exc:
            errors.append(exc)
        # The Pod 3's Autopilot is a separate switch (``level-suggestions-mode``): with the one
        # above already off, it still moved the level every 20-30 min all night (2026-12-01,
        # temp-events "autopilot-update"). Sleep tracking is unaffected by either.
        try:
            await self.set_level_suggestions(enabled)
        except Exception as exc:
            errors.append(exc)
        if len(errors) == 2:
            raise errors[-1]

    async def autopilot_enabled(self) -> Optional[bool]:
        """What the Pod 3's Autopilot switch reads right now (None if it cannot be read)."""
        try:
            cur = await self._request(
                "GET", f"{APP_API_URL}/users/{self._user_id}/level-suggestions-mode") or {}
        except Exception:
            return None
        v = cur.get("autopilotEnabled")
        return v if isinstance(v, bool) else None

    async def set_level_suggestions(self, enabled: bool) -> bool:
        """Turn Eight Sleep's Autopilot level adjustments on/off (``level-suggestions-mode``,
        the Pod 3 / current-app switch). Keeps the mode and options as they are. Returns True if
        a change was written, False if it was already in that state."""
        url = f"{APP_API_URL}/users/{self._user_id}/level-suggestions-mode"
        cur = await self._request("GET", url) or {}
        if cur.get("autopilotEnabled") is bool(enabled):
            return False
        body = dict(cur)
        body["autopilotEnabled"] = bool(enabled)
        await self._request("PUT", url, json_body=body)
        return True

    async def set_hot_flash(self, enabled: bool) -> bool:
        """Turn Eight Sleep's Hot Flash mode on/off, keeping its delta and duration. Returns True
        if a change was written.

        Hot Flash mode is a THIRD thermal controller inside the Pod, separate from Autopilot and
        the schedule: when it senses the sleeper warming it cools by ``levelDelta`` (this
        account: -100, the coldest the bed goes) for ``hotFlashDuration``. On 2026-12-01/02 it
        walked the bed to -100 six times, two of them straight after the user woke cold and
        turned it up, and every episode reads as plain "dial-update" events."""
        url = f"{APP_API_URL}/users/{self._user_id}/temperature/hot-flash-mode"
        cur = await self._request("GET", url) or {}
        if cur.get("enabled") is bool(enabled):
            return False
        body = {"hotFlashSettings": {"enabled": bool(enabled),
                                     "hotFlashDuration": cur.get("hotFlashDuration"),
                                     "levelDelta": cur.get("levelDelta")}}
        await self._request("PUT", url, json_body=body)
        return True

    async def set_schedule_enabled(self, enabled: bool) -> dict:
        """Enable/disable the account's recurring bedtime SCHEDULE for this side -- a mechanism
        SEPARATE from ``set_autopilot`` that can independently hold a target fighting ours even
        when Autopilot is off or unavailable.

        The real API shape is NOT what the vendored pyEight fork's ``set_bedtime_schedule``
        assumes. Verified live: the schedule is a single top-level ``currentSchedule`` OBJECT on
        ``GET .../temperature`` (not an array under ``settings``), and that field is READ-ONLY --
        PUTting it back through ``.../temperature`` is silently ignored, the value never changes.
        The only writable path is ``PUT .../bedtime`` with a ``schedules: [...]`` array.

        On a free account expect that write to fail with a real, server-side
        ``403 Subscription required`` -- verified live against this project's own account.
        Eight Sleep paywalls schedule editing; no client can work around it. This still attempts
        the write (harmless, and covers paid accounts or a future change) but reports the paywall
        distinctly so callers can log something actionable rather than a generic failure.

        Returns ``{"ok", "changed", "paywalled", "detail"}`` and never raises:
          - no schedule configured, or already in the requested state -> ok=True, changed=False
          - write accepted -> ok=True, changed=True
          - refused by the subscription paywall -> ok=False, paywalled=True
          - any other failure (network, auth, ...) -> ok=False, paywalled=False
        """
        url = f"{APP_API_URL}/users/{self._user_id}/temperature"
        try:
            data = await self._request("GET", url)
        except EightSleepRequestError as exc:
            return {"ok": False, "changed": False, "paywalled": False,
                    "detail": f"could not read current schedule: {exc}"}
        sched = dict((data or {}).get("currentSchedule") or {})
        if not sched:
            return {"ok": True, "changed": False, "paywalled": False,
                    "detail": "no schedule configured"}
        if sched.get("enabled") == bool(enabled):
            return {"ok": True, "changed": False, "paywalled": False,
                    "detail": "schedule already in the requested state"}
        sched["enabled"] = bool(enabled)
        body = {
            "scheduleType": (data or {}).get("scheduleType", "timeBased"),
            "smart": (data or {}).get("smart", {}),
            "schedules": [sched],
        }
        try:
            await self._request("PUT", f"{APP_API_URL}/users/{self._user_id}/bedtime",
                                json_body=body)
            return {"ok": True, "changed": True, "paywalled": False, "detail": "schedule updated"}
        except EightSleepRequestError as exc:
            paywalled = "403" in str(exc) or "subscription" in str(exc).lower()
            return {"ok": False, "changed": False, "paywalled": paywalled, "detail": str(exc)}

    async def turn_on_side(self) -> None:
        url = f"{APP_API_URL}/users/{self._user_id}/temperature"
        await self._request("PUT", url, json_body={"currentState": {"type": "smart"}})

    async def turn_off_side(self) -> None:
        url = f"{APP_API_URL}/users/{self._user_id}/temperature"
        await self._request("PUT", url, json_body={"currentState": {"type": "off"}})

    async def is_away(self) -> Optional[bool]:
        """Authoritative away-mode read (``GET /away-mode -> isAway``). Returns
        ``None`` on error so callers can distinguish 'unknown' from 'not away'.
        Away mode idles the pod to target 0 and makes ``currentDevice.side``
        report ``away``, so the daemon uses this to self-heal an away flag it
        never set (e.g. Eight Sleep's own app/Autopilot enabling it)."""
        try:
            data = await self._request("GET", f"{APP_API_URL}/users/{self._user_id}/away-mode")
        except EightSleepRequestError:
            return None
        return bool((data or {}).get("isAway")) if isinstance(data, dict) else None

    async def set_away_mode(self, enabled: bool) -> None:
        action = "start" if enabled else "end"
        # 24h-ago UTC timestamp makes the API apply the transition immediately (matches the
        # behavior verified against pyEight/the live API).
        stamp = (datetime.utcnow() - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        url = f"{APP_API_URL}/users/{self._user_id}/away-mode"
        await self._request("PUT", url, json_body={"awayPeriod": {action: stamp}})

    async def prime_pod(self) -> None:
        """A 409 means a priming task is already running -- benign, swallowed."""
        url = f"{APP_API_URL}/devices/{self._device_id}/priming/tasks"
        data = {"notifications": {"users": [self._user_id], "meta": "rePriming"}}
        try:
            await self._request("POST", url, json_body=data)
        except EightSleepRequestError as exc:
            if "409" in str(exc):
                return
            raise

    async def increment_level(self, offset: int) -> None:
        url = f"{APP_API_URL}/users/{self._user_id}/temperature"
        current = await self._request("GET", url)
        new_level = self._clamp(int((current or {}).get("currentLevel", 0)) + int(offset))
        await self._request("PUT", url, json_body={"currentLevel": new_level})

    async def _resolve_alarm_id(self) -> Optional[str]:
        """Return an existing alarm id on the device, caching it. The alarm API can only
        MODIFY an existing alarm (verified live: unknown ids 400/404) -- one wake-alarm
        slot must already exist on the device (created once via the app)."""
        if self._alarm_id:
            return self._alarm_id
        try:
            data = await self._request("GET", f"{APP_API_URL}/users/{self._user_id}/alarms")
        except EightSleepRequestError:
            return None
        alarms = (data or {}).get("alarms") or []
        self._alarm_id = alarms[0]["id"] if alarms and isinstance(alarms[0], dict) else None
        if alarms and isinstance(alarms[0], dict):
            self._alarm_pattern = ((alarms[0].get("vibration") or {}).get("pattern")) or None
        return self._alarm_id

    async def refresh_app_alarm(self) -> Optional[dict]:
        """The alarm as set in the Eight Sleep app (time, enabled, vibration, next ring), cached in
        ``self.app_alarm`` for the daemon to adopt as tonight's wake. Never raises."""
        try:
            data = await self._request("GET", f"{APP_API_URL}/users/{self._user_id}/alarms")
        except Exception:
            return getattr(self, "app_alarm", None)
        alarms = [a for a in (data or {}).get("alarms") or [] if isinstance(a, dict)]
        self.alarm_slots = alarms
        live = [a for a in alarms if a.get("enabled") and a.get("nextTimestamp")]
        a = min(live, key=lambda x: str(x.get("nextTimestamp"))) if live else None
        self.app_alarm = None if a is None else {
            "time": str(a.get("time") or "")[:5], "next": a.get("nextTimestamp"),
            "vibration": dict(a.get("vibration") or {}),
            "smart": dict(a.get("smart") or {}),
            "skipped": self._skipped_past(a),
            "set_by_us": str(a.get("time") or "")[:5] == getattr(self, "_alarm_written_time", None)}
        if a is not None:
            self._alarm_id = self._alarm_id or a.get("id")
            self._alarm_pattern = (a.get("vibration") or {}).get("pattern") or None
        return self.app_alarm

    def _full_alarm_payload(
        self, alarm_id: str, *, enabled: bool, time_str: str,
        vibration_enabled: bool, vibration_power: int, vibration_pattern: str,
        thermal_enabled: bool, thermal_level: int,
        audio_enabled: bool, audio_level: int, audio_track: str,
        smart_light_sleep: bool, smart_sleep_cap: bool, smart_sleep_cap_minutes: int,
        weekdays: Optional[dict] = None,
    ) -> dict:
        """The FULL alarm payload -- the convenience per-field PUTs are buggy/clobber each
        other server-side (see docs/THERMAL_WATER_LOOP_DEBUGGING.md); every field must be
        specified on every write."""
        return {
            "id": alarm_id,
            "enabled": enabled,
            "time": time_str,
            "repeat": {
                "enabled": True,
                "weekDays": weekdays or {
                    "monday": True, "tuesday": True, "wednesday": True,
                    "thursday": True, "friday": True, "saturday": True, "sunday": True,
                },
            },
            "vibration": {
                "enabled": vibration_enabled,
                "powerLevel": self._clamp(vibration_power) if vibration_power else 0,
                "pattern": vibration_pattern,
            },
            "thermal": {"enabled": thermal_enabled, "level": self._clamp(thermal_level)},
            "smart": {
                "lightSleepEnabled": smart_light_sleep,
                "sleepCapEnabled": smart_sleep_cap,
                "sleepCapMinutes": smart_sleep_cap_minutes,
            },
            "audio": {"enabled": audio_enabled, "trackId": audio_track, "level": audio_level},
            "snoozing": False,
        }

    async def probe_alarm_capability(self) -> dict:
        """Can this account still WRITE the Pod's alarm? Answered by trying, not by guessing.

        Eight Sleep moved alarm editing behind a subscription in the app. That tells us nothing
        about the API: a paywall enforced only in the app UI leaves the endpoint working, and the
        controller has always gone straight to the API with the user's own credentials rather than
        through the app. The only honest way to know which it is, is to attempt the write.

        So: read the existing alarm and PUT IT BACK BYTE-FOR-BYTE. A no-op write changes nothing
        about the alarm — same time, same enabled state, same everything — while proving whether
        the server accepts writes at all. Read-only in effect, write-path in what it tests.

        Returns ``{"ok", "writable", "alarm_id", "status", "detail", "remedy"}``. Never raises.
        """
        out = {"ok": False, "writable": False, "alarm_id": None, "status": None,
               "detail": "", "remedy": None}
        try:
            data = await self._request("GET", f"{APP_API_URL}/users/{self._user_id}/alarms")
        except Exception as exc:
            out["detail"] = f"could not list alarms: {exc}"
            out["remedy"] = "check credentials / connectivity, then re-run"
            return out

        alarms = (data or {}).get("alarms") or []
        if not alarms or not isinstance(alarms[0], dict):
            out["ok"] = True
            out["detail"] = "no alarm slot exists on this account"
            out["remedy"] = ("the API can only MODIFY an existing alarm, never create one — make "
                             "one wake alarm in the Eight Sleep app once and re-run this probe")
            return out

        existing = alarms[0]
        out["alarm_id"] = existing.get("id")
        out["ok"] = True

        # Echo the alarm back exactly as the server reported it. Fall back to the current
        # structure field-by-field so a missing sub-object can't turn the no-op into a change.
        vib = existing.get("vibration") or {}
        therm = existing.get("thermal") or {}
        audio = existing.get("audio") or {}
        smart = existing.get("smart") or {}
        repeat = existing.get("repeat") or {}
        payload = self._full_alarm_payload(
            existing.get("id"),
            enabled=bool(existing.get("enabled", False)),
            time_str=str(existing.get("time", "07:00:00")),
            vibration_enabled=bool(vib.get("enabled", False)),
            vibration_power=int(vib.get("powerLevel", 0) or 0),
            vibration_pattern=str(vib.get("pattern", "INTENSE")),
            thermal_enabled=bool(therm.get("enabled", False)),
            thermal_level=int(therm.get("level", 0) or 0),
            audio_enabled=bool(audio.get("enabled", False)),
            audio_level=int(audio.get("level", 0) or 0),
            audio_track=str(audio.get("trackId", "futuristic")),
            smart_light_sleep=bool(smart.get("lightSleepEnabled", False)),
            smart_sleep_cap=bool(smart.get("sleepCapEnabled", False)),
            smart_sleep_cap_minutes=int(smart.get("sleepCapMinutes", 0) or 0),
            weekdays=repeat.get("weekDays"),
        )
        try:
            await self._request(
                "PUT", f"{APP_API_URL}/users/{self._user_id}/alarms/{existing.get('id')}",
                json_body=payload)
            out["writable"] = True
            out["detail"] = ("the alarm API accepted a write — the controller can drive vibration "
                             "normally, whatever the app UI says")
            return out
        except Exception as exc:
            msg = str(exc)
            out["detail"] = f"the alarm API refused the write: {msg}"
            if "402" in msg or "403" in msg:
                out["remedy"] = ("the refusal is server-side, so no client can work around it. "
                                 "The controller falls back to waking you with the thermal ramp "
                                 "and the Hue sunrise, which it drives itself — see "
                                 "wake_fallback_enabled in config.")
            else:
                out["remedy"] = "unexpected refusal — re-run; if it persists, read the status above"
            return out

    async def set_thermal_alarm(self, alarm_id, time, thermal_level: int) -> None:
        """Program a thermal-only alarm (vibration + audio disabled for silence)."""
        target_id = alarm_id or await self._resolve_alarm_id()
        if target_id is None:
            raise RuntimeError("No alarm slot exists on the Pod to drive (create one in the app first).")
        payload = self._full_alarm_payload(
            target_id, enabled=True, time_str=str(time),
            vibration_enabled=False, vibration_power=0, vibration_pattern="INTENSE",
            thermal_enabled=True, thermal_level=thermal_level,
            audio_enabled=False, audio_level=0, audio_track="futuristic",
            smart_light_sleep=True, smart_sleep_cap=True, smart_sleep_cap_minutes=0,
        )
        await self._request("PUT", f"{APP_API_URL}/users/{self._user_id}/alarms/{target_id}", json_body=payload)

    _WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

    @classmethod
    def _weekdays_ringing_on(cls, weekdays, day: Optional[datetime]) -> dict:
        """The slot's own repeat days, plus the day the alarm must ring on.

        The alarm slot is the user's app alarm: writing it with every day on turned a weekday
        alarm into a daily one. Its days are kept; only the day of the ring we need is added
        (a weekday-only slot would otherwise never ring a Saturday wake)."""
        out = {d: bool((weekdays or {}).get(d)) for d in cls._WEEKDAYS} if isinstance(
            weekdays, dict) else {d: False for d in cls._WEEKDAYS}
        if day is not None:
            out[cls._WEEKDAYS[day.weekday()]] = True
        return out

    def _next_occurrence(self, time_str: str) -> Optional[datetime]:
        """The next wall-clock moment (Pod-local) an ``HH:MM[:SS]`` alarm time rings."""
        try:
            hh, mm = (int(x) for x in str(time_str)[:5].split(":"))
            now = self._local_now()
            cand = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            return cand if cand > now else cand + timedelta(days=1)
        except Exception:
            return None

    async def _alarm_slot(self, alarm_id: Optional[str] = None) -> Optional[dict]:
        """The alarm slot as the server has it now (the one we drive), or None."""
        data = await self._request("GET", f"{APP_API_URL}/users/{self._user_id}/alarms")
        alarms = [a for a in (data or {}).get("alarms") or [] if isinstance(a, dict)]
        if not alarms:
            return None
        if alarm_id:
            for a in alarms:
                if a.get("id") == alarm_id:
                    return a
        return alarms[0]

    async def set_wake_alarm(self, spec) -> None:
        """Program the heat + gentle-vibration smart wake alarm (audio OFF for silence).

        The slot's repeat days are kept (plus the deadline's own day). A wake with no vibration
        (power 0) does not rewrite the user's alarm into a silent one: the slot is left alone
        unless it would buzz at this deadline (or at the time we last wrote), when its vibration
        is switched off."""
        time_val = spec.time
        time_str = time_val.strftime("%H:%M:%S") if isinstance(time_val, datetime) else str(time_val)
        if len(time_str) == 5:
            time_str += ":00"
        if isinstance(time_val, datetime):
            try:
                passed = time_val.timestamp() <= self._local_now().timestamp()
            except Exception:
                passed = False
            if passed:
                return            # a deadline already past would only arm TOMORROW's ring
        alarm_id = await self._resolve_alarm_id()
        if alarm_id is None:
            raise RuntimeError(
                "No alarm slot exists on the Pod to drive. Create one wake alarm in the "
                "Eight Sleep app once -- sleepctl then manages its time/level silently."
            )
        slot = await self._alarm_slot(alarm_id)
        power = max(0, min(100, int(spec.vibration_power or 0)))
        if power <= 0:
            vib = (slot or {}).get("vibration") or {}
            slot_time = str((slot or {}).get("time") or "")[:5]
            if not (slot and slot.get("enabled") and vib.get("enabled")):
                return                    # nothing on the Pod can buzz: nothing to write
            if slot_time not in (time_str[:5], getattr(self, "_alarm_written_time", None)):
                return                    # the user's own alarm at another time: theirs
        day = time_val if isinstance(time_val, datetime) else self._next_occurrence(time_str)
        weekdays = self._weekdays_ringing_on(
            ((slot or {}).get("repeat") or {}).get("weekDays"), day)
        payload = self._full_alarm_payload(
            alarm_id, enabled=True, time_str=time_str,
            vibration_enabled=power > 0,
            vibration_power=power,
            # the pattern chosen in the app; RISE (starts gentle, builds) if none known
            vibration_pattern=getattr(self, "_alarm_pattern", None) or "RISE",
            thermal_enabled=False, thermal_level=50,
            audio_enabled=False, audio_level=0, audio_track="futuristic",
            # The Pod's own light-sleep window is OFF: the controller picks the moment inside
            # the window and rings the Pod then (ring_now); the Pod's alarm is the exact
            # deadline backstop, not a second smart alarm firing on its own schedule.
            smart_light_sleep=False, smart_sleep_cap=False,
            smart_sleep_cap_minutes=0,
            weekdays=weekdays,
        )
        # Armed for tonight: a skip left by an earlier clear or "I'm awake" must not eat it.
        payload["skipNext"] = False
        self._remember_slot(slot, time_str[:5], day)
        await self._request("PUT", f"{APP_API_URL}/users/{self._user_id}/alarms/{alarm_id}", json_body=payload)
        self._alarm_written_time = time_str[:5]

    async def cancel_wake_alarm(self, deadline_unix: Optional[float] = None,
                                ours: bool = False) -> dict:
        """The armed wake was cleared (or the sleeper is up): the deadline alarm WE wrote must
        not ring. Its next ring is skipped (the slot, its time and its days are the user's and
        stay as they are). Only when the slot rings at that deadline, we wrote it (``ours``, or
        the time this process wrote), and the deadline is still ahead."""
        out = {"cancelled": False}
        if deadline_unix is None:
            return out
        now = self._local_now()
        if float(deadline_unix) <= now.timestamp():
            return out
        try:
            dl = datetime.fromtimestamp(float(deadline_unix), now.tzinfo)
        except Exception:
            dl = datetime.fromtimestamp(float(deadline_unix))
        hhmm = dl.strftime("%H:%M")
        slot = await self._alarm_slot(self._alarm_id)
        if not slot or not slot.get("enabled") or str(slot.get("time") or "")[:5] != hhmm:
            return out
        if not (ours or getattr(self, "_alarm_written_time", None) == hhmm):
            return out
        body = {k: v for k, v in slot.items() if k not in self._ALARM_SERVER_FIELDS}
        body["skipNext"] = True
        await self._request("PUT", f"{APP_API_URL}/users/{self._user_id}/alarms/{slot['id']}",
                            json_body=body)
        out.update(cancelled=True, time=hhmm)
        return out

    # ------------------------------------------------- "no alarm tonight" means no alarm
    # 2026-12-27: tonight's alarm was cleared at 21:56; it had been set in the Eight Sleep app, so
    # ``cancel_wake_alarm`` (only alarms WE wrote) left it on the Pod and it buzzed at 07:36.

    #: Every alarm slot as last read (None = never read).
    alarm_slots: Optional[list] = None
    #: The slot as it was before our one-night write: {"body", "written", "deadline_unix"}.
    slot_before: Optional[dict] = None
    #: An alarm is taken to be buzzing for this long after its time.
    RING_MAX_S = 15 * 60.0

    @staticmethod
    def _iso_unix(value) -> Optional[float]:
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
        except Exception:
            return None

    def _rings_on(self, slot: dict, moment: datetime) -> bool:
        rep = slot.get("repeat") or {}
        days = rep.get("weekDays")
        if rep.get("enabled") is False or not isinstance(days, dict) or not any(days.values()):
            return True                           # a one-off alarm rings at its next occurrence
        return bool(days.get(self._WEEKDAYS[moment.weekday()]))

    def slot_ring_unix(self, slot: dict) -> Optional[float]:
        """When ``slot`` rings next, whatever its skip says (None = it is off or unreadable). From
        its time and days, not ``nextTimestamp``: a cached one goes stale."""
        if not slot or not slot.get("enabled"):
            return None
        first = self._next_occurrence(str(slot.get("time") or ""))
        if first is None:
            return self._iso_unix(slot.get("nextTimestamp"))
        for d in range(8):
            t = first + timedelta(days=d)
            if self._rings_on(slot, t):
                return t.timestamp()
        return None

    def _slot_skipped(self, slot: dict, ring_unix: float) -> bool:
        """Will the server skip the ring at ``ring_unix``?"""
        if slot.get("skipNext"):
            return True
        for key in ("skippedUntil", "dismissedUntil"):
            u = self._iso_unix(slot.get(key)) if slot.get(key) else None
            if u is not None and u >= ring_unix:
                return True
        return False

    def _skipped_past(self, slot: dict) -> bool:
        """The server says the next ring is skipped (a stale ``skipNext`` alone is not proof)."""
        nxt, sk = self._iso_unix(slot.get("nextTimestamp")), self._iso_unix(slot.get("skippedUntil"))
        return bool(nxt and sk and sk >= nxt)

    def due_alarms(self, until_unix: float, slots: Optional[list] = None) -> Optional[list]:
        """The slots that will ring before ``until_unix``; None when never read."""
        slots = self.alarm_slots if slots is None else slots
        if slots is None:
            return None
        out = []
        for s in slots:
            r = self.slot_ring_unix(s)
            if r is not None and r < float(until_unix) and not self._slot_skipped(s, r):
                out.append(s)
        return out

    def ringing_alarms(self, slots: Optional[list] = None) -> list:
        """The slots whose ring began within the last ``RING_MAX_S`` and was not stopped."""
        now, out = self._local_now(), []
        done = getattr(self, "_dismissed", {})
        for s in (self.alarm_slots if slots is None else slots) or []:
            try:
                hh, mm = (int(x) for x in str(s.get("time"))[:5].split(":"))
            except Exception:
                continue
            t = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if t > now:
                t -= timedelta(days=1)
            if (s.get("enabled") and (now - t).total_seconds() < self.RING_MAX_S
                    and self._rings_on(s, t) and not self._slot_skipped(s, t.timestamp())
                    and done.get(s.get("id")) != t.timestamp()):
                out.append(s)
        return out

    async def _read_slots(self) -> list:
        data = await self._request("GET", f"{APP_API_URL}/users/{self._user_id}/alarms")
        self.alarm_slots = [a for a in (data or {}).get("alarms") or [] if isinstance(a, dict)]
        return self.alarm_slots

    async def _put_slot(self, slot: dict, **change) -> None:
        body = {k: v for k, v in slot.items() if k not in self._ALARM_SERVER_FIELDS}
        body.update(change)
        await self._request("PUT", f"{APP_API_URL}/users/{self._user_id}/alarms/{slot['id']}",
                            json_body=body)

    async def stop_any_ring(self) -> list:
        """Stop whatever alarm is buzzing the bed now, whoever set it. A dismiss sent with
        nothing ringing could eat the next ring, so it goes only to a slot whose time has just
        passed. Returns the times stopped. Raises when the Pod can't be reached."""
        out = []
        for s in self.ringing_alarms(await self._read_slots()):
            await self._request("PUT", f"{APP_API_URL}/users/{self._user_id}/alarms/"
                                       f"{s['id']}/dismiss",
                                json_body={"ignoreDeviceErrors": False})
            now = self._local_now()
            hh, mm = (int(x) for x in str(s["time"])[:5].split(":"))
            t = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            t = t if t <= now else t - timedelta(days=1)
            self._dismissed = {**getattr(self, "_dismissed", {}), s["id"]: t.timestamp()}
            out.append(str(s["time"])[:5])
        return out

    async def quiet_alarms(self, until_unix: float, only: Optional[list] = None) -> dict:
        """No alarm rings before ``until_unix``, whoever set it: each one due has its next ring
        skipped, then the slots are READ BACK. One the skip did not take on is switched off and
        returned in ``paused`` for the caller to switch back on later. ``only``: just these
        ``HH:MM`` times (an alarm set since is a new alarm). Raises when the Pod can't be read.

        ``{"times": [quieted], "still_on": [times], "paused": [slot ids]}``"""
        def wanted(slots):
            return [s for s in self.due_alarms(until_unix, slots) or []
                    if only is None or str(s.get("time") or "")[:5] in only]
        due = wanted(await self._read_slots())
        times, paused = sorted({str(s.get("time") or "")[:5] for s in due}), []
        for s in due:
            await self._put_slot(s, skipNext=True)
        left = wanted(await self._read_slots()) if due else []
        for s in left:
            await self._put_slot(s, enabled=False)
            paused.append(s["id"])
        if left:
            left = wanted(await self._read_slots())
        return {"times": times, "still_on": [str(s.get("time") or "")[:5] for s in left],
                "paused": paused}

    async def unquiet_alarms(self, times: Optional[list] = None, paused: Optional[list] = None,
                             keep_skip: bool = False) -> None:
        """Undo :meth:`quiet_alarms`: the slots at ``times`` ring again (``keep_skip`` leaves
        their skip) and the ``paused`` slots are switched back on."""
        for s in await self._read_slots():
            change = {}
            if s.get("id") in (paused or []) and not s.get("enabled"):
                change["enabled"] = True
            if (not keep_skip and s.get("skipNext")
                    and str(s.get("time") or "")[:5] in (times or [])):
                change["skipNext"] = False
            if change:
                await self._put_slot(s, **change)

    def _remember_slot(self, slot: Optional[dict], written: str, day: Optional[datetime]) -> None:
        """Keep the slot as it was before our first write of this wake. The slot repeats: an
        alarm set here for one night used to stay in it and ring every night after."""
        if not slot or not slot.get("id"):
            return
        prev = self.slot_before
        ours = bool(prev and prev.get("written") == str(slot.get("time") or "")[:5]
                    and (prev.get("body") or {}).get("id") == slot.get("id"))
        body = prev["body"] if ours else {
            k: v for k, v in (getattr(self, "_ring_restore", None) or slot).items()
            if k not in self._ALARM_SERVER_FIELDS}
        self.slot_before = {"body": body, "written": written,
                            "deadline_unix": day.timestamp() if day is not None else None}

    async def put_back_slot(self, skip_before_unix: float) -> Optional[dict]:
        """The one-night wake is over: the slot is put back as the user had it. Its own ring
        before ``skip_before_unix`` (this same morning) is skipped. Changed since in the Eight
        Sleep app: left as it is. Raises when the write fails (the caller retries)."""
        prev = self.slot_before
        if not prev:
            return None
        body = dict(prev.get("body") or {})
        slot = next((s for s in await self._read_slots() if s.get("id") == body.get("id")), None)
        if slot is None or str(slot.get("time") or "")[:5] != prev.get("written"):
            self.slot_before = None
            return {"put_back": False}
        ring = self.slot_ring_unix(body)
        body["skipNext"] = bool(ring is not None and ring < float(skip_before_unix))
        await self._put_slot(body)
        self.slot_before = None
        self._alarm_written_time = None
        return {"put_back": True, "time": str(body.get("time") or "")[:5],
                "enabled": bool(body.get("enabled"))}

    #: Server-managed alarm fields that must not be written back.
    _ALARM_SERVER_FIELDS = ("nextTimestamp", "startTimestamp", "endTimestamp", "dismissedUntil",
                            "skippedUntil", "snoozedUntil")

    def _local_now(self) -> datetime:
        """Now in the Pod's timezone (alarm times are local wall-clock)."""
        try:
            from zoneinfo import ZoneInfo
            return datetime.now(ZoneInfo(self.timezone or "UTC"))
        except Exception:
            return datetime.now()

    async def ring_now(self, vibration_power: int, lead_s: float = 45.0) -> dict:
        """Make the Pod vibrate NOW: move its alarm to the next whole minute at least ``lead_s``
        ahead, exact (no Pod smart window), with the app's pattern (RISE starts gentle and
        builds). The original alarm is kept in memory for :meth:`restore_alarm`. This is the
        method verified on the user's bed (the alarm-moved-a-minute-ahead buzz test)."""
        alarms = ((await self._request("GET", f"{APP_API_URL}/users/{self._user_id}/alarms"))
                  or {}).get("alarms") or []
        if not alarms:
            raise RuntimeError("no alarm slot on the Pod")
        orig = alarms[0]
        if getattr(self, "_ring_restore", None) is None:
            self._ring_restore = {k: v for k, v in orig.items()
                                  if k not in self._ALARM_SERVER_FIELDS}
        now = self._local_now()
        fire = (now + timedelta(seconds=lead_s)).replace(second=0, microsecond=0) \
            + timedelta(minutes=1)
        vib = orig.get("vibration") or {}
        payload = self._full_alarm_payload(
            orig["id"], enabled=True, time_str=fire.strftime("%H:%M:%S"),
            vibration_enabled=True,
            vibration_power=max(10, min(100, int(vibration_power or vib.get("powerLevel") or 50))),
            vibration_pattern=vib.get("pattern") or getattr(self, "_alarm_pattern", None) or "RISE",
            thermal_enabled=False, thermal_level=50,
            audio_enabled=False, audio_level=0, audio_track="futuristic",
            smart_light_sleep=False, smart_sleep_cap=False, smart_sleep_cap_minutes=0,
            # The slot's own days (restored afterwards), plus the day of this ring: a ring on a
            # day the slot is off (a Saturday, past midnight) would otherwise never sound.
            weekdays=self._weekdays_ringing_on(
                (orig.get("repeat") or {}).get("weekDays"), fire))
        await self._request("PUT", f"{APP_API_URL}/users/{self._user_id}/alarms/{orig['id']}",
                            json_body=payload)
        self._alarm_written_time = fire.strftime("%H:%M")
        return {"fire": fire.isoformat(), "fire_unix": fire.timestamp(),
                "orig": dict(self._ring_restore or {})}

    async def stop_ringing(self) -> bool:
        """Stop the Pod vibrating now (snooze): dismiss the alarm slot's current ring. The slot,
        its time and its days stay as they are. Returns whether a dismiss was sent."""
        slot = await self._alarm_slot(getattr(self, "_alarm_id", None))
        if not slot or not slot.get("id"):
            return False
        await self._request("PUT", f"{APP_API_URL}/users/{self._user_id}/alarms/"
                                   f"{slot['id']}/dismiss",
                            json_body={"ignoreDeviceErrors": False})
        return True

    async def restore_alarm(self, skip_today: bool = True,
                            orig: Optional[dict] = None,
                            deadline_unix: Optional[float] = None) -> Optional[dict]:
        """Put back the alarm :meth:`ring_now` moved. With ``skip_today`` the restored alarm skips
        its next ring when that ring is this wake's deadline still to come (the sleeper is
        already up); a deadline already past needs no skip (the next ring is tomorrow's).

        ``deadline_unix``: the deadline's real moment. "Still ahead today" on the wall clock got
        a ring across midnight wrong (rung 23:50 for a 00:10 alarm, up at 23:55: 00:10 is not
        "later today", so it was not skipped). Without it, the alarm's next occurrence within
        12 hours counts as this wake's."""
        # ``orig``: the copy the daemon persisted, so a restart between the ring and the restore
        # still puts the user's alarm back.
        orig = orig or getattr(self, "_ring_restore", None)
        if not orig:
            return None
        orig = {k: v for k, v in orig.items() if k not in self._ALARM_SERVER_FIELDS}
        body = dict(orig)
        try:
            await self._request("PUT", f"{APP_API_URL}/users/{self._user_id}/alarms/"
                                       f"{orig['id']}/dismiss",
                                json_body={"ignoreDeviceErrors": False})
        except Exception:
            pass                                  # not ringing any more: nothing to dismiss
        now = self._local_now()
        skip = False
        try:
            if deadline_unix is not None:
                skip = bool(skip_today and float(deadline_unix) > now.timestamp())
            else:
                nxt = self._next_occurrence(str(orig.get("time", "00:00")))
                skip = bool(skip_today and nxt is not None
                            and (nxt - now) <= timedelta(hours=12))
        except Exception:
            skip = False
        body["skipNext"] = skip
        await self._request("PUT", f"{APP_API_URL}/users/{self._user_id}/alarms/{orig['id']}",
                            json_body=body)
        self._ring_restore = None
        self._alarm_written_time = str(orig.get("time", ""))[:5] or None
        return {"time": orig.get("time"), "skip_next": skip}

    async def fetch_night_summary(self, date: str) -> NightSummary:  # pragma: no cover
        # Best-effort: leave detailed nightly-metric mapping to the storage/nightly layer,
        # which already reconstructs summaries from persisted frames; this stays a stub for
        # interface parity with the pyEight adapter.
        return NightSummary(date=date)

    async def probe(self) -> dict:  # pragma: no cover - requires live device
        """Live per-field capability probe -- mirrors the pyEight adapter's ``probe()``."""
        await self.update()
        frame = self.read_frame()
        status = self.device_status()

        fields = {
            "current_heart_rate": frame.heart_rate,
            "current_hrv": frame.hrv,
            "current_breath_rate": frame.respiratory_rate,
            "current_sleep_stage": frame.stage.value if frame.stage else None,
            "current_bed_temp": frame.bed_temp_f,
            "current_room_temp": frame.room_temp_f,
            "bed_presence": frame.presence,
            "heating_level": frame.device_level,
            "target_heating_level": frame.target_level,
        }
        fields = {k: {"available": v is not None, "value": v} for k, v in fields.items()}

        commands = {
            name: True
            for name in ("set_heating_level", "set_smart_level", "set_thermal_alarm",
                        "set_wake_alarm", "turn_on_side", "turn_off_side")
        }

        warnings = []
        for core in ("current_heart_rate", "current_sleep_stage", "heating_level"):
            if not fields[core]["available"]:
                warnings.append(f"Core field '{core}' is unavailable on this device/session.")
        if status.get("online") is False:
            warnings.append("Device reports offline.")

        return {
            "is_pod_with_cooling": True,
            "has_base": False,
            "side": self.side,
            "fields": fields,
            "commands": commands,
            "warnings": warnings,
            "device_data_keys": sorted((self._device or {}).keys()),
        }

    def capabilities(self) -> dict:
        return {
            "source": "eightsleep_direct",
            "real_time": False,
            "biometric_latency": ("device state (water/level/online) ~150ms real-time; "
                                  "physiology (HR/HRV/RR/stage) batch trends, minutes lag"),
            "fields_expected": [
                "current_heart_rate", "current_hrv", "current_breath_rate",
                "current_sleep_stage", "current_bed_temp", "current_room_temp",
                "bed_presence", "device_level", "target_level",
            ],
            "commands_expected": [
                "set_heating_level", "set_smart_level", "set_thermal_alarm",
                "set_wake_alarm", "turn_on_side", "turn_off_side", "set_away_mode",
                "prime_pod", "increment_level",
            ],
            "note": "Direct client (no pyEight). Validate against the real Pod with "
                    "`sleepctl calibrate`.",
        }


# --------------------------------------------------------------------------------------
# Wiring helper: EIGHTSLEEP_CLIENT=direct|pyeight toggle (default "direct"), with automatic
# fallback to the pyEight-backed client. Self-contained here so callers (run_daemon.py,
# cli.py) need only one import + one call, and never touch eightsleep_cloud.py's internals.
# --------------------------------------------------------------------------------------


def _client_choice_from_env(prefer: Optional[str] = None) -> str:
    return (prefer or os.environ.get("EIGHTSLEEP_CLIENT", "direct")).strip().lower()


async def build_eightsleep_client(
    email: str,
    password: str,
    timezone: str = "UTC",
    side: str = "left",
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
    *,
    prefer: Optional[str] = None,
    **direct_kwargs: Any,
):
    """Construct + connect an Eight Sleep client honoring ``EIGHTSLEEP_CLIENT`` (or the
    explicit ``prefer`` override): ``"direct"`` (default) builds this module's
    ``EightSleepDirectClient``; ``"pyeight"`` builds the legacy pyEight-backed
    ``eightsleep_cloud.EightSleepClient``. If the direct client fails to import (e.g. the
    optional ``aiohttp``/``[eightsleep]`` extra isn't installed) or fails to connect (auth
    error, network error, no Pod registered, ...), this transparently falls back to the
    pyEight client and returns THAT instance instead -- callers get back a connected,
    ready-to-use client either way and never need their own try/except.
    """
    choice = _client_choice_from_env(prefer)

    async def _pyeight_client():
        from sleepctl.adapters.eightsleep_cloud import EightSleepClient

        client = EightSleepClient(email, password, timezone, side, client_id, client_secret)
        await client.connect()
        return client

    if choice == "pyeight":
        return await _pyeight_client()

    try:
        client = EightSleepDirectClient(
            email, password, timezone, side, client_id, client_secret, **direct_kwargs
        )
        await client.connect()
        return client
    except Exception as exc:  # ImportError (no aiohttp), auth/connect failure, etc.
        _LOGGER.warning(
            "EightSleepDirectClient failed to import/connect (%r); falling back to the "
            "pyEight-backed client", exc,
        )
        return await _pyeight_client()
