#!/usr/bin/env python3
"""CI only: the UI tests' button-by-button results as check-run annotations.

Reads <fakebox dir>/results.jsonl (one row per pressed button, written by the tests through the
simulated box) and prints: one summary notice, every failure (errors), and the whole table in
pages (notices), so the results can be read through the GitHub API without a Mac.

usage: ui_report.py <results.jsonl> [--md out.md]
"""
import json
import sys
from collections import Counter


def esc(s: str) -> str:
    return str(s).replace("%", "%25").replace("\r", "").replace("\n", " ")


def main():
    path = sys.argv[1]
    md = sys.argv[sys.argv.index("--md") + 1] if "--md" in sys.argv else None
    rows = []
    try:
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    except FileNotFoundError:
        print(f"::error::no results at {path}: the UI tests didn't run or couldn't reach the box")
        return 1
    c = Counter(r.get("result") for r in rows)
    by_platform = Counter(r.get("platform") for r in rows)
    print("::notice::UI tests: %d rows -- PASS %d, FAIL %d, SKIP %d (%s)" % (
        len(rows), c["PASS"], c["FAIL"], c["SKIP"],
        ", ".join(f"{k} {v}" for k, v in by_platform.items())))

    def line(r):
        req = "; ".join(r.get("requests") or [])
        return esc(f"{r.get('result')} | {r.get('platform')} | {r.get('screen')} | {r.get('button')} | "
                   f"{r.get('does')} | {r.get('detail')}" + (f" | sent: {req}" if req else ""))

    fails = [r for r in rows if r.get("result") == "FAIL"]
    for k in range(0, min(len(fails), 9 * 15), 15):
        print("::error::" + "%0A".join(line(r) for r in fails[k:k + 15]))
    # the whole table, in pages (a step keeps 10 notices: 9 pages after the summary)
    order = sorted(rows, key=lambda r: (r.get("platform", ""), r.get("screen", ""), r.get("button", "")))
    page = max(25, -(-len(order) // 9))
    for k in range(0, len(order), page):
        print("::notice::" + "%0A".join(line(r) for r in order[k:k + page]))
    if md:
        with open(md, "w", encoding="utf-8") as f:
            f.write("| result | where | screen | button | intended job | what happened |\n")
            f.write("|---|---|---|---|---|---|\n")
            for r in order:
                f.write("| {result} | {platform} | {screen} | `{button}` | {does} | {detail} |\n".format(
                    **{k: str(r.get(k, "")).replace("|", "/") for k in
                       ("result", "platform", "screen", "button", "does", "detail")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
