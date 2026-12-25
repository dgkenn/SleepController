"""The process that rebuilds the stored replies, so a rebuild never holds the API's interpreter
lock (2026-12-25: while one ran, every read the app made took three times as long).

One child of the API, started on the first job, at low priority. Jobs go to its stdin as JSON
lines and are done one at a time; an answer line comes back on its stdout. It ends with the API:
its stdin closes, and a watcher thread sees the parent gone even while a job is computing.
Plain ``subprocess``, so it behaves the same on Windows (no fork).

``SLEEPCTL_READ_WORKER=0`` turns it off (rebuilds then run on threads in the API, as before).
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from typing import Callable, Optional

log = logging.getLogger("sleepctl.read_worker")

#: no answer for this long with jobs waiting means the child is stuck: it is killed and started
#: again. Counted from its last answer, not from when a job was queued: after a deploy the whole
#: list waits its turn, and that is not being stuck.
JOB_LIMIT_S = 900.0

_lock = threading.Lock()
_proc: Optional[subprocess.Popen] = None
_pending: dict = {}          # id -> (Job, on_done, sent at, the child it was given to)
_answered = [0.0]            # when a child last answered (monotonic)
_next = [0]
#: times in a row the child ended with jobs unanswered; at 3 it is not used again
_deaths = [0]


def enabled() -> bool:
    return os.environ.get("SLEEPCTL_READ_WORKER", "1").strip() != "0" and _deaths[0] < 3


class Job:
    """What a caller can wait on, like a thread."""

    def __init__(self) -> None:
        self._done = threading.Event()

    def join(self, timeout: Optional[float] = None) -> None:
        self._done.wait(timeout)

    def is_alive(self) -> bool:
        return not self._done.is_set()


def _start() -> subprocess.Popen:
    env = dict(os.environ)
    import sleepctl
    api = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    engine = os.path.dirname(os.path.dirname(os.path.abspath(sleepctl.__file__)))
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (api, engine, env.get("PYTHONPATH")) if p)
    flags = 0
    if os.name == "nt":
        flags = subprocess.BELOW_NORMAL_PRIORITY_CLASS | subprocess.CREATE_NO_WINDOW
    p = subprocess.Popen([sys.executable, "-m", "app.read_worker", str(os.getpid())],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env,
                         text=True, encoding="utf-8", creationflags=flags)
    threading.Thread(target=_read_answers, args=(p,), name="read-worker-answers",
                     daemon=True).start()
    return p


def _finish(job_id: int, ok: bool) -> None:
    with _lock:
        got = _pending.pop(job_id, None)
    if not got:
        return
    job, on_done = got[:2]
    try:
        on_done(ok)
    finally:
        job._done.set()


def _read_answers(p: subprocess.Popen) -> None:
    try:
        for line in p.stdout:
            try:
                msg = json.loads(line)
                _deaths[0] = 0
                _answered[0] = time.monotonic()
                _finish(int(msg["id"]), bool(msg.get("ok")))
            except (ValueError, KeyError, TypeError):
                pass
    except Exception:
        pass
    p.wait()
    with _lock:             # its own jobs, also when another child has already taken its place
        lost = [i for i, got in _pending.items() if got[3] is p]
        if lost:
            _deaths[0] += 1
    for job_id in lost:
        _finish(job_id, False)


def submit(payload: dict, on_done: Callable[[bool], None]) -> Optional[Job]:
    """Queue one job for the child. None when there is no child to give it to (the caller
    then does it on a thread of its own)."""
    global _proc
    if not enabled():
        return None
    job = Job()
    with _lock:
        _next[0] += 1
        job_id = _next[0]
        try:
            oldest = min((got[2] for got in _pending.values() if got[3] is _proc), default=None)
            if (_proc is not None and oldest is not None
                    and time.monotonic() - max(oldest, _answered[0]) > JOB_LIMIT_S):
                _proc.kill()
                _proc.wait(10)
            if _proc is None or _proc.poll() is not None:
                _proc = _start()
            _pending[job_id] = (job, on_done, time.monotonic(), _proc)
            _proc.stdin.write(json.dumps(dict(payload, id=job_id)) + "\n")
            _proc.stdin.flush()
        except Exception as exc:
            log.warning("read worker unavailable: %s", type(exc).__name__)
            _pending.pop(job_id, None)
            return None
    return job


def stop() -> None:
    """End the child (tests)."""
    global _proc
    with _lock:
        p, _proc = _proc, None
        lost = list(_pending)
    if p is not None:
        try:
            p.stdin.close()
            p.wait(10)
        except Exception:
            p.kill()
    for job_id in lost:
        _finish(job_id, False)


_drivers_jobs: dict = {}


def offload_drivers(path: str, today, days) -> Optional[Job]:
    """``drivers.OFFLOAD``: the drivers analysis, in the child (one per database and span)."""
    from sleepctl.learning import drivers
    key = (path, days)
    job = _drivers_jobs.get(key)
    if job is not None and job.is_alive():
        return job

    def done(ok: bool) -> None:
        with drivers._cache_lock:
            drivers._cache.pop(key, None)          # read the child's result from the store
    job = submit({"job": "drivers", "path": path, "today": today.isoformat(), "days": days}, done)
    if job is not None:
        _drivers_jobs[key] = job
    return job


# ------------------------------------------------------------------ the child
def _end_with(parent: int) -> None:
    """Block until the API process is gone, then end this one, whatever it is doing."""
    if os.name == "nt":
        import ctypes
        k = ctypes.windll.kernel32
        k.OpenProcess.restype = ctypes.c_void_p
        k.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        handle = k.OpenProcess(0x00100000, False, parent)          # SYNCHRONIZE
        if not handle:
            return                       # the closed stdin still ends an idle child
        k.WaitForSingleObject(handle, 0xFFFFFFFF)
    else:
        while True:
            time.sleep(2.0)
            if os.getppid() != parent:         # reparented: the API is gone
                break
            try:
                os.kill(parent, 0)
            except OSError:
                break
    os._exit(0)


def _run(job: dict) -> None:
    if job.get("job") == "drivers":
        from datetime import date
        from sleepctl.learning import drivers
        from sleepctl.storage import schema
        conn = schema.connect_light(job["path"], check_same_thread=False)
        try:
            drivers.analyse(conn, today=date.fromisoformat(job["today"]), days=job.get("days"),
                            use_cache=True, block=True)
        finally:
            conn.close()
        return
    if job.get("job") == "ml_rec":
        from app import services
        from app.db import get_repo
        repo = get_repo()
        try:
            services.refresh_ml_recommendation_cache(repo)
        finally:
            repo.close()
        return
    from app import ready_reply
    ready_reply.build_here(job["name"], job.get("variant") or "", job["path"])


def main() -> None:
    # anything a build prints goes to the API's error log, never into the answer lines
    out, sys.stdout = sys.stdout, sys.stderr
    if os.name != "nt":
        try:
            os.nice(10)
        except OSError:
            pass
    # NOTE: the watcher waits on the process, it never reads stdin: on Windows a thread blocked
    # reading stdin can hang another thread's import of numpy.
    threading.Thread(target=_end_with, args=(int(sys.argv[1]),), daemon=True).start()
    for line in sys.stdin:
        job_id, ok = None, False
        try:
            job = json.loads(line)
            job_id = job["id"]
            _run(job)
            ok = True
        except Exception as exc:
            log.warning("job failed: %s", type(exc).__name__)
        out.write(json.dumps({"id": job_id, "ok": ok}) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
