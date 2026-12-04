"""Request hygiene shared by every route: finite numbers only, a 422 that always serializes,
responses that survive a stored NaN, and no state changes from another website.

Why each piece exists:

* **Finite numbers.** Python's ``json`` accepts ``NaN``, ``Infinity`` and ``1e999`` (which
  overflows to ``inf``), and pydantic accepts the strings ``"NaN"``/``"inf"`` for a float field.
  A NaN stored through one setting (``PUT /gym/config {"sufficient_sleep_h": "NaN"}``) then made
  every later read of that setting 500, because a JSON response may not carry NaN. Request
  bodies are parsed strictly (``StrictJSONRoute``) and every body model rejects non-finite
  floats (``StrictModel``), so a 422 is returned and nothing is stored. The one exception is
  the machine sample streams (``NAN_TOLERANT_PATHS``), whose ingest drops a bad sample and
  keeps the rest of the batch, as it always has.
* **A 422 that serializes.** FastAPI's own validation handler echoes the offending input, and an
  input of NaN (or undecodable bytes) made the error handler itself 500.
* **Responses tolerate an already-stored NaN** (``SafeJSONResponse``): it is sent as null --
  "missing" -- instead of failing the whole page forever.
* **Cross-site writes refused** (``OriginGuard``): the dashboard needs no login by default, so a
  web page on any other site could otherwise drive the bed with a simple ``fetch`` (a no-cors
  POST needs no CORS permission). The web UI is same-origin through the Next proxy, and the
  phone ingest clients (Health Auto Export, Shortcuts, the HDS watch app) send no Origin at all,
  so a state-changing request whose Origin is another site is refused.
"""

from __future__ import annotations

import json
import math
from contextvars import ContextVar
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, model_validator


# ------------------------------------------------------------------ finite numbers
def is_finite_number(value: Any) -> bool:
    """A real, finite int/float (bools are not numbers here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


def finite_or_none(value: Any) -> float | None:
    """``value`` as a finite float, or None for NaN/Infinity/non-numbers (treat as missing)."""
    if isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def _reject_constant(token: str):
    raise ValueError(f"non-finite number {token} is not allowed")


def _finite_float(token: str) -> float:
    f = float(token)
    if not math.isfinite(f):
        raise ValueError(f"number {token} is out of range")
    return f


def strict_json_loads(raw: bytes | str) -> Any:
    """``json.loads`` that refuses NaN / Infinity / -Infinity and overflowing floats (1e999).

    Raises ``json.JSONDecodeError`` so FastAPI answers 422 ("json_invalid") exactly as it does
    for any other malformed body."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else raw
    try:
        return json.loads(text, parse_constant=_reject_constant, parse_float=_finite_float)
    except json.JSONDecodeError:
        raise
    except ValueError as exc:
        raise json.JSONDecodeError(str(exc), text, 0) from None


class StrictJSONRequest(Request):
    async def json(self) -> Any:
        if not hasattr(self, "_json"):
            self._json = strict_json_loads(await self.body())
        return self._json


#: Machine sample streams whose ingest service drops non-finite VALUES one by one and keeps the
#: rest of the batch (services.ingest_bcg / ingest_hr / ingest_pod_raw; tests/test_bcg_ingest.py):
#: one NaN reading from the phone or a forwarder (Python's json.dumps writes NaN) must not cost
#: the whole batch. Only these keep the lenient parsing; nothing non-finite is stored by them.
NAN_TOLERANT_PATHS = frozenset({"/bcg/ingest", "/hr/ingest", "/pod/raw"})

_nan_tolerant: ContextVar[bool] = ContextVar("sleepctl_nan_tolerant", default=False)


class StrictJSONRoute(APIRoute):
    """Every route parses its JSON body with ``strict_json_loads`` (also for endpoints that call
    ``await request.json()`` themselves), except the sample streams in NAN_TOLERANT_PATHS."""

    def get_route_handler(self) -> Callable:
        original = super().get_route_handler()
        if self.path in NAN_TOLERANT_PATHS:
            async def tolerant(request: Request):
                token = _nan_tolerant.set(True)
                try:
                    return await original(request)
                finally:
                    _nan_tolerant.reset(token)
            return tolerant

        async def handler(request: Request):
            return await original(StrictJSONRequest(request.scope, request.receive))

        return handler


def _first_non_finite(value: Any, path: str, depth: int = 0) -> str | None:
    if depth > 20:
        return None
    if isinstance(value, float):
        return None if math.isfinite(value) else path
    if isinstance(value, BaseModel):
        value = value.__dict__
    if isinstance(value, dict):
        for k, v in value.items():
            hit = _first_non_finite(v, f"{path}.{k}" if path else str(k), depth + 1)
            if hit:
                return hit
    elif isinstance(value, (list, tuple, set, frozenset)):
        for i, v in enumerate(value):
            hit = _first_non_finite(v, f"{path}[{i}]", depth + 1)
            if hit:
                return hit
    return None


class StrictModel(BaseModel):
    """Base for request bodies: no NaN or +/-Infinity anywhere in the body, including the string
    forms "NaN" / "inf" that pydantic parses into a float field (checked after parsing, so it
    covers list[float], dicts and nested models too). Sample streams (NAN_TOLERANT_PATHS) are
    exempt: their ingest drops non-finite samples individually."""

    @model_validator(mode="after")
    def _finite_numbers_only(self):
        if not _nan_tolerant.get():
            where = _first_non_finite(self.__dict__, "")
            if where:
                raise ValueError(f"{where} must be a finite number (NaN/Infinity not allowed)")
        return self


# ------------------------------------------------------------------ JSON-safe output
def json_safe(obj: Any, *, nonfinite: Any = None, _depth: int = 0) -> Any:
    """A copy of ``obj`` that ``json.dumps(allow_nan=False)`` accepts: non-finite floats become
    ``nonfinite`` (None by default), bytes are decoded, anything else unknown becomes str()."""
    if _depth > 50:
        return None
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else (nonfinite if not callable(nonfinite)
                                               else nonfinite(obj))
    if isinstance(obj, dict):
        return {str(k): json_safe(v, nonfinite=nonfinite, _depth=_depth + 1)
                for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [json_safe(v, nonfinite=nonfinite, _depth=_depth + 1) for v in obj]
    if isinstance(obj, (bytes, bytearray)):
        return bytes(obj[:2000]).decode("utf-8", errors="replace")
    return str(obj)


class SafeJSONResponse(JSONResponse):
    """JSONResponse that sends a stored NaN/Infinity as null instead of failing with a 500."""

    def render(self, content: Any) -> bytes:
        try:
            return super().render(content)
        except (ValueError, TypeError):
            return super().render(json_safe(content))


async def validation_error_handler(request: Request, exc: RequestValidationError):
    """422 for a bad body, whatever the body held (NaN, bytes, a huge number...)."""
    try:
        errors = exc.errors()
    except Exception:
        errors = []
    detail = []
    for err in errors if isinstance(errors, Iterable) else []:
        if not isinstance(err, dict):
            continue
        item = {k: err.get(k) for k in ("type", "loc", "msg") if k in err}
        if "input" in err:
            item["input"] = err.get("input")
        ctx = err.get("ctx")
        if isinstance(ctx, dict):
            item["ctx"] = {k: (v if isinstance(v, (str, int, float, bool)) or v is None
                               else str(v)) for k, v in ctx.items()}
        detail.append(json_safe(item, nonfinite=lambda f: str(f)))
    if not detail:
        detail = [{"type": "invalid", "loc": ["body"], "msg": "invalid request"}]
    return SafeJSONResponse(status_code=422, content={"detail": detail})


# ------------------------------------------------------------------ cross-site writes
_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_DEFAULT_PORTS = {"http": "80", "https": "443"}


def _norm_netloc(netloc: str, scheme: str | None = None) -> str:
    n = (netloc or "").strip().lower().rstrip(".")
    if scheme and n.endswith(":" + _DEFAULT_PORTS.get(scheme, "-")):
        n = n.rsplit(":", 1)[0]
    return n


def _host_forms(value: str) -> set[str]:
    """A Host / X-Forwarded-Host value (maybe a comma list) as normalized netlocs, with and
    without a default port, since the Host header omits 80/443."""
    out = set()
    for part in (value or "").split(","):
        n = _norm_netloc(part)
        if not n:
            continue
        out.add(n)
        if n.endswith(":80") or n.endswith(":443"):
            out.add(n.rsplit(":", 1)[0])
    return out


def origin_allowed(origin: str, host: str, forwarded_host: str,
                   allowed_origins: Iterable[str]) -> bool:
    """Is a request carrying ``Origin: origin`` from the page's own site (or a configured one)?"""
    origin = (origin or "").strip()
    if not origin or origin.lower() == "null":
        return False
    allowed = {o.strip().rstrip("/").lower() for o in allowed_origins if o and o.strip() != "*"}
    if origin.rstrip("/").lower() in allowed:
        return True
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False
    netloc = _norm_netloc(parts.netloc, parts.scheme)
    return netloc in (_host_forms(host) | _host_forms(forwarded_host))


class OriginGuard:
    """ASGI middleware: refuse POST/PUT/PATCH/DELETE whose Origin header names another site.

    Requests without an Origin (phone shortcuts, Health Auto Export, the HDS watch app, curl,
    the Next server itself) are untouched. The browser always sends Origin on a cross-origin
    write, and a page cannot forge it, Host or X-Forwarded-Host (setting the latter would need
    a CORS preflight, which is refused)."""

    def __init__(self, app, allowed_origins: Iterable[str] = ()):  # noqa: D401
        self.app = app
        self.allowed_origins = tuple(allowed_origins or ())

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("method", "").upper() in _UNSAFE_METHODS:
            headers = {}
            for k, v in scope.get("headers") or []:
                key = k.decode("latin-1").lower()
                if key in ("origin", "host", "x-forwarded-host"):
                    headers[key] = v.decode("latin-1")
            origin = headers.get("origin")
            if origin is not None and not origin_allowed(
                    origin, headers.get("host", ""), headers.get("x-forwarded-host", ""),
                    self.allowed_origins):
                resp = SafeJSONResponse(
                    status_code=403,
                    content={"detail": "cross-site request refused: this request came from "
                                       "another website (Origin does not match this host)"})
                await resp(scope, receive, send)
                return
        await self.app(scope, receive, send)


def cors_origin_list(configured: Iterable[str]) -> list[str]:
    """The origins CORS may grant. Explicit origins only: "*" grants nothing, because with the
    login waived a wildcard would let any website read (and, with credentials, drive) the bed.
    The web UI never needs CORS -- it is same-origin through the Next proxy."""
    return [o.strip().rstrip("/") for o in configured or () if o and o.strip()
            and o.strip() != "*"]
