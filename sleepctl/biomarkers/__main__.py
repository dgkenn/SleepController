"""One biomarker run in its own process: ``python -m sleepctl.biomarkers --db PATH``.

Started by ``engine.refresh_in_child`` so the history backfill does not share the API's
interpreter lock with its requests. Prints the run's one line (counts only)."""
from __future__ import annotations

import argparse
import os
import sys
import time

from sleepctl.biomarkers import engine
from sleepctl.storage import schema

#: after a run a database error stopped, one more try this much later
RETRY_AFTER_S = 5.0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m sleepctl.biomarkers")
    ap.add_argument("--db", required=True)
    ap.add_argument("--budget", type=float, default=900.0)
    a = ap.parse_args(argv)
    if hasattr(os, "nice"):
        try:
            os.nice(10)              # behind the API and the daemon (Windows: set at launch)
        except OSError:
            pass

    def open_conn():
        return schema.connect_light(a.db)

    try:
        c = open_conn()
        try:
            started = time.monotonic()
            rep = engine.run(c, budget_s=a.budget)
            left = a.budget - (time.monotonic() - started)
            if rep.get("error") and left > RETRY_AFTER_S:      # locked: the writer is usually brief
                time.sleep(RETRY_AFTER_S)
                rep = engine.run(c, budget_s=left - RETRY_AFTER_S)     # from the saved progress
        finally:
            c.close()
    except Exception as exc:
        print(f"biomarkers skipped: {type(exc).__name__}", flush=True)
        engine._note_error(open_conn, f"run: {type(exc).__name__}")
        return 1
    print(engine.report_line(rep), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
