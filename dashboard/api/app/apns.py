"""Apple push (APNs) to the SleepCtl iPhone app, with no crypto dependency.

Every alert the box already sends as Web Push (night failures, pre-bed NO-GO, the morning
report, the wake reminder, the test alert) also goes to each registered iPhone through here.

Why hand-rolled: APNs token auth is an ES256 JWT (ECDSA P-256 + SHA-256). The usual libraries
pull in ``cryptography``, which this project avoids on purpose (see ``app/security.py``). One
signature every ~40 minutes is nothing for plain Python integers, so the signer below is a
small, deterministic (RFC 6979) ECDSA over P-256, tested against the RFC's own vector and
against OpenSSL. The only optional dependency is HTTP/2 (APNs refuses HTTP/1.1): ``httpx`` with
``h2``, imported lazily at send time. The watchdog installs it; without it a send reports
``http2_unavailable`` and nothing else changes.

Configuration (environment, normally ``deploy\\.env`` on the box; never committed):
  APNS_KEY_PATH  path to the AuthKey_XXXXXXXXXX.p8 file downloaded from the developer portal
  APNS_KEY_ID    the key's 10-character ID
  APNS_TEAM_ID   the developer team ID
  APNS_TOPIC     the app's bundle ID (default com.dgkenn.homebase)
Device tokens are posted by the app to ``POST /push/apns/register`` and kept in ``apns_devices``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

# ------------------------------------------------------------------ P-256 ECDSA (RFC 6979)
_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_A = _P - 3
_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
      0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)


def _add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    (x1, y1), (x2, y2) = p1, p2
    if x1 == x2:
        if (y1 + y2) % _P == 0:
            return None
        lam = (3 * x1 * x1 + _A) * pow(2 * y1, -1, _P) % _P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, _P) % _P
    x3 = (lam * lam - x1 - x2) % _P
    return x3, (lam * (x1 - x3) - y1) % _P


def _mul(k: int, point=_G):
    out = None
    while k:
        if k & 1:
            out = _add(out, point)
        point = _add(point, point)
        k >>= 1
    return out


def public_point(d: int) -> tuple[int, int]:
    return _mul(d)


def _bits2int(b: bytes) -> int:
    return int.from_bytes(b, "big")  # SHA-256 output is exactly 256 bits = qlen


def _rfc6979_k(d: int, h1: bytes):
    """Deterministic nonces (RFC 6979 section 3.2) for HMAC-SHA256 over P-256."""
    x = d.to_bytes(32, "big")
    h = (_bits2int(h1) % _N).to_bytes(32, "big")
    v, k = b"\x01" * 32, b"\x00" * 32
    k = hmac.new(k, v + b"\x00" + x + h, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    k = hmac.new(k, v + b"\x01" + x + h, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    while True:
        v = hmac.new(k, v, hashlib.sha256).digest()
        cand = _bits2int(v)
        if 1 <= cand < _N:
            yield cand
        k = hmac.new(k, v + b"\x00", hashlib.sha256).digest()
        v = hmac.new(k, v, hashlib.sha256).digest()


def sign(d: int, message: bytes) -> tuple[int, int]:
    """ECDSA P-256/SHA-256 signature (r, s) of ``message`` with private scalar ``d``."""
    h1 = hashlib.sha256(message).digest()
    e = _bits2int(h1) % _N
    for k in _rfc6979_k(d, h1):
        r = _mul(k)[0] % _N
        if r == 0:
            continue
        s = pow(k, -1, _N) * (e + r * d) % _N
        if s:
            return r, s


def verify(pub: tuple[int, int], message: bytes, r: int, s: int) -> bool:
    if not (1 <= r < _N and 1 <= s < _N):
        return False
    e = _bits2int(hashlib.sha256(message).digest()) % _N
    w = pow(s, -1, _N)
    pt = _add(_mul(e * w % _N), _mul(r * w % _N, pub))
    return pt is not None and pt[0] % _N == r


# ------------------------------------------------------------------ the .p8 key
def _der(buf: bytes, i: int) -> tuple[int, bytes, int]:
    """One DER TLV at ``i`` -> (tag, value, next index)."""
    tag = buf[i]
    ln = buf[i + 1]
    i += 2
    if ln & 0x80:
        n = ln & 0x7F
        ln = int.from_bytes(buf[i:i + n], "big")
        i += n
    return tag, buf[i:i + ln], i + ln


def _ec_private_scalar(sec1: bytes) -> int:
    tag, body, _ = _der(sec1, 0)
    if tag != 0x30:
        raise ValueError("not an EC private key")
    _, _ver, j = _der(body, 0)
    tag, d, _ = _der(body, j)
    if tag != 0x04 or len(d) > 32:
        raise ValueError("not an EC private key")
    return int.from_bytes(d, "big")


def load_private_key(pem: str) -> int:
    """Private scalar from Apple's AuthKey .p8 (PKCS#8 PEM) or a SEC1 'EC PRIVATE KEY' PEM."""
    try:
        return _load_private_key(pem)
    except ValueError:
        raise
    except Exception as exc:  # truncated/garbled DER
        raise ValueError(f"unreadable key ({type(exc).__name__})") from None


def _load_private_key(pem: str) -> int:
    m = re.search(r"-----BEGIN ([A-Z ]+)-----(.+?)-----END \1-----", pem, re.S)
    if not m:
        raise ValueError("no PEM block")
    der = base64.b64decode("".join(m.group(2).split()))
    if m.group(1) == "EC PRIVATE KEY":
        d = _ec_private_scalar(der)
    else:
        tag, body, _ = _der(der, 0)           # PrivateKeyInfo
        if tag != 0x30:
            raise ValueError("not PKCS#8")
        _, _ver, j = _der(body, 0)            # version
        _, alg, j = _der(body, j)             # AlgorithmIdentifier
        if bytes.fromhex("2a8648ce3d030107") not in alg:   # prime256v1
            raise ValueError("key is not on P-256")
        tag, inner, _ = _der(body, j)
        if tag != 0x04:
            raise ValueError("not PKCS#8")
        d = _ec_private_scalar(inner)
    if not 1 <= d < _N:
        raise ValueError("bad private key")
    return d


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def make_jwt(d: int, key_id: str, team_id: str, issued_at: int | None = None) -> str:
    header = _b64u(json.dumps({"alg": "ES256", "kid": key_id}, separators=(",", ":")).encode())
    claims = _b64u(json.dumps({"iss": team_id, "iat": int(issued_at or time.time())},
                              separators=(",", ":")).encode())
    signing_input = f"{header}.{claims}".encode("ascii")
    r, s = sign(d, signing_input)
    return f"{header}.{claims}.{_b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


# ------------------------------------------------------------------ configuration
@dataclass
class Config:
    key_path: str
    key_id: str
    team_id: str
    topic: str


def config() -> Config | None:
    key_path = os.environ.get("APNS_KEY_PATH", "").strip()
    key_id = os.environ.get("APNS_KEY_ID", "").strip()
    team_id = os.environ.get("APNS_TEAM_ID", "").strip()
    if not (key_path and key_id and team_id and os.path.isfile(key_path)):
        return None
    return Config(key_path, key_id, team_id,
                  os.environ.get("APNS_TOPIC", "").strip() or "com.dgkenn.homebase")


def configured() -> bool:
    return config() is not None


_jwt_lock = threading.Lock()
_jwt_cache: dict[str, Any] = {}
_JWT_REFRESH_S = 40 * 60   # Apple: refresh no more than every 20 min, no less than every 60


def _bearer(cfg: Config) -> str:
    now = time.time()
    with _jwt_lock:
        if (_jwt_cache.get("key") == (cfg.key_path, cfg.key_id, cfg.team_id)
                and now - _jwt_cache.get("at", 0) < _JWT_REFRESH_S):
            return _jwt_cache["jwt"]
        with open(cfg.key_path, "r", encoding="utf-8") as fh:
            d = load_private_key(fh.read())
        token = make_jwt(d, cfg.key_id, cfg.team_id, int(now))
        _jwt_cache.update({"key": (cfg.key_path, cfg.key_id, cfg.team_id), "at": now,
                           "jwt": token})
        return token


# ------------------------------------------------------------------ device tokens
_TOKEN_RE = re.compile(r"^[0-9a-f]{64,200}$")
ENVS = ("production", "development")


def _ensure_table(conn) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS apns_devices (
        token TEXT PRIMARY KEY, env TEXT NOT NULL, registered_at TEXT NOT NULL,
        last_ok TEXT, last_error TEXT)""")


def register(conn, token: str, env: str = "production") -> dict:
    token = (token or "").strip().lower()
    if not _TOKEN_RE.match(token):
        raise ValueError("device token must be hex")
    if env not in ENVS:
        raise ValueError(f"env must be one of {ENVS}")
    _ensure_table(conn)
    conn.execute("INSERT INTO apns_devices(token, env, registered_at) VALUES (?,?,?) "
                 "ON CONFLICT(token) DO UPDATE SET env=excluded.env, "
                 "registered_at=excluded.registered_at, last_error=NULL",
                 (token, env, datetime.now(timezone.utc).isoformat()))
    conn.commit()
    return {"ok": True, "devices": device_count(conn), "configured": configured()}


def unregister(conn, token: str) -> None:
    _ensure_table(conn)
    conn.execute("DELETE FROM apns_devices WHERE token=?", ((token or "").strip().lower(),))
    conn.commit()


def devices(conn) -> list[dict]:
    _ensure_table(conn)
    return [{"token": r[0], "env": r[1]}
            for r in conn.execute("SELECT token, env FROM apns_devices").fetchall()]


def device_count(conn) -> int:
    _ensure_table(conn)
    return int(conn.execute("SELECT COUNT(*) FROM apns_devices").fetchone()[0])


# ------------------------------------------------------------------ sending
HOSTS = {"production": "https://api.push.apple.com",
         "development": "https://api.sandbox.push.apple.com"}
LEVELS = ("passive", "active", "time-sensitive")


@dataclass
class SendResult:
    ok: bool
    reason: str = ""
    sent: int = 0
    failed: int = 0
    removed: int = 0


def build_payload(title: str, body: str, tag: str, level: str = "active",
                  url: str | None = None) -> dict:
    aps: dict[str, Any] = {"alert": {"title": title, "body": body}, "thread-id": tag,
                           "interruption-level": level if level in LEVELS else "active"}
    if level != "passive":
        aps["sound"] = "default"
    out: dict[str, Any] = {"aps": aps, "tag": tag}
    if url:
        out["url"] = url
    return out


# (url, headers, json body) -> (status, apns reason). Tests pass a fake.
Transport = Callable[[str, dict, bytes], "tuple[int, str]"]


def _http2_transport() -> Transport:
    import httpx  # optional: needs the h2 extra for HTTP/2
    import h2  # noqa: F401  -- fail fast with a clear reason when HTTP/2 is missing

    client = httpx.Client(http2=True, timeout=10.0)

    def send(url: str, headers: dict, body: bytes) -> tuple[int, str]:
        resp = client.post(url, headers=headers, content=body)
        reason = ""
        if resp.status_code != 200:
            try:
                reason = resp.json().get("reason", "")
            except Exception:
                reason = resp.text[:100]
        return resp.status_code, reason

    send.close = client.close  # type: ignore[attr-defined]
    return send


_DEAD = {"BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic"}


def _deliver(conn, table: str, targets: list, headers: dict, payload: bytes,
             transport: Transport | None) -> SendResult:
    own = transport is None
    if own:
        try:
            transport = _http2_transport()
        except ImportError:
            return SendResult(False, "http2_unavailable")
    res = SendResult(False)
    now = datetime.now(timezone.utc).isoformat()
    try:
        for dev in targets:
            url = f"{HOSTS.get(dev['env'], HOSTS['production'])}/3/device/{dev['token']}"
            try:
                status_code, why = transport(url, headers, payload)
            except Exception as exc:
                status_code, why = 0, type(exc).__name__
            if status_code == 200:
                res.sent += 1
                conn.execute(f"UPDATE {table} SET last_ok=?, last_error=NULL WHERE token=?",
                             (now, dev["token"]))
                continue
            res.failed += 1
            if status_code == 410 or why in _DEAD:
                conn.execute(f"DELETE FROM {table} WHERE token=?", (dev["token"],))
                res.removed += 1
            else:
                conn.execute(f"UPDATE {table} SET last_error=? WHERE token=?",
                             (f"{status_code} {why}"[:120], dev["token"]))
                if status_code == 403 and why in ("ExpiredProviderToken", "InvalidProviderToken"):
                    with _jwt_lock:
                        _jwt_cache.clear()
        conn.commit()
    finally:
        if own and hasattr(transport, "close"):
            try:
                transport.close()  # type: ignore[attr-defined]
            except Exception:
                pass
    res.ok = res.sent > 0
    res.reason = "" if res.ok else "all_failed"
    return res


def send_all(conn, title: str, body: str, tag: str = "sleepctl", level: str = "active",
             transport: Transport | None = None, cfg: Config | None = None) -> SendResult:
    """Send one alert to every registered device. Never raises."""
    try:
        cfg = cfg or config()
        if cfg is None:
            return SendResult(False, "apns_not_configured")
        targets = devices(conn)
        if not targets:
            return SendResult(False, "no_devices")
        headers = {"authorization": f"bearer {_bearer(cfg)}", "apns-topic": cfg.topic,
                   "apns-push-type": "alert",
                   "apns-priority": "5" if level == "passive" else "10",
                   "apns-collapse-id": tag[:64]}
        payload = json.dumps(build_payload(title, body, tag, level)).encode("utf-8")
        return _deliver(conn, "apns_devices", targets, headers, payload, transport)
    except Exception as exc:
        return SendResult(False, f"error: {type(exc).__name__}")


# ------------------------------------------------------------------ Live Activity (the night)
# The iPhone shows the night on the lock screen, the Dynamic Island and StandBy
# (ios/Widgets/NightLiveActivity.swift). The app starts it; the box keeps it current with
# "liveactivity" pushes to the activity's own push token, and ends it in the morning.
def _ensure_la_table(conn) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS apns_live_activity (
        token TEXT PRIMARY KEY, env TEXT NOT NULL, registered_at TEXT NOT NULL,
        last_ok TEXT, last_error TEXT)""")


def register_live_activity(conn, token: str, env: str = "production") -> dict:
    token = (token or "").strip().lower()
    if not _TOKEN_RE.match(token):
        raise ValueError("activity token must be hex")
    if env not in ENVS:
        raise ValueError(f"env must be one of {ENVS}")
    _ensure_la_table(conn)
    conn.execute("INSERT INTO apns_live_activity(token, env, registered_at) VALUES (?,?,?) "
                 "ON CONFLICT(token) DO UPDATE SET env=excluded.env, "
                 "registered_at=excluded.registered_at, last_error=NULL",
                 (token, env, datetime.now(timezone.utc).isoformat()))
    conn.commit()
    return {"ok": True}


def live_activity_tokens(conn) -> list[dict]:
    _ensure_la_table(conn)
    return [{"token": r[0], "env": r[1]} for r in
            conn.execute("SELECT token, env FROM apns_live_activity").fetchall()]


def clear_live_activities(conn) -> None:
    _ensure_la_table(conn)
    conn.execute("DELETE FROM apns_live_activity")
    conn.commit()


def build_live_activity_payload(content_state: dict, event: str = "update",
                                now: float | None = None, stale_s: float = 1800.0,
                                dismiss_after_s: float = 900.0) -> dict:
    t = int(now or time.time())
    aps: dict[str, Any] = {"timestamp": t, "event": event, "content-state": content_state}
    if event == "end":
        aps["dismissal-date"] = t + int(dismiss_after_s)
    else:
        aps["stale-date"] = t + int(stale_s)
    return {"aps": aps}


def send_live_activity(conn, content_state: dict, event: str = "update",
                       transport: Transport | None = None, cfg: Config | None = None,
                       urgent: bool = False) -> SendResult:
    """Update (or end) every registered night activity. Never raises."""
    try:
        cfg = cfg or config()
        if cfg is None:
            return SendResult(False, "apns_not_configured")
        targets = live_activity_tokens(conn)
        if not targets:
            return SendResult(False, "no_devices")
        headers = {"authorization": f"bearer {_bearer(cfg)}",
                   "apns-topic": f"{cfg.topic}.push-type.liveactivity",
                   "apns-push-type": "liveactivity",
                   # 5 does not spend the activity's high-priority budget; the alarm does.
                   "apns-priority": "10" if urgent or event == "end" else "5"}
        payload = json.dumps(build_live_activity_payload(content_state, event)).encode("utf-8")
        res = _deliver(conn, "apns_live_activity", targets, headers, payload, transport)
        if event == "end":
            clear_live_activities(conn)
        return res
    except Exception as exc:
        return SendResult(False, f"error: {type(exc).__name__}")


def status(conn) -> dict:
    """Presence-only summary for diagnostics (never the key, IDs or tokens)."""
    out = {"configured": configured(), "devices": 0, "http2": False}
    try:
        out["devices"] = device_count(conn)
    except Exception:
        pass
    try:
        import h2  # noqa: F401
        import httpx  # noqa: F401
        out["http2"] = True
    except ImportError:
        pass
    return out
