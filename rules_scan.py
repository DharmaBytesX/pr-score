#!/usr/bin/env python3
"""rules_scan.py - did the agent that wrote a change follow the repository's instruction files?

Single file, standard library only. Measures the Agent rules line of pr_score.py in two parts:

1. Coverage, without AI: the instruction files that apply to the changed files (AGENTS.md and
   CLAUDE.md in every folder above a changed file, .claude/rules files whose paths match a
   changed file, the files they @import, and the .md files they link to), and how many of them
   the agent loaded whole, read from its Claude Code session log.
2. Compliance, by one separate agent: `prompt` writes the files the agent read and the diff into
   one prompt; a fresh agent that did not write the change answers rule by rule; `score` checks
   the answer and computes the level with a fixed formula.

    ./rules_scan.py sessions                                     # session logs for this repo
    ./rules_scan.py context --session latest --base origin/main -o ctx.json
    ./rules_scan.py prompt --context ctx.json -o prompt.md       # give it to a fresh agent
    ./rules_scan.py score --context ctx.json --verdict verdict.json --pr-score

Session logs hold private data: this runs on the machine that has them, never in CI. Only paths
inside the repository reach the prompt.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

VERSION = "1.0.0"

RULE_NAMES = ("AGENTS.md", "CLAUDE.md", ".claude/CLAUDE.md")
# Claude Code's path-scoped rules: loaded when the agent works on a file their `paths:` match,
# or always when they have no `paths:`. Often a symlink to .agents/rules.
RULE_DIRS = (".claude/rules",)
DOC_EXT = (".md", ".mdx")
IMPORT_DEPTH = 5

SECTION = "Agent Rules"
# the same names as RULES["levels"] in pr_score.py
LEVEL_NAMES = ["Followed", "Small gap", "Several gaps", "Large gaps", "Not followed"]
VERDICTS = ("followed", "broken", "not_relevant")
SEVERITIES = ("must", "should")


class ScanError(RuntimeError):
    pass


# ----------------------------------------------------------------------- git


def git(repo: Path, *args: str, ok=(0,)) -> str:
    p = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    if p.returncode not in ok:
        raise ScanError(p.stderr.strip() or "git %s failed" % args[0])
    return p.stdout


def repo_root(start: Path) -> Path:
    return Path(git(start, "rev-parse", "--show-toplevel").strip())


def resolve_base(repo: Path, given: str | None) -> str:
    """--base, else the CI base ref, else origin/HEAD, else HEAD^ (same order as blast_scan.py)."""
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
    raise ScanError("cannot resolve a base revision; pass --base <ref>")


def rev(repo: Path, ref: str) -> str:
    return git(repo, "rev-parse", "--verify", ref + "^{commit}").strip()


def show(repo: Path, commit: str, path: str) -> str:
    return git(repo, "show", "%s:%s" % (commit, path))


# --------------------------------------------------------- instruction files


FENCE_RE = re.compile(r"(?ms)^\s*(```|~~~).*?^\s*\1[^\n]*$")
INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
IMPORT_RE = re.compile(r"(?<![\w@`/])@((?:\.{1,2}/|[A-Za-z0-9_])[A-Za-z0-9_./-]*)")
LINK_RE = re.compile(r"\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")


def prose(text: str) -> str:
    """Markdown without code blocks or inline code: examples there are not imports or links."""
    return INLINE_CODE_RE.sub("", FENCE_RE.sub("", text))


def norm_join(base_dir: str, target: str) -> str | None:
    """Resolve a repo-relative target; None when it leaves the repository."""
    joined = target.lstrip("/") if target.startswith("/") else os.path.join(base_dir, target)
    path = os.path.normpath(joined).replace(os.sep, "/")
    if path.startswith("../") or path == ".." or os.path.isabs(path):
        return None
    return path


def imports_of(text: str, path: str) -> list[str]:
    """Claude Code @imports, relative to the importing file; home and absolute paths are skipped."""
    base = os.path.dirname(path)
    out = []
    for m in IMPORT_RE.finditer(prose(text)):
        target = m.group(1).rstrip(".,;:")
        resolved = norm_join(base, target)
        if resolved:
            out.append(resolved)
    return out


def links_of(text: str, path: str) -> list[str]:
    """Relative Markdown links to .md files; web links and anchors alone are skipped."""
    base = os.path.dirname(path)
    out = []
    for m in LINK_RE.finditer(prose(text)):
        target = m.group(1)
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target) or target.startswith("#"):
            continue
        target = re.split(r"[#?]", target, 1)[0].replace("%20", " ")
        if not target.lower().endswith(DOC_EXT):
            continue
        resolved = norm_join(base, target)
        if resolved:
            out.append(resolved)
    return out


def frontmatter_paths(text: str):
    """The `paths:` globs of a rule file's front matter, or None when it has none."""
    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    if end < 0:
        return None
    globs, inside, seen = [], False, False
    for line in text[3:end].splitlines():
        m = re.match(r"^paths\s*:\s*(.*)$", line)
        if m:
            seen, rest = True, m.group(1).strip()
            if rest.startswith("["):
                globs += [g.strip().strip("'\"") for g in rest.strip("[]").split(",") if g.strip()]
            elif rest:
                globs.append(rest.strip("'\""))
            inside = not rest
            continue
        if inside:
            item = re.match(r"^\s*-\s*(.+?)\s*$", line)
            if item:
                globs.append(item.group(1).strip("'\""))
            elif line.strip() and not line[:1].isspace():
                inside = False
    return globs if seen else None


def glob_re(glob: str) -> re.Pattern:
    """A path glob as a regex: ** spans folders, * and ? stay inside one, {a,b} is a choice."""
    out, i = "", 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
            continue
        if glob.startswith("**", i):
            out, i = out + ".*", i + 2
            continue
        c = glob[i]
        if c == "*":
            out += "[^/]*"
        elif c == "?":
            out += "[^/]"
        elif c == "{" and "}" in glob[i:]:
            j = glob.index("}", i)
            out += "(?:" + "|".join(re.escape(x) for x in glob[i + 1:j].split(",")) + ")"
            i = j
        else:
            out += re.escape(c)
        i += 1
    return re.compile("^" + out + "$")


class GitTree:
    """The files of one commit, with symlinks resolved the way a checkout resolves them.

    A symlinked instruction file (CLAUDE.md -> AGENTS.md) or folder (.claude/rules ->
    .agents/rules) is the file it points to: one entry, read through either path.
    """

    def __init__(self, repo: Path, commit: str):
        self.repo, self.commit = repo, commit
        self.files, self.links = set(), set()
        for item in git(repo, "ls-tree", "-r", "-z", commit).split("\0"):
            if not item:
                continue
            meta, _, path = item.partition("\t")
            (self.links if meta.startswith("120000") else self.files).add(path)
        self._targets: dict[str, str | None] = {}
        self._texts: dict[str, str] = {}

    def _target(self, link: str) -> str | None:
        if link not in self._targets:
            self._targets[link] = norm_join(os.path.dirname(link), show(self.repo, self.commit, link).strip())
        return self._targets[link]

    def real(self, path: str, hops: int = 20) -> str | None:
        """path with every symlink in it replaced by its target; None when it leaves the repo."""
        parts = [p for p in path.split("/") if p]
        i = 1
        while i <= len(parts):
            prefix = "/".join(parts[:i])
            if prefix in self.links:
                target = self._target(prefix)
                hops -= 1
                if target is None or hops < 0:
                    return None
                parts = [p for p in target.split("/") if p not in ("", ".")] + parts[i:]
                i = 1
                continue
            i += 1
        return "/".join(parts)

    def file(self, path: str) -> str | None:
        """The regular file that path reaches, or None."""
        real = self.real(path)
        return real if real in self.files else None

    def text(self, path: str) -> str:
        if path not in self._texts:
            self._texts[path] = show(self.repo, self.commit, path)
        return self._texts[path]


def rule_dir_files(tree: GitTree) -> list[str]:
    """The .md files in the rule folders, through a folder or file that is a symlink."""
    out = set()
    for folder in RULE_DIRS:
        real = tree.real(folder)
        if not real:
            continue
        prefix = real.rstrip("/") + "/"
        for p in tree.files | tree.links:
            if p.startswith(prefix) and p.lower().endswith(DOC_EXT):
                f = tree.file(p)
                if f:
                    out.add(f)
    return sorted(out)


def ancestors(path: str) -> list[str]:
    """'' (the root) and every folder above path, root first."""
    parts = path.split("/")[:-1]
    return [""] + ["/".join(parts[: i + 1]) for i in range(len(parts))]


def instruction_files(repo: Path, commit: str, changed: list[str], tree: GitTree | None = None) -> list[dict]:
    """The instruction files that apply to the changed files, at commit.

    folder: AGENTS.md / CLAUDE.md / .claude/CLAUDE.md in a folder above a changed file
    rule:   a .claude/rules file whose `paths:` match a changed file, or that has no `paths:`
    import: a file one of those @imports (followed up to IMPORT_DEPTH)
    link:   a .md file one of those links to (one level, not followed further)

    A symlink counts as the file it points to, so each file is listed once, by its real path.
    """
    tree = tree or GitTree(repo, commit)
    text = tree.text
    found: dict[str, dict] = {}

    for path in sorted(changed):
        for folder in ancestors(path):
            for name in RULE_NAMES:
                real = tree.file((folder + "/" + name) if folder else name)
                if real and real not in found:
                    found[real] = {"path": real, "kind": "folder", "from": None}

    for path in rule_dir_files(tree):
        globs = frontmatter_paths(text(path))
        if path not in found and (globs is None or any(
                glob_re(g).match(c) for g in globs for c in changed)):
            found[path] = {"path": path, "kind": "rule", "from": None}

    frontier = sorted(found)
    for _ in range(IMPORT_DEPTH):
        nxt = []
        for path in frontier:
            for target in imports_of(text(path), path):
                real = tree.file(target)
                if real and real not in found:
                    found[real] = {"path": real, "kind": "import", "from": path}
                    nxt.append(real)
        frontier = sorted(nxt)
        if not frontier:
            break

    for path in sorted(p for p, f in found.items() if f["kind"] in ("folder", "rule", "import")):
        for target in links_of(text(path), path):
            real = tree.file(target)
            if real and real not in found:
                found[real] = {"path": real, "kind": "link", "from": path}

    for path, entry in found.items():
        entry["lines"] = len(text(path).splitlines())
    return [found[p] for p in sorted(found)]


# --------------------------------------------------------------- session logs


def logs_dir(given: str | None) -> Path:
    return Path(given).expanduser() if given else Path.home() / ".claude" / "projects"


def iter_entries(path: Path):
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict):
                yield entry


def in_root(path: str, roots: list[str]) -> str | None:
    """path relative to the first root that holds it, else None."""
    if not path or not os.path.isabs(path):
        return None
    path = os.path.normpath(path)
    for root in roots:
        if path == root:
            return ""
        if path.startswith(root.rstrip("/") + "/"):
            return path[len(root.rstrip("/")) + 1:].replace(os.sep, "/")
    return None


def touches_repo(path: Path, roots: list[str]) -> int:
    """How many entries of a log ran with a working folder inside the repository
    (the root itself or a folder under it, not a sibling that shares its name as a prefix)."""
    needles = []
    for r in roots:
        r = r.rstrip("/")
        for sep in ('"cwd":"', '"cwd": "'):
            needles += [sep + r + '"', sep + r + "/"]
    count = 0
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if any(n in line for n in needles):
                count += 1
    return count


def find_sessions(base: Path, roots: list[str]) -> list[dict]:
    rows = []
    for log in sorted(base.glob("*/*.jsonl")):
        n = touches_repo(log, roots)
        if n:
            rows.append({"path": log, "id": log.stem, "entries": n, "mtime": log.stat().st_mtime})
    rows.sort(key=lambda r: (-r["mtime"], r["id"]))
    return rows


def resolve_sessions(values: list[str], base: Path, roots: list[str]) -> list[Path]:
    out = []
    for value in values:
        if value == "latest":
            rows = find_sessions(base, roots)
            if not rows:
                raise ScanError("no session log in %s worked in this repository" % base)
            out.append(rows[0]["path"])
            continue
        p = Path(value).expanduser()
        if p.suffix == ".jsonl" and p.is_file():
            out.append(p)
            continue
        hits = sorted(base.glob("*/%s.jsonl" % value))
        if not hits:
            raise ScanError("session %r not found (a .jsonl path, a session id, or latest)" % value)
        out.append(hits[0])
    return out


# ----------------------------------------------------------- reads in a log


SEPARATORS = {"&&", "||", ";", "|", "&", "(", ")"}
# 2>file, 2>&1, 3>>log: another stream than the one the reader prints to; 1>file is stdout
OTHER_FD_REDIRECT = re.compile(r"(?<![\w&>])[02-9]>>?(?:&[0-9-]|\s*[^\s;&|<>]+)")
STDOUT_FD_REDIRECT = re.compile(r"(?<![\w&>])1>")
REDIRECTS = {">", ">>", "2>", "&>", ">&", "<<", "<<<", "<"}
WHOLE_READERS = {"cat", "bat", "less", "more", "nl", "view"}
PREFIXES = {"sudo", "command", "time", "nice", "env", "exec"}


def _num(text: str):
    return int(text) if text and text.isdigit() else None


def _reader(cmd: str, args: list[str]):
    """(files, start, end, tail_n) for a command that prints files, else None.
    end None = to the last line; end 0 = never whole (bytes); tail_n = the last N lines."""
    files, start, end, tail_n = [], 1, None, None
    if any(a in (">", ">>", "&>") for a in args):
        return None                                 # output went to a file, not to the agent
    if cmd in WHOLE_READERS:
        skip_next = False
        for i, a in enumerate(args):
            if skip_next:
                skip_next = False
                continue
            if a in REDIRECTS:
                if a == "<" and i + 1 < len(args):
                    files.append(args[i + 1])
                skip_next = True
                continue
            if not a.startswith("-"):
                files.append(a)
        return files, start, end, tail_n
    if cmd in ("head", "tail"):
        n = "10"
        i = 0
        while i < len(args):
            a = args[i]
            if a in REDIRECTS:
                i += 2
                continue
            if a in ("-n", "--lines") and i + 1 < len(args):
                n = args[i + 1]
                i += 2
                continue
            if a in ("-c", "--bytes"):
                n = None                            # bytes, and the next token is the count
                i += 2
                continue
            if a.startswith("--lines="):
                n = a.split("=", 1)[1]
            elif re.match(r"^-n[+]?\d+$", a):
                n = a[2:]
            elif re.match(r"^-\d+$", a):
                n = a[1:]
            elif a.startswith("-c") or a.startswith("--bytes="):
                n = None
            elif not a.startswith("-"):
                files.append(a)
            i += 1
        if n is None:
            end = 0
        elif cmd == "head":
            end = _num(n) or 0
        elif n.startswith("+"):
            start = _num(n[1:]) or 1               # tail -n +K: from line K to the end
        else:
            tail_n = _num(n) or 0
        return files, start, end, tail_n
    if cmd == "sed" and "-n" in args:
        script = next((a for a in args if re.match(r"^\d+(,(\d+|\$))?p$", a)), None)
        if not script:
            return None
        m = re.match(r"^(\d+)(?:,(\d+|\$))?p$", script)
        start = int(m.group(1))
        end = None if m.group(2) == "$" else int(m.group(2) or m.group(1))
        files = [a for a in args if not a.startswith("-") and a != script and a not in REDIRECTS]
        return files, start, end, tail_n
    return None


def shell_reads(command: str, cwd: str) -> list[dict]:
    """Files a shell command shows to the agent.

    cat/bat/less/more/nl print a file whole, head/tail/sed -n print part of it. Piped into
    head/tail/sed -n, the file counts for the lines that come out; piped into anything else
    (grep, wc), it counts as partly read. grep, awk, editors and scripts are not counted.
    Paths resolve against the working folder of the call and any cd before them.
    """
    try:
        command = STDOUT_FD_REDIRECT.sub(">", OTHER_FD_REDIRECT.sub(" ", command))
        lex = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return []
    segments, cur = [], []                          # (tokens, separator after them)
    for tok in tokens:
        if tok in SEPARATORS:
            if cur:
                segments.append((cur, tok))
            cur = []
        else:
            cur.append(tok)
    if cur:
        segments.append((cur, None))

    def strip(seg):
        while seg and (seg[0] in PREFIXES or re.match(r"^[A-Za-z_]\w*=", seg[0])):
            seg = seg[1:]
        return seg

    reads = []
    here = cwd
    for idx, (seg, sep) in enumerate(segments):
        seg = strip(seg)
        if not seg:
            continue
        cmd, args = os.path.basename(seg[0]), seg[1:]
        if cmd == "cd":
            target = os.path.expanduser(args[0]) if args else os.path.expanduser("~")
            here = os.path.normpath(os.path.join(here, target))
            continue
        parsed = _reader(cmd, args)
        if not parsed or not parsed[0]:
            continue
        files, start, end, tail_n = parsed
        j = idx
        while segments[j][1] == "|" and j + 1 < len(segments):     # every later stage counts
            nxt = strip(segments[j + 1][0])
            ncmd = os.path.basename(nxt[0]) if nxt else ""
            npar = _reader(ncmd, nxt[1:]) if nxt else None
            whole = start <= 1 and end is None and tail_n is None
            if npar is not None and not npar[0] and ncmd in WHOLE_READERS:
                pass                                # | cat, | less: shown as it is
            elif npar is not None and not npar[0] and whole:
                start, end, tail_n = npar[1], npar[2], npar[3]
            else:
                start, end, tail_n = 1, 0, None     # filtered, counted or cut twice: never whole
                break
            j += 1
        for f in files:
            path = os.path.normpath(os.path.join(here, os.path.expanduser(f)))
            reads.append({"path": path, "start": start, "end": end, "tail": tail_n})
    return reads


def reads_in_log(path: Path, main_only: bool = True) -> list[dict]:
    """Every file the agent of this log had in its context.

    via auto:     instruction files Claude Code loaded on its own (session start, nested folders)
    via attached: files attached to a message, re-attached after compaction included
    via read:     the Read tool, with the lines it returned
    via shell:    cat / head / tail / sed -n in a shell command
    """
    out, refused = [], set()
    for e in iter_entries(path):
        if main_only and e.get("isSidechain") is True:
            continue
        kind = e.get("type")
        if kind == "user" and isinstance((e.get("message") or {}).get("content"), list):
            for block in e["message"]["content"]:
                if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error"):
                    body = block.get("content")
                    if isinstance(body, list):
                        body = " ".join(b.get("text", "") for b in body if isinstance(b, dict))
                    # "Exit code N" ran and showed its output; a refused call never ran
                    if not str(body or "").startswith("Exit code"):
                        refused.add(block.get("tool_use_id"))
        if kind == "attachment" and isinstance(e.get("attachment"), dict):
            att = e["attachment"]
            if att.get("type") == "nested_memory" and att.get("path"):
                out.append({"path": att["path"], "start": 1, "end": None, "tail": None, "via": "auto"})
            elif att.get("type") == "instructions":
                for f in att.get("files") or []:
                    if isinstance(f, dict) and f.get("path"):
                        out.append({"path": f["path"], "start": 1, "end": None, "tail": None,
                                    "via": "auto"})
            elif att.get("type") == "file":
                info = (att.get("content") or {}).get("file") if isinstance(att.get("content"), dict) else None
                p = (info or {}).get("filePath") or att.get("filename")
                if p:
                    out.append(_read_range(p, info, "attached"))
        elif kind == "user" and isinstance(e.get("toolUseResult"), dict):
            res = e["toolUseResult"]
            info = res.get("file")
            if res.get("type") == "text" and isinstance(info, dict) and info.get("filePath"):
                out.append(_read_range(info["filePath"], info, "read"))
        elif kind == "assistant":
            content = (e.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                if (isinstance(block, dict) and block.get("type") == "tool_use"
                        and block.get("name") == "Bash"):
                    command = (block.get("input") or {}).get("command") or ""
                    for r in shell_reads(command, e.get("cwd") or "/"):
                        r["via"] = "shell"
                        r["tool_id"] = block.get("id")
                        out.append(r)
    return [r for r in out if r.get("tool_id") is None or r["tool_id"] not in refused]


def _read_range(path: str, info, via: str) -> dict:
    start, end = 1, None
    if isinstance(info, dict) and info.get("startLine"):
        start = int(info["startLine"])
        num = int(info.get("numLines") or 0)
        end = start + num - 1
        if info.get("totalLines") and start <= 1 and num >= int(info["totalLines"]):
            end = None                                  # the whole file
    return {"path": path, "start": start, "end": end, "tail": None, "via": via}


def coverage_of(events: list[dict], lines: int) -> str:
    """'whole' when the reads together cover every line, 'partial' when some, else 'no'."""
    if not events:
        return "no"
    spans = []
    for ev in events:
        if ev["tail"] is not None:
            spans.append((max(1, lines - ev["tail"] + 1), lines))
        elif ev["end"] is None:
            spans.append((ev["start"], lines))
        else:
            spans.append((ev["start"], ev["end"]))
    if lines == 0:
        return "whole"
    reach = 0
    for a, b in sorted(spans):
        if a > reach + 1:
            break
        reach = max(reach, b)
    return "whole" if reach >= lines else "partial"


# ------------------------------------------------------------------- context


def build_context(repo: Path, sessions: list[Path], base: str, head: str,
                  extra_roots: list[str]) -> dict:
    base_commit, head_commit = rev(repo, base), rev(repo, head)
    changed = sorted(p for p in git(repo, "diff", "--name-only", "-z", "--no-renames",
                                    "%s...%s" % (base_commit, head_commit)).split("\0") if p)
    roots = sorted({str(repo), os.path.realpath(str(repo))} | {os.path.normpath(r) for r in extra_roots},
                   key=len, reverse=True)

    ctx = {
        "tool": "rules_scan.py", "version": VERSION,
        "base": base, "base_commit": base_commit, "head_commit": head_commit,
        "sessions": [s.stem for s in sessions],
        "changed_files": changed,
        "scored": False, "reason": None,
        "instructions": [], "coverage": None, "outside_reads": 0,
    }
    if not sessions:
        ctx["reason"] = "No agent session log; not scored."
        return ctx
    if not changed:
        ctx["reason"] = "No changed file between base and head."
        return ctx

    main_events, sub_events = [], []
    for s in sessions:
        main_events += reads_in_log(s)
        for sub in sorted((s.parent / s.stem / "subagents").glob("*.jsonl")):
            sub_events += reads_in_log(sub, main_only=False)

    tree = GitTree(repo, head_commit)

    def by_path(events):
        grouped: dict[str, list[dict]] = {}
        outside = 0
        for ev in events:
            rel = in_root(ev["path"], roots)
            if rel is None:
                outside += 1
                continue
            grouped.setdefault(tree.real(rel) or rel, []).append(ev)
        return grouped, outside

    main, ctx["outside_reads"] = by_path(main_events)
    subs, _ = by_path(sub_events)
    if not main:
        ctx["reason"] = "The session logs never read a file of this repository."
        return ctx

    files = instruction_files(repo, head_commit, changed, tree)
    if not files:
        ctx["reason"] = "No instruction file applies to the changed files."
        return ctx
    for f in files:
        evs = main.get(f["path"], [])
        f["read"] = coverage_of(evs, f["lines"])
        f["via"] = sorted({ev["via"] for ev in evs})
        f["subagent_only"] = f["read"] == "no" and bool(subs.get(f["path"]))
    read = sum(1 for f in files if f["read"] == "whole")
    ctx["instructions"] = files
    ctx["coverage"] = {"read": read, "total": len(files),
                       "percent": round(100.0 * read / len(files), 1)}
    ctx["scored"] = True
    return ctx


# -------------------------------------------------------------------- prompt


PROMPT_HEAD = """\
You check one thing: whether a code change follows the instruction files its author read.
You did not write the change. Judge only from the files and the diff below.

For every rule in these instruction files that applies to this change, give one verdict:
- "followed": the diff respects the rule.
- "broken": the diff goes against the rule. Put the line of the diff that shows it in "evidence".
  When the rule asks for something the diff lacks (a test, a changelog entry), say what is missing.
- "not_relevant": the rule is about other work. You may leave these out.
"severity" is "must" when the rule says must, never, always, required, do not or RULE; otherwise "should".
When two files state the same rule, give one verdict for it.
Do not invent rules, and do not judge anything that no rule mentions.

Answer with one JSON object and nothing else:
{"rules": [{"file": "<instruction file path>", "rule": "<the rule, quoted or shortened, 200 characters at most>", "severity": "must|should", "verdict": "followed|broken|not_relevant", "evidence": "<diff line or what is missing; empty when followed>"}]}
"""


def fence_for(text: str) -> str:
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def build_prompt(repo: Path, ctx: dict) -> str:
    if not ctx.get("scored"):
        raise ScanError("not scored, nothing to check: %s" % ctx.get("reason"))
    head, base = ctx["head_commit"], ctx["base_commit"]
    read = [f for f in ctx["instructions"] if f["read"] == "whole"]
    if not read:
        raise ScanError("the agent read none of the %d instruction files; no check to run"
                        % len(ctx["instructions"]))
    diff = git(repo, "diff", "--no-color", "--no-ext-diff", "%s...%s" % (base, head), "--")
    out = [PROMPT_HEAD, "## Changed files\n"]
    out += ["- %s" % p for p in ctx["changed_files"]]
    out.append("\n## Instruction files the author read (%d of %d that apply)\n"
               % (len(read), len(ctx["instructions"])))
    for f in read:
        body = show(repo, head, f["path"])
        fence = fence_for(body)
        out.append("### %s\n\n%smarkdown\n%s%s%s\n" % (
            f["path"], fence, body, "" if body.endswith("\n") else "\n", fence))
    fence = fence_for(diff)
    out.append("## Diff\n\n%sdiff\n%s%s%s\n" % (fence, diff, "" if diff.endswith("\n") else "\n", fence))
    return "\n".join(out)


# --------------------------------------------------------------------- score


def parse_verdict(text: str) -> dict:
    """The checker's answer: one JSON object, tolerating a ```json fence around it."""
    text = text.strip()
    m = re.match(r"^```(?:json)?\s*\n(.*)\n```$", text, re.S)
    if m:
        text = m.group(1)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ScanError("the verdict is not one JSON object: %s" % exc)
    if not isinstance(data, dict) or not isinstance(data.get("rules"), list):
        raise ScanError('the verdict must be {"rules": [...]}')
    return data


def squash(text: str) -> str:
    return " ".join(text.split())


def check_verdict(data: dict, read_paths: set[str], diff: str) -> list[dict]:
    problems, rules = [], []
    changed_lines = squash("\n".join(l[1:] for l in diff.splitlines()
                                     if l[:1] in "+-" and not l.startswith(("+++", "---"))))
    for i, r in enumerate(data["rules"]):
        where = "rule %d" % (i + 1)
        if not isinstance(r, dict):
            problems.append("%s is not an object" % where)
            continue
        bad = [k for k in ("file", "rule", "severity", "verdict") if not isinstance(r.get(k), str)]
        if r.get("evidence") is not None and not isinstance(r.get("evidence"), str):
            bad.append("evidence")
        if bad:
            problems.append("%s: %s must be text" % (where, ", ".join(bad)))
            continue
        if r["file"] not in read_paths:
            problems.append("%s: file %r is not one of the files the checker was given" % (where, r["file"]))
        if not r["rule"].strip():
            problems.append("%s: empty rule" % where)
        if r.get("verdict") not in VERDICTS:
            problems.append("%s: verdict must be one of %s" % (where, ", ".join(VERDICTS)))
        if r.get("severity") not in SEVERITIES:
            problems.append("%s: severity must be must or should" % where)
        evidence = str(r.get("evidence") or "").strip()
        if r.get("verdict") == "broken" and not evidence:
            problems.append("%s: a broken rule needs evidence" % where)
        rules.append({
            "file": r.get("file"), "rule": squash(str(r.get("rule") or ""))[:200],
            "severity": r.get("severity"), "verdict": r.get("verdict"), "evidence": evidence,
            # True when the evidence is a line of the diff, False when it names something missing
            "quoted": bool(evidence) and squash(evidence) in changed_lines,
        })
    if problems:
        raise ScanError("the verdict does not fit the expected shape:\n  " + "\n  ".join(problems))
    return rules


def count_broken(rules: list[dict]) -> tuple[int, int]:
    """(must, should) broken, one per evidence: the same diff line or missing item reported
    under two rules, or the same rule stated in two files, counts once, at its higher severity."""
    worst: dict[str, str] = {}
    for r in rules:
        if r["verdict"] != "broken":
            continue
        key = squash(r["evidence"]).lower()
        if worst.get(key) != "must":
            worst[key] = r["severity"]
    must = sum(1 for v in worst.values() if v == "must")
    return must, len(worst) - must


def coverage_level(read: int, total: int) -> int:
    if read >= total:
        return 0
    pct = 100.0 * read / total
    if pct >= 75:
        return 1
    if pct >= 50:
        return 2
    return 3 if read > 0 else 4


def verdict_level(must: int, should: int) -> int:
    if must >= 2:
        return 4
    if must == 1:
        return 3
    if should >= 2:
        return 2
    return 1 if should == 1 else 0


def note_for(read: int, total: int, must: int, should: int) -> str:
    head = "%d of %d rule files read" % (read, total)
    if read == 0:
        return head + "."
    if must and should:
        return "%s; %d must, %d other rule%s broken." % (head, must, should, "" if should == 1 else "s")
    if must:
        return "%s; %d must rule%s broken." % (head, must, "" if must == 1 else "s")
    if should:
        return "%s; %d rule%s broken." % (head, should, "" if should == 1 else "s")
    return head + "; all followed."


def score(repo: Path, ctx: dict, verdict_text: str | None) -> dict:
    if not ctx.get("scored"):
        return {"level": None, "label": "Not scored", "note": ctx.get("reason") or "Not scored.",
                "coverage": None, "rules": [], "unread": []}
    cov = ctx["coverage"]
    read_paths = {f["path"] for f in ctx["instructions"] if f["read"] == "whole"}
    rules = []
    if read_paths:
        if verdict_text is None:
            raise ScanError("pass --verdict: the checker's answer to the prompt")
        diff = git(repo, "diff", "--no-color", "--no-ext-diff",
                   "%s...%s" % (ctx["base_commit"], ctx["head_commit"]), "--")
        rules = check_verdict(parse_verdict(verdict_text), read_paths, diff)
    must, should = count_broken(rules)
    c_level = coverage_level(cov["read"], cov["total"])
    v_level = verdict_level(must, should)
    level = max(c_level, v_level)
    return {
        "level": level, "label": LEVEL_NAMES[level],
        "coverage_level": c_level, "verdict_level": v_level,
        "note": note_for(cov["read"], cov["total"], must, should),
        "coverage": cov,
        "broken": {"must": must, "should": should},
        "followed": sum(1 for r in rules if r["verdict"] == "followed"),
        "rules": rules,
        "unread": [{"path": f["path"], "read": f["read"], "subagent_only": f["subagent_only"]}
                   for f in ctx["instructions"] if f["read"] != "whole"],
    }


def markdown(result: dict) -> str:
    out = ["## " + SECTION, ""]
    if result["level"] is None:
        out.append(result["note"])
        return "\n".join(out) + "\n"
    cov = result["coverage"]
    c, v = result["coverage_level"], result["verdict_level"]
    cause = ("both coverage and rules broken" if c == v and c > 0 else
             "coverage" if c > v else "rules broken" if v > c else "")
    out.append("Level %d (%s)%s. The agent read %d of the %d instruction files that apply to the "
               "changed files (%s%%)." % (result["level"], result["label"],
                                          (", set by " + cause) if cause else "",
                                          cov["read"], cov["total"], "%g" % cov["percent"]))
    broken = [r for r in result["rules"] if r["verdict"] == "broken"]
    if broken:
        out += ["", "Rules broken:", ""]
        for r in sorted(broken, key=lambda r: (r["severity"] != "must", r["file"], r["rule"])):
            ev = r["evidence"].replace("`", "'")
            out.append("- %s rule in `%s`: %s Evidence: %s" % (
                r["severity"].capitalize(), r["file"], r["rule"],
                ("`%s`" % ev) if r["quoted"] else ev))
    if result["unread"]:
        out += ["", "Not read whole:", ""]
        for u in result["unread"]:
            tag = "partly read" if u["read"] == "partial" else (
                "read by a subagent only" if u["subagent_only"] else "not read")
            out.append("- `%s` (%s)" % (u["path"], tag))
    out += ["", "Rules followed: %d." % result.get("followed", 0)]
    return "\n".join(out) + "\n"


# ----------------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="rules_scan.py",
        description="Did the agent that wrote a change follow the repository's instruction files?",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "level = the worse of two:\n"
            "  coverage  all read 0, >=75%% 1, >=50%% 2, some 3, none 4\n"
            "  verdict   none broken 0, one should 1, several should 2, one must 3, several must 4\n\n"
            "examples:\n"
            "  rules_scan.py sessions\n"
            "  rules_scan.py context --session latest --base origin/main -o ctx.json\n"
            "  rules_scan.py prompt --context ctx.json -o prompt.md\n"
            "  rules_scan.py score --context ctx.json --verdict verdict.json --pr-score\n"
        ),
    )
    ap.add_argument("--version", action="version", version="rules_scan.py " + VERSION)
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("sessions", help="list Claude Code session logs that worked in this repository")
    s.add_argument("--logs-dir", metavar="DIR", help="default: ~/.claude/projects")
    s.add_argument("--log-root", action="append", default=[], metavar="DIR",
                   help="another path of this repository as the logs saw it (repeatable)")

    c = sub.add_parser("context", help="instruction files that apply, and which ones the agent read")
    c.add_argument("--session", action="append", default=[], metavar="LOG",
                   help="a .jsonl path, a session id, or latest (repeatable); none = not scored")
    c.add_argument("--base", metavar="REF", help="default: $GITHUB_BASE_REF, origin/HEAD, HEAD^")
    c.add_argument("--head", metavar="REF", default="HEAD")
    c.add_argument("--logs-dir", metavar="DIR", help="default: ~/.claude/projects")
    c.add_argument("--log-root", action="append", default=[], metavar="DIR",
                   help="another path of this repository as the logs saw it (repeatable)")
    c.add_argument("-o", "--out", metavar="FILE", help="write the context here instead of stdout")

    p = sub.add_parser("prompt", help="the one prompt for the checker agent")
    p.add_argument("--context", required=True, metavar="FILE")
    p.add_argument("-o", "--out", metavar="FILE")

    r = sub.add_parser("score", help="check the checker's answer and compute the level")
    r.add_argument("--context", required=True, metavar="FILE")
    r.add_argument("--verdict", metavar="FILE", help="the checker's JSON answer")
    fmt = r.add_mutually_exclusive_group()
    fmt.add_argument("--json", action="store_true", help="the full result as JSON")
    fmt.add_argument("--pr-score", action="store_true", help="print '--rules N --rules-note TEXT'")
    fmt.add_argument("--markdown", action="store_true", help="print the ## Agent Rules section")
    return ap


def write(text: str, out: str | None) -> None:
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)


def main(argv=None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        repo = repo_root(Path.cwd())
        if args.cmd == "sessions":
            roots = [str(repo), os.path.realpath(str(repo))] + args.log_root
            rows = find_sessions(logs_dir(args.logs_dir), sorted(set(roots)))
            if not rows:
                print("no session log worked in %s" % repo, file=sys.stderr)
                return 1
            for row in rows:
                print("%s  %-36s  %6d entries  %s" % (
                    time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(row["mtime"])),
                    row["id"], row["entries"], row["path"]))
            return 0

        if args.cmd == "context":
            roots = sorted({str(repo), os.path.realpath(str(repo))} | set(args.log_root))
            sessions = resolve_sessions(args.session, logs_dir(args.logs_dir), roots)
            for s in sessions:
                print("session: %s" % s, file=sys.stderr)
            base = resolve_base(repo, args.base)
            ctx = build_context(repo, sessions, base, args.head, args.log_root)
            write(json.dumps(ctx, indent=2, ensure_ascii=False) + "\n", args.out)
            if ctx["scored"]:
                cov = ctx["coverage"]
                print("coverage: %d of %d instruction files read whole" % (cov["read"], cov["total"]),
                      file=sys.stderr)
            else:
                print("not scored: %s" % ctx["reason"], file=sys.stderr)
            return 0

        ctx = json.loads(Path(args.context).read_text(encoding="utf-8"))

        if args.cmd == "prompt":
            text = build_prompt(repo, ctx)
            write(text, args.out)
            if args.out:
                print("prompt: %d characters in %s" % (len(text), args.out), file=sys.stderr)
            return 0

        verdict = Path(args.verdict).read_text(encoding="utf-8") if args.verdict else None
        result = score(repo, ctx, verdict)
    except (ScanError, OSError, json.JSONDecodeError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2

    if args.pr_score:
        level = "na" if result["level"] is None else str(result["level"])
        print("--rules %s --rules-note %s" % (level, shlex.quote(result["note"])))
    elif args.markdown:
        sys.stdout.write(markdown(result))
    elif args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        if result["level"] is None:
            print("rules not scored  %s" % result["note"])
        else:
            print("rules %d  %s  (coverage %d, verdict %d)" % (
                result["level"], result["label"], result["coverage_level"], result["verdict_level"]))
            print("note: %s" % result["note"])
            for u in result["unread"]:
                print("  unread: %s (%s)" % (u["path"], u["read"]))
            for r in result["rules"]:
                if r["verdict"] == "broken":
                    print("  broken %s: %s [%s]" % (r["severity"], r["rule"], r["file"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
