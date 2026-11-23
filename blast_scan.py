#!/usr/bin/env python3
"""blast_scan.py - count how widely the functions changed by a PR are used, and
suggest the `blast` level for pr_score.py.

Single file, standard library only, one git grep for the whole repo.

    ./blast_scan.py --base origin/main                 # human table
    ./blast_scan.py --base origin/main --json          # machine-readable
    ./blast_scan.py --base origin/main --pr-score      # flags for pr_score.py

The count is static references, not runtime calls: it answers "how many places
can this change break", which is what the blast-radius axis asks for. Levels are
suggested from the counts; level 4 (system-wide: auth, billing, data model) is
never inferred - a human must justify it.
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

# --------------------------------------------------------------------- scope

CODE_EXT = {
    ".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".go", ".rs",
    ".rb", ".java", ".kt", ".kts", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp",
    ".cs", ".php", ".swift", ".scala", ".sh", ".bash", ".vue", ".svelte",
    ".lua", ".pl", ".ex", ".exs", ".erl", ".hs", ".clj", ".dart", ".r", ".jl",
}

TEST_RE = re.compile(
    r"(^|/)(tests?|__tests__|spec|specs|testdata|fixtures?)(/|$)"
    r"|(^|/)test_[^/]*\.py$"
    r"|(_test\.go|_test\.py|\.test\.[jt]sx?|\.spec\.[jt]sx?|_spec\.rb)$"
)

VENDOR_RE = re.compile(
    r"(^|/)(node_modules|vendor|third_party|dist|build|target|\.venv|venv|"
    r"site-packages|Pods)(/|$)"
)

# A definition line, as the diff context and the call-site filter see it. The
# first group is the name. Order matters: specific forms before the generic one.
KEYWORDS = {
    "if", "for", "while", "switch", "catch", "return", "new", "else", "do",
    "try", "using", "lock", "when", "match", "with", "sizeof", "typeof",
}

DEF_PATTERNS = [
    re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*[?!]?)"),
    re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)"),
    re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:const\s+)?(?:async\s+)?"
               r"(?:unsafe\s+)?fn\s+([A-Za-z_]\w*)"),
    re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*"
               r"([A-Za-z_$][\w$]*)"),
    re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*"
               r"(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"),
    re.compile(r"^\s*(?:export\s+)?(?:public|private|protected|internal|static|"
               r"final|abstract|override|async|get|set|synchronized|virtual|"
               r"inline|extern|\s)*[\w<>\[\],.?\s]*?\b([A-Za-z_]\w*)\s*"
               r"\([^;]*\)\s*(?:const\s*)?(?:noexcept\s*)?"
               r"(?:throws\s+[\w, .]+)?\s*(?::\s*[^{]+)?\{"),
]

COMMENT_STARTS = ("#", "//", "*", "/*", "--", ";")
IMPORT_RE = re.compile(
    r"^\s*(?:from\s+\S+\s+import\b|import\b|#\s*include\b|use\s+[\w:{},\s]+;)")


def match_def(line: str):
    """Return the defined name on this line, or None."""
    for pat in DEF_PATTERNS:
        m = pat.search(line)
        if m and m.group(1) not in KEYWORDS:
            return m.group(1)
    return None


def ext_of(path: str) -> str:
    return os.path.splitext(path)[1].lower()


def is_test(path: str) -> bool:
    return bool(TEST_RE.search(path))


def is_vendored(path: str) -> bool:
    return bool(VENDOR_RE.search(path))


def module_of(path: str) -> str:
    """The top-level directory: what a reviewer would call "a module"."""
    parts = path.split("/")
    return parts[0] if len(parts) > 1 else "(root)"


# ----------------------------------------------------------------------- git


class GitError(RuntimeError):
    pass


def git(repo: Path, *args: str, ok=(0,)) -> subprocess.CompletedProcess:
    p = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    if p.returncode not in ok:
        raise GitError(p.stderr.strip() or "git %s failed" % args[0])
    return p


def resolve_base(repo: Path, given: str | None) -> str:
    """--base, else the CI base ref, else origin/HEAD, else HEAD^."""
    candidates = []
    if given:
        candidates.append(given)
    elif os.environ.get("GITHUB_BASE_REF"):
        ref = os.environ["GITHUB_BASE_REF"]
        candidates += ["origin/" + ref, ref]
    candidates += ["origin/HEAD", "HEAD^"]
    for cand in candidates:
        if git(repo, "rev-parse", "--verify", "--quiet", cand + "^{commit}",
               ok=(0, 1)).returncode == 0:
            return cand
    raise GitError("cannot resolve a base revision; pass --base <ref>")


DIFF_FILE = re.compile(r"^\+\+\+ (.+)$")
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@ ?(.*)$")


def indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def changed_symbols(repo: Path, base: str, head: str):
    """Functions whose definition or body the diff touches.

    The hunk header git prints for Python/Go/Rust/Ruby/PHP/Java already names the
    enclosing function. Where it does not (JavaScript, TS), scan upwards from the
    changed line to the nearest definition at the same or lower indentation.
    """
    diff = git(repo, "diff", "--unified=0", "--no-color", "--no-ext-diff",
               "--no-prefix", "%s...%s" % (base, head), "--").stdout

    found: dict[tuple[str, str], dict] = {}
    path = None
    hunk_start, hunk_ctx, changed = -1, "", []
    cache: dict[str, list[str]] = {}
    in_header, old_path = False, None

    def flush():
        if not path or hunk_start < 0:
            return
        if ext_of(path) not in CODE_EXT or is_vendored(path):
            return
        # git's hunk header already names the enclosing function for Python, Go,
        # Rust, Ruby, PHP, Java and JS. Read the source line to learn its
        # indentation (git strips it), which is what tells a method from a
        # free function. Without a header, scan up from the changed line.
        name, via = match_def(hunk_ctx or ""), "hunk"
        start = hunk_start if hunk_start > 0 else 10 ** 9   # 0 = whole-file deletion
        located = locate(cache, repo, path, name, start) if name else None
        if located:
            line_no, indent, def_line = located
        elif name:
            # deleted (or moved out of) code: the file is gone, trust the header
            line_no, indent, def_line = hunk_start, 0, hunk_ctx.strip()
        else:
            via = "scan"
            got = scan_back(cache, repo, path, start, changed)
            if not got:
                return
            name, line_no, indent, def_line = got
        if not name:
            return
        found.setdefault((name, path), {
            "name": name, "file": path,
            "line": line_no or max(hunk_start, 0), "via": via,
            "definition": def_line or hunk_ctx.strip(), "_indent": indent,
        })

    for raw in diff.splitlines():
        if raw.startswith("diff --git "):
            flush()
            in_header, old_path = True, None
            continue
        if in_header and raw.startswith("--- ") and not raw.startswith("--- /dev/null"):
            old_path = raw[4:].strip()
            continue
        m = DIFF_FILE.match(raw)
        if m:
            flush()
            in_header = False
            # a deleted file's hunks follow `+++ /dev/null`; keep the old path so
            # a removed function is still counted against its callers
            path = old_path if m.group(1) == "/dev/null" else m.group(1).strip()
            if path and not (repo / path).exists():
                # read the pre-image so a removed function can still be named
                cache[path] = git(repo, "show", "%s:%s" % (base, path),
                                  ok=(0, 1)).stdout.splitlines()
            hunk_start, hunk_ctx, changed = -1, "", []
            continue
        m = HUNK.match(raw)
        if m:
            flush()
            hunk_start, hunk_ctx = int(m.group(1)), m.group(2).strip()
            changed = []
            continue
        if path is None:
            continue
        if raw.startswith("+") and not raw.startswith("+++"):
            changed.append(("+", raw[1:]))
        elif raw.startswith("-") and not raw.startswith("---"):
            changed.append(("-", raw[1:]))
    flush()

    # dedupe a function touched in several hunks / several times
    seen, symbols = set(), []
    for key, sym in found.items():
        if sym["name"] in seen:
            continue
        seen.add(sym["name"])
        symbols.append(sym)
    return symbols


def read_lines(cache: dict, repo: Path, path: str) -> list[str]:
    if path not in cache:
        try:
            cache[path] = (repo / path).read_text(encoding="utf-8",
                                                  errors="replace").splitlines()
        except OSError:
            cache[path] = []
    return cache[path]


def locate(cache: dict, repo: Path, path: str, name: str, start: int, window: int = 400):
    """The definition line of `name` above `start`: (line, indent, text)."""
    lines = read_lines(cache, repo, path)
    end = min(start, len(lines))
    for i in range(end - 1, max(-1, end - window) - 1, -1):
        if match_def(lines[i]) == name:
            return i + 1, indent_of(lines[i]), lines[i].strip()
    return None


def scan_back(cache: dict, repo: Path, path: str, start: int, changed, window: int = 200):
    """Nearest definition above the hunk at the same or lower indentation."""
    lines = read_lines(cache, repo, path)
    limit = indent_of(changed[0][1]) if changed else 0
    end = min(start, len(lines))
    for i in range(end - 1, max(-1, end - window) - 1, -1):
        name = match_def(lines[i])
        if name and indent_of(lines[i]) <= limit:
            return name, i + 1, indent_of(lines[i]), lines[i].strip()
    return None


# ------------------------------------------------------------------ counting


def matcher_for(sym: dict) -> re.Pattern:
    """Member calls are searched as `.name(`, free functions as whole words."""
    name = re.escape(sym["name"])
    if sym.get("method"):
        return re.compile(r"\.\s*%s\s*\(" % name)
    return re.compile(r"(?<![\w$])%s(?![\w$])" % name)


def is_method(sym: dict, def_line: str, indent: int) -> bool:
    if re.match(r"^\s*func\s+\([^)]*\)", def_line):      # Go receiver
        return True
    return indent > 0 and ext_of(sym["file"]) in {
        ".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".kt", ".cs", ".php", ".rb",
    }


def is_exported(sym: dict, def_line: str, indent: int) -> bool:
    ext = ext_of(sym["file"])
    stripped = def_line.strip()
    if re.match(r"(export|pub\b|public\b|protected\b|open\b|internal\b)", stripped):
        return True
    if ext in {".py", ".pyi"}:
        return indent == 0 and not sym["name"].startswith("_")
    if ext == ".go":
        return sym["name"][:1].isupper()
    if ext == ".rb":
        return not sym["name"].startswith("_")
    return False


def count_uses(repo: Path, symbols: list[dict]) -> None:
    """One git grep pass for every symbol; fill in per-symbol counts."""
    names = sorted({s["name"] for s in symbols})
    if not names:
        return
    pattern = "|".join(re.escape(n) for n in names)
    out = git(repo, "grep", "-n", "-I", "--no-color", "-E", "-e", pattern, "--",
              ok=(0, 1)).stdout

    for sym in symbols:
        def_line = sym.pop("definition", "")
        indent = sym.pop("_indent", 0)
        sym["method"] = is_method(sym, def_line, indent)
        sym["exported"] = is_exported(sym, def_line, indent)
        sym["_match"] = matcher_for(sym)
        sym["uses"] = sym["test_uses"] = sym["files"] = 0
        sym["imports"] = 0
        sym["_file_set"] = set()
        sym["_ext_files"] = set()
        sym["_ext_modules"] = set()

    for row in out.splitlines():
        path, _, rest = row.partition(":")
        if not path or ext_of(path) not in CODE_EXT:
            continue
        _, _, content = rest.partition(":")
        if content.lstrip().startswith(COMMENT_STARTS):
            continue
        for sym in symbols:
            hits = sym["_match"].findall(content)
            if not hits:
                continue
            if match_def(content) == sym["name"]:
                continue                                  # the definition itself
            if IMPORT_RE.match(content):
                sym["imports"] += 1
                continue
            test = is_test(path)
            sym["uses"] += len(hits)
            sym["_file_set"].add(path)
            if test:
                sym["test_uses"] += len(hits)
                continue                                  # tests do not widen blast
            if path != sym["file"]:
                sym["_ext_files"].add(path)
                sym["_ext_modules"].add(module_of(path))

    for sym in symbols:
        sym["files"] = len(sym["_file_set"])
        sym["modules"] = sorted(sym["_ext_modules"])
        sym["module_count"] = len(sym["_ext_modules"])
        sym["external_uses"] = sym["uses"] - sym["test_uses"]
        sym["external_files"] = len(sym["_ext_files"])
        sym["level"] = suggest_level(sym)
        for key in [k for k in sym if k.startswith("_")]:
            del sym[key]


# -------------------------------------------------------------------- scoring


def suggest_level(sym: dict) -> int:
    """0 contained .. 3 consumers; 4 is never inferred."""
    if sym["external_uses"] == 0:
        return 0
    if sym["module_count"] <= 1:
        return 1
    if sym["module_count"] <= 4 and sym["external_files"] <= 12:
        return 2
    return 3


BLAST_LABELS = ["Contained", "Local", "Module-wide", "Consumers", "System-wide"]


def worst(symbols: list[dict]):
    if not symbols:
        return None
    return max(symbols, key=lambda s: (s["level"], s["external_uses"], s["uses"]))


def note_for(sym) -> str:
    if sym is None:
        return "No function changed in the diff."
    if sym["external_uses"] == 0:
        return "No callers outside the defining file."
    modules = sym["module_count"]
    return "%d uses, %d files, %d module%s." % (
        sym["external_uses"], sym["external_files"], modules,
        "" if modules == 1 else "s")


# ------------------------------------------------------------------------ cli


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="blast_scan.py",
        description="Count uses of the functions a PR changes; suggest pr_score's blast level.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "levels: 0 no external caller, 1 one module, 2 several, 3 widely used.\n"
            "  Level 4 (system-wide) is never inferred: justify it by hand.\n\n"
            "examples:\n"
            "  blast_scan.py --base origin/main\n"
            "  blast_scan.py --base origin/main --json | jq .blast\n"
            "  eval \"pr_score.py 1 2 $(blast_scan.py --base origin/main --pr-score)\"\n"
        ),
    )
    ap.add_argument("--base", metavar="REF",
                    help="base revision (default: $GITHUB_BASE_REF, origin/HEAD, HEAD^)")
    ap.add_argument("--head", metavar="REF", default="HEAD", help="head revision (default: HEAD)")
    ap.add_argument("--symbol", action="append", metavar="NAME", default=[],
                    help="add a function to scan when the diff cannot name it (repeatable)")
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    ap.add_argument("--pr-score", action="store_true",
                    help="print only '--blast N --blast-note TEXT' for pr_score.py")
    ap.add_argument("--quiet", action="store_true", help="suppress warnings")
    ap.add_argument("--version", action="version", version="blast_scan.py " + VERSION)
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)

    try:
        top = git(Path.cwd(), "rev-parse", "--show-toplevel").stdout.strip()
        repo = Path(top)
        base = resolve_base(repo, args.base)
        symbols = changed_symbols(repo, base, args.head)
    except GitError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2

    for name in args.symbol:
        if not any(s["name"] == name for s in symbols):
            symbols.append({"name": name, "file": "", "line": 0, "via": "flag"})

    count_uses(repo, symbols)
    symbols.sort(key=lambda s: (-s["level"], -s["uses"]))
    top_sym = worst(symbols)
    level = top_sym["level"] if top_sym else 0
    note = note_for(top_sym)

    if not symbols and not args.quiet:
        print("warning: no changed function found in %s...%s; pass --symbol NAME"
              % (base, args.head), file=sys.stderr)

    if args.pr_score:
        print("--blast %d --blast-note '%s'" % (level, note.replace("'", "'\\''")))
        return 0

    result = {
        "version": VERSION,
        "base": base,
        "head": args.head,
        "blast": {
            "level": level,
            "label": BLAST_LABELS[level],
            "note": note,
            "symbol": top_sym["name"] if top_sym else None,
            "escalate": bool(top_sym and top_sym.get("exported") and level >= 2),
        },
        "symbols": [
            {k: v for k, v in s.items() if not k.startswith("_")}
            for s in symbols
        ],
    }

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0

    print("blast %d  %s" % (level, BLAST_LABELS[level]))
    if symbols:
        print("  %-28s %-34s %6s %6s %8s  %s"
              % ("function", "definition", "uses", "files", "modules", "notes"))
        for s in symbols:
            where = "%s:%d" % (s["file"], s["line"]) if s["file"] else s["via"]
            tags = []
            if s["exported"]:
                tags.append("exported")
            if s["method"]:
                tags.append("method")
            if s["imports"]:
                tags.append("%d imports" % s["imports"])
            if s["test_uses"]:
                tags.append("%d in tests" % s["test_uses"])
            print("  %-28s %-34s %6d %6d %8d  %s"
                  % (s["name"], where, s["uses"], s["files"],
                     s["module_count"], ", ".join(tags)))
    else:
        print("  no function found in the diff")
    print("note: %s" % note)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
