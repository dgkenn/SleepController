#!/usr/bin/env python3
"""What the app does when it opens: many reads at once. Each must answer inside the app's
request timeout (8 s, APIClient). One after another these reads take about 2 s; before the
box queued its reads (dashboard/api/app/read_queue.py) the same burst took 13 s and the Data
tab's Summary showed an error on a freshly started box (2026-12-17).

Usage: burst_check.py http://127.0.0.1:8017 [limit_seconds]     exit 1 if any read is too slow
"""
import sys
import threading
import time
import urllib.request

READS = ["status", "nights", "coverage", "insights/feed", "watch/today", "alerts/active",
         "checkin/status", "biomarkers", "datacenter/summary", "datacenter/last-night",
         "datacenter/trends?days=30", "datacenter/profiles?days=30",
         "datacenter/deviations?days=30", "datacenter/nights-stacked?days=14",
         "datacenter/drivers", "datacenter/records", "datacenter/system"]


def main() -> int:
    base = sys.argv[1].rstrip("/")
    limit = float(sys.argv[2]) if len(sys.argv) > 2 else 6.0
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    took = {}

    def get(path: str) -> None:
        t = time.time()
        try:
            with opener.open(f"{base}/{path}", timeout=60) as r:
                r.read()
                took[path] = (time.time() - t, r.status)
        except Exception as exc:
            took[path] = (time.time() - t, repr(exc)[:80])

    worst = 0.0
    for n in (1, 2):                      # twice: a cold box, then a warm one
        took.clear()
        threads = [threading.Thread(target=get, args=(p,)) for p in READS]
        t0 = time.time()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        slow = sorted(took.items(), key=lambda kv: -kv[1][0])
        bad = [(p, s) for p, (_, s) in took.items() if s != 200]
        worst = max(worst, slow[0][1][0])
        print(f"burst {n}: {len(READS)} reads at once in {time.time() - t0:.1f} s; "
              f"slowest {slow[0][0]} {slow[0][1][0]:.1f} s")
        for p, s in bad:
            print(f"::error::burst: GET /{p} answered {s}")
        if bad:
            return 1
    if worst > limit:
        print(f"::error::burst: the slowest read took {worst:.1f} s (limit {limit:g} s; the app "
              f"gives up at 8 s)")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
