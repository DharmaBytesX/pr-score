#!/usr/bin/env python3
"""security_scan.py - turn Trivy reports and a /security-review verdict into pr_score's
`security` factor, including the two process checks.

Single file, standard library only.

    ./security_scan.py --trivy pr.json --base-trivy base.json --review verdict.json --pr-score
    ./security_scan.py --trivy-report trivy.json --review-report review.json --json

The security level is the worse of two things:

* process - did the author run both checks before opening the PR?
    both ran -> 0, one ran -> 2, neither ran -> 3 (unverified, never a clean 0).
* findings - the worst severity the checks reported (new findings only):
    critical -> 4, high -> 3, medium -> 2, low -> 1, none -> 0.

"Ran" is evidence, not assertion: a Trivy report file or a review verdict file counts;
--trivy-ran / --review-ran are the weaker fallback when there is no file to show.

New findings only: a finding present in the base branch is not the PR's. Compare by
(VulnerabilityID, PkgName, InstalledVersion), which is what a version bump changes.
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path

VERSION = "1.0.0"

# severity name -> level (a 0..4 scale); same scale for Trivy and the review, worst wins
TRIVY_LEVEL = {"CRITICAL": 4, "HIGH": 3, "MEDIUM": 2, "LOW": 1, "UNKNOWN": 1}
REVIEW_LEVEL = {"critical": 4, "high": 3, "medium": 2, "low": 1}


class ScanError(RuntimeError):
    pass


# --------------------------------------------------------------------- trivy

def load_trivy(path: str) -> list[dict]:
    """Every vulnerability in a Trivy JSON report: {id, pkg, installed, severity, fixed}."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ScanError("cannot read Trivy report %s: %s" % (path, exc))
    out = []
    for result in data.get("Results") or []:
        for v in result.get("Vulnerabilities") or []:
            out.append({
                "id": v.get("VulnerabilityID"),
                "pkg": v.get("PkgName"),
                "installed": v.get("InstalledVersion"),
                "severity": (v.get("Severity") or "UNKNOWN").upper(),
                "fixed": (v.get("FixedVersion") or "").strip(),
            })
    return out


def finding_key(f: dict) -> tuple:
    return (f["id"], f["pkg"], f["installed"])


def new_findings(pr: list[dict], base: list[dict]) -> list[dict]:
    """Findings in the PR that are not already in the base branch."""
    seen = {finding_key(f) for f in base}
    return [f for f in pr if finding_key(f) not in seen]


def worst(findings: list[dict], level_of) -> dict | None:
    if not findings:
        return None
    return max(findings, key=lambda f: level_of(f["severity"]))


# -------------------------------------------------------------------- review

def load_review(path: str) -> list[dict]:
    """The findings of a /security-review verdict: {"findings": [{"severity": ...}]} or a list."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ScanError("cannot read review verdict %s: %s" % (path, exc))
    rows = data if isinstance(data, list) else data.get("findings") or []
    out = []
    for r in rows:
        if isinstance(r, dict):
            sev = str(r.get("severity") or "").strip().lower()
            if sev in REVIEW_LEVEL:
                out.append({"severity": sev, "title": r.get("title") or r.get("rule") or ""})
    return out


# ------------------------------------------------------------------ scoring

def process_floor(review_ran: bool, trivy_ran: bool) -> int:
    ran = int(bool(review_ran)) + int(bool(trivy_ran))
    if ran == 2:
        return 0
    if ran == 0:
        return 3
    return 2


def note_for(review_ran: bool, trivy_ran: bool, new: list[dict], review: list[dict]) -> str:
    tw = worst(new, lambda s: TRIVY_LEVEL.get(s, 1))
    rw = worst(review, lambda s: REVIEW_LEVEL.get(s, 1))
    tw_l = TRIVY_LEVEL.get(tw["severity"], 1) if tw else 0
    rw_l = REVIEW_LEVEL.get(rw["severity"], 1) if rw else 0

    if tw and tw_l >= rw_l:
        sev = tw["severity"]
        n = sum(1 for f in new if f["severity"] == sev)      # only the worst-severity ones
        head = "%d %s dep%s" % (n, sev.lower(), "" if n == 1 else "s")
        if n == 1 and tw["pkg"]:
            head += " (%s)" % tw["pkg"]
        return head + "; fix first."
    if rw:
        sev = rw["severity"]
        n = sum(1 for r in review if r["severity"] == sev)
        return "%d %s review finding%s; fix first." % (n, sev, "" if n == 1 else "s")
    if review_ran and trivy_ran:
        return "Review + Trivy ran; no new CVEs."
    missing = [name for ran, name in ((review_ran, "review"), (trivy_ran, "trivy")) if not ran]
    return "%s not run; unverified." % " and ".join(missing).capitalize()


def scan(trivy, base_trivy, review, trivy_ran_hint, review_ran_hint) -> dict:
    new = new_findings(trivy, base_trivy) if trivy is not None else []
    trivy_ran = trivy is not None or bool(trivy_ran_hint)
    review_ran = review is not None or bool(review_ran_hint)
    review = review or []

    tw = worst(new, lambda s: TRIVY_LEVEL.get(s, 1))
    rw = worst(review, lambda s: REVIEW_LEVEL.get(s, 1))
    findings_level = max(
        TRIVY_LEVEL.get(tw["severity"], 1) if tw else 0,
        REVIEW_LEVEL.get(rw["severity"], 1) if rw else 0,
    )
    floor = process_floor(review_ran, trivy_ran)
    level = max(floor, findings_level)
    return {
        "level": level,
        "process_level": floor,
        "findings_level": findings_level,
        "ran": {"review": review_ran, "trivy": trivy_ran},
        "new_findings": new,
        "review_findings": review,
        "note": note_for(review_ran, trivy_ran, new, review),
    }


# ---------------------------------------------------------------------- cli

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="security_scan.py",
        description="Score the security of a PR from Trivy + /security-review, for pr_score.py.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "security = the worse of:\n"
            "  process   both checks ran 0, one ran 2, neither ran 3 (unverified)\n"
            "  findings  critical 4, high 3, medium 2, low 1, none 0 (new findings only)\n\n"
            "examples:\n"
            "  security_scan.py --trivy pr.json --base-trivy base.json --pr-score\n"
            "  security_scan.py --trivy-report pr.json --review-report review.json --json\n"
        ),
    )
    ap.add_argument("--trivy", "--trivy-report", dest="trivy", metavar="FILE",
                    help="Trivy JSON report for the PR (presence means the scan ran)")
    ap.add_argument("--base-trivy", metavar="FILE",
                    help="Trivy JSON report for the base branch (its findings do not count)")
    ap.add_argument("--review", "--review-report", dest="review", metavar="FILE",
                    help="the /security-review verdict JSON (presence means the review ran)")
    ap.add_argument("--trivy-ran", choices=["yes", "no"],
                    help="weaker fallback: declare the Trivy scan ran when there is no report file")
    ap.add_argument("--review-ran", choices=["yes", "no"],
                    help="weaker fallback: declare the review ran when there is no verdict file")
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    ap.add_argument("--pr-score", action="store_true",
                    help="print '--security N --security-note TEXT --security-review yes|no --security-trivy yes|no'")
    ap.add_argument("--version", action="version", version="security_scan.py " + VERSION)
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        trivy = load_trivy(args.trivy) if args.trivy else None
        base_trivy = load_trivy(args.base_trivy) if args.base_trivy else []
        review = load_review(args.review) if args.review else None
        result = scan(trivy, base_trivy, review, args.trivy_ran == "yes", args.review_ran == "yes")
    except ScanError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2

    if args.pr_score:
        print("--security %d --security-note %s --security-review %s --security-trivy %s" % (
            result["level"], shlex.quote(result["note"]),
            "yes" if result["ran"]["review"] else "no",
            "yes" if result["ran"]["trivy"] else "no"))
        return 0
    if args.json:
        print(json.dumps({"version": VERSION, "security": result}, indent=2, ensure_ascii=False))
        return 0
    print("security %d  (process %d, findings %d)  review %s, trivy %s" % (
        result["level"], result["process_level"], result["findings_level"],
        "ran" if result["ran"]["review"] else "NOT run",
        "ran" if result["ran"]["trivy"] else "NOT run"))
    print("note: %s" % result["note"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
