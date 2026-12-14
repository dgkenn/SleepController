#!/usr/bin/env python3
"""CI only: the app's crashes in the simulator during the UI tests, as check-run annotations.

Reads the runner's own crash reports (~/Library/Logs/DiagnosticReports/*.ips) newer than the
test start, for the app's processes only, and prints the exception, its reason and the top
frames of the crashed thread. Simulator runs on GitHub's Mac: no personal data in them.

usage: sim_crashes.py <start-unix-seconds> <label>
"""
import glob
import json
import os
import sys

APPS = ("SleepCtl", "SleepCtlWatch", "SleepCtlWidgets", "SleepCtlWatchWidgets")


def frames(th, images, n=14):
    out = []
    for f in (th or [])[:n]:
        img = images[f.get("imageIndex", 0)] if images and f.get("imageIndex") is not None \
            and f.get("imageIndex") < len(images) else {}
        name = img.get("name") or img.get("path", "?").rsplit("/", 1)[-1]
        sym = f.get("symbol") or hex(f.get("imageOffset", 0))
        loc = f" {f['sourceFile']}:{f.get('sourceLine', '')}" if f.get("sourceFile") else ""
        out.append(f"{name}  {sym}{loc}")
    return out


def main():
    start = float(sys.argv[1]) if len(sys.argv) > 1 else 0
    label = sys.argv[2] if len(sys.argv) > 2 else ""
    paths = []
    for d in ("~/Library/Logs/DiagnosticReports", "~/Library/Logs/DiagnosticReports/Retired"):
        paths += glob.glob(os.path.join(os.path.expanduser(d), "*.ips"))
    found = 0
    for p in sorted(paths, key=os.path.getmtime):
        if os.path.getmtime(p) < start:
            continue
        try:
            head, _, rest = open(p, encoding="utf-8", errors="replace").read().partition("\n")
            h = json.loads(head)
            body = json.loads(rest) if rest.strip() else {}
        except Exception:
            continue
        proc = h.get("app_name") or body.get("procName") or ""
        if proc not in APPS:
            continue
        found += 1
        exc = body.get("exception", {})
        lines = [f"{label} CRASH in {proc} ({h.get('os_version', '')}): "
                 f"{exc.get('type', '')} {exc.get('signal', '')} {exc.get('subtype', '')}".strip()]
        asi = body.get("asi") or {}
        for k, v in asi.items():
            lines.append(f"reason ({k}): {' | '.join(v)[:400]}")
        if body.get("lastExceptionBacktrace"):
            lines.append("exception backtrace:")
            lines += frames(body["lastExceptionBacktrace"], body.get("usedImages"))
        ft = body.get("faultingThread")
        ths = body.get("threads") or []
        if ft is not None and ft < len(ths):
            t = ths[ft]
            lines.append(f"crashed thread {ft} {t.get('queue', '') or t.get('name', '')}:")
            lines += frames(t.get("frames"), body.get("usedImages"))
        msg = "%0A".join(x.replace("%", "%25") for x in lines)
        print(f"::error::{msg}")
    print(f"crash reports for the app since the start: {found}")


if __name__ == "__main__":
    main()
