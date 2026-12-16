#!/usr/bin/env python3
"""Catch duplicate top-level Swift type names per target, on Linux, in seconds.

Merging parallel branches has broken the Mac build with "invalid redeclaration" (2026-12-16:
a private `MetricRow` in MonthlyReportView.swift beside the shared one in MetricViews.swift),
and a Mac can take 15+ minutes to even pick the job up. This reads each target's sources from
ios/project.yml and fails when one top-level type name (struct, class, enum, actor, protocol,
typealias) is declared in two files of the same target and at least one of them is not
private/fileprivate. (Two file-private types of the same name in different files are legal.)

usage: python3 ios/scripts/dup_types.py   (exit 1 + ::error:: annotations on a clash)
"""
import os
import re
import sys

IOS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
DECL = re.compile(
    r"^(?:@[\w.()\"', ]+\s+)*"                       # attributes on the same line
    r"((?:(?:public|internal|private|fileprivate|open|final|indirect|nonisolated)\s+)*)"
    r"(?:struct|class|enum|actor|protocol|typealias)\s+([A-Za-z_]\w*)"
)


def targets():
    """{target: [source paths]} from project.yml's `targets:` (no YAML dependency)."""
    out, cur, in_targets, in_sources = {}, None, False, False
    with open(os.path.join(IOS, "project.yml")) as f:
        for line in f:
            if re.match(r"^\S", line):
                in_targets = line.startswith("targets:")
                cur = None
                continue
            if not in_targets:
                continue
            m = re.match(r"^  ([A-Za-z]\w*):\s*$", line)
            if m:
                cur, in_sources = m.group(1), False
                out[cur] = []
                continue
            if re.match(r"^    \S", line):
                in_sources = line.strip().startswith("sources:")
                continue
            m = re.match(r"^\s+-\s+(?:path:\s*)?([^\s#]+)\s*$", line)
            if cur and in_sources and m:
                out[cur].append(m.group(1))
    return out


def swift_files(path):
    full = os.path.join(IOS, path)
    if os.path.isfile(full):
        return [full] if full.endswith(".swift") else []
    found = []
    for root, _, files in os.walk(full):
        found += [os.path.join(root, n) for n in files if n.endswith(".swift")]
    return found


def decls(path):
    """[(name, private?, line)] for declarations at column 0 (top level)."""
    out, in_comment = [], False
    with open(path, encoding="utf-8", errors="replace") as f:
        for no, line in enumerate(f, 1):
            if in_comment:
                in_comment = "*/" not in line
                continue
            if line.startswith("/*"):
                in_comment = "*/" not in line
                continue
            m = DECL.match(line)
            if m:
                mods = m.group(1).split()
                out.append((m.group(2), "private" in mods or "fileprivate" in mods, no))
    return out


def main():
    bad = 0
    seen_pairs = set()
    for target, paths in targets().items():
        by_name = {}
        files = sorted({f for p in paths for f in swift_files(p)})
        for f in files:
            for name, private, no in decls(f):
                by_name.setdefault(name, []).append((f, private, no))
        for name, where in sorted(by_name.items()):
            if len({f for f, _, _ in where}) < 2 or all(p for _, p, _ in where):
                continue
            key = (name, tuple(sorted((f, n) for f, _, n in where)))
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            bad += 1
            spots = ", ".join(
                f"{os.path.relpath(f, os.path.join(IOS, '..'))}:{n}" for f, _, n in where)
            f0, _, n0 = where[-1]
            print(f"::error file={os.path.relpath(f0, os.path.join(IOS, '..'))},line={n0}::"
                  f"'{name}' is declared more than once in target {target}: {spots}")
    if bad:
        print(f"{bad} duplicate top-level type name(s): rename one (e.g. a private helper).")
        return 1
    print("no duplicate top-level type names")
    return 0


if __name__ == "__main__":
    sys.exit(main())
