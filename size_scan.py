#!/usr/bin/env python3
"""size_scan.py - measure the authored size of a PR and suggest pr_score's `size` level.

Single file, standard library only, one `git diff --numstat`.

    ./size_scan.py --base origin/main                 # human summary
    ./size_scan.py --base origin/main --json          # machine-readable
    ./size_scan.py --base origin/main --pr-score      # flags for pr_score.py

Size counts *authored* lines: added + deleted in the diff, with generated, vendored,
lock, snapshot, minified, binary and tool-produced migration files left out. A
dependency bump or a regenerated client is line-huge but authored-tiny, so it must not
read as a large change. Levels are thresholds; level 4 (oversized) is a deliberate
"cannot merge without a full review" signal, not a guess.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

VERSION = "1.0.0"

# authored lines -> level; 0..4 (4 = oversized, which caps the grade at D in pr_score.py)
SIZE_LIMITS = (100, 400, 1000, 2500)
SIZE_LABELS = ["Trivial", "Small", "Moderate", "Large", "Oversized"]

# Files that are big on lines but not authored by hand: leave them out of the size.
EXCLUDE = re.compile(
    r"(^|/)(node_modules|vendor|third_party|dist|build|target|\.venv|venv|site-packages"
    r"|Pods|__generated__|generated)(/|$)"
    r"|(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|Pipfile\.lock"
    r"|Cargo\.lock|go\.sum|composer\.lock|Gemfile\.lock|uv\.lock)$"
    r"|(^|/)(__snapshots__|snapshots?)(/|$)"
    r"|\.(min\.js|min\.css)$"
    r"|\.(map|snap)$"
    r"|(^|/)migrations?(/|$)"
)


class GitError(RuntimeError):
    pass


def git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    if p.returncode != 0:
        raise GitError(p.stderr.strip() or ("git %s failed" % args[0]))
    return p.stdout


def resolve_base(repo: Path, given: str | None) -> str:
    """--base, else the CI base ref, else origin/HEAD, else HEAD^."""
    candidates = [given] if given else []
    if not given and os.environ.get("GITHUB_BASE_REF"):
        ref = os.environ["GITHUB_BASE_REF"]
        candidates += ["origin/" + ref, ref]
    candidates += ["origin/HEAD", "HEAD^"]
    for cand in candidates:
        p = subprocess.run(["git", "rev-parse", "--verify", "--quiet", cand + "^{commit}"],
                           cwd=repo, capture_output=True, text=True)
        if p.returncode == 0:
            return cand
    raise GitError("cannot resolve a base revision; pass --base <ref>")


def level_for(authored: int) -> int:
    idx = 0
    for limit in SIZE_LIMITS:
        if authored > limit:
            idx += 1
    return idx


def scan(repo: Path, base: str, head: str) -> dict:
    out = git(repo, "diff", "--numstat", "--no-renames", "%s...%s" % (base, head), "--")
    authored = files = excluded = 0
    skipped: list[str] = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        add, dele, path = parts
        if add == "-" or dele == "-":          # binary
            excluded += 1
            skipped.append(path)
            continue
        if EXCLUDE.search(path):
            excluded += 1
            skipped.append(path)
            continue
        authored += int(add) + int(dele)
        files += 1
    level = level_for(authored)
    return {
        "level": level,
        "label": SIZE_LABELS[level],
        "authored": authored,
        "files": files,
        "excluded_files": excluded,
        "note": note_for(authored, files),
        "skipped": skipped,
    }


def note_for(authored: int, files: int) -> str:
    return "%d authored line%s, %d file%s." % (
        authored, "" if authored == 1 else "s", files, "" if files == 1 else "s")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="size_scan.py",
        description="Measure the authored size of a PR; suggest pr_score's size level.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "levels (authored lines, generated/vendored/lock/migration excluded):\n"
            "  0 <=100   1 <=400   2 <=1000   3 <=2500   4 >2500 (caps the grade at D)\n\n"
            "examples:\n"
            "  size_scan.py --base origin/main\n"
            "  size_scan.py --base origin/main --pr-score\n"
        ),
    )
    ap.add_argument("--base", metavar="REF",
                    help="base revision (default: $GITHUB_BASE_REF, origin/HEAD, HEAD^)")
    ap.add_argument("--head", metavar="REF", default="HEAD", help="head revision (default: HEAD)")
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    ap.add_argument("--pr-score", action="store_true",
                    help="print only '--size N --size-note TEXT' for pr_score.py")
    ap.add_argument("--version", action="version", version="size_scan.py " + VERSION)
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        repo = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
        base = resolve_base(repo, args.base)
        result = scan(repo, base, args.head)
    except GitError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2

    if args.pr_score:
        print("--size %d --size-note '%s'" % (result["level"], result["note"].replace("'", "'\\''")))
        return 0
    if args.json:
        payload = {"version": VERSION, "base": base, "head": args.head, "size": result}
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0
    print("size %d  %s  (%d authored lines, %d files, %d excluded)"
          % (result["level"], result["label"], result["authored"],
             result["files"], result["excluded_files"]))
    print("note: %s" % result["note"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
