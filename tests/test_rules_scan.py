"""Tests for rules_scan.py: which instruction files apply, which ones a Claude Code session log
shows the agent read (whole or in part), the prompt for the checker, and the level from its answer.

    python3 -m unittest discover -s tests
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "rules_scan.py"
PR_SCORE = HERE.parent / "pr_score.py"
sys.path.insert(0, str(HERE.parent))
import rules_scan  # noqa: E402

SESSION = "11111111-2222-3333-4444-555555555555"

FILES = {
    "AGENTS.md": (
        "# Rules\n\n"
        "- Never print secrets.\n"
        "- Read [the guide](docs/guide.md) before changing code.\n"
        "- Web links do not count: [site](https://example.com/x.md).\n"
        "- Mail me at someone@example.com.\n"
        "@rules/extra.md\n\n"
        "```md\n[not a link](fenced.md)\n@not-an-import.md\n```\n"
    ),
    "CLAUDE.md": "@AGENTS.md\n",
    "backend/AGENTS.md": "# Backend\n\n- Use type hints.\n- Add a test.\n- Log with the logger.\n",
    "frontend/AGENTS.md": "# Frontend\n\n- Use TypeScript.\n",
    "rules/extra.md": "# Extra\n\n- Keep functions short.\n",
    "docs/guide.md": "# Guide\n\none\ntwo\nthree\nfour\nfive\n",
    "fenced.md": "# should never be listed\n",
    "not-an-import.md": "# should never be listed\n",
    "backend/app.py": "def run():\n    return 1\n",
    ".agents/rules/python.md": '---\npaths:\n  - "backend/**/*.py"\n---\n# Python\n\n- No print.\n',
    ".agents/rules/frontend.md": '---\npaths: ["frontend/**/*.ts"]\n---\n# TS\n',
    ".agents/rules/always.md": "# Always\n\n- Be brief.\n",
}


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


def make_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    git(repo, "config", "commit.gpgsign", "false")
    for path, text in FILES.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    (repo / ".claude").mkdir()
    os.symlink("../.agents/rules", repo / ".claude" / "rules")
    os.symlink("AGENTS.md", repo / "backend" / "CLAUDE.md")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    (repo / "backend/app.py").write_text("def run():\n    print(TOKEN)\n    return 2\n")
    git(repo, "commit", "-q", "-am", "change")
    return Path(git(repo, "rev-parse", "--show-toplevel").strip())


def entry(**kw):
    return json.dumps(kw) + "\n"


def make_logs(root: Path, repo: Path) -> Path:
    """A session log in the shape Claude Code writes, plus one subagent log."""
    logs = root / "logs"
    proj = logs / "-tmp-repo"
    proj.mkdir(parents=True)
    r = str(repo)
    lines = [
        entry(type="attachment", cwd=r, attachment={"type": "instructions", "files": [
            {"path": str(Path.home() / ".claude/CLAUDE.md"), "type": "User"},
            {"path": r + "/CLAUDE.md", "type": "Project"}]}),
        entry(type="attachment", cwd=r, attachment={"type": "nested_memory", "path": r + "/AGENTS.md"}),
        # Claude Code logs a path rule by its real path, behind the .claude/rules symlink
        entry(type="attachment", cwd=r, attachment={"type": "nested_memory",
                                                    "path": r + "/.agents/rules/python.md"}),
        # backend/AGENTS.md in two Read calls that together cover all 5 lines
        entry(type="user", cwd=r, toolUseResult={"type": "text", "file": {
            "filePath": r + "/backend/AGENTS.md", "startLine": 1, "numLines": 2, "totalLines": 5}}),
        entry(type="user", cwd=r, toolUseResult={"type": "text", "file": {
            "filePath": r + "/backend/CLAUDE.md", "startLine": 3, "numLines": 3, "totalLines": 5}}),
        # the guide piped into head: only 3 of its 7 lines reach the agent
        entry(type="assistant", cwd=str(repo.parent), message={"content": [{
            "type": "tool_use", "name": "Bash",
            "input": {"command": "cd repo && cat docs/guide.md | head -3"}}]}),
        # a read outside the repository: counted, never listed
        entry(type="user", cwd=r, toolUseResult={"type": "text", "file": {
            "filePath": "/etc/hosts", "startLine": 1, "numLines": 1, "totalLines": 1}}),
        # a sidechain entry in the main log is not the main agent
        entry(type="user", cwd=r, isSidechain=True, toolUseResult={"type": "text", "file": {
            "filePath": r + "/docs/guide.md", "startLine": 1, "numLines": 7, "totalLines": 7}}),
    ]
    (proj / (SESSION + ".jsonl")).write_text("".join(lines))
    sub = proj / SESSION / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-x.jsonl").write_text(entry(type="user", cwd=r, isSidechain=True, toolUseResult={
        "type": "text", "file": {"filePath": r + "/rules/extra.md", "startLine": 1, "numLines": 3,
                                 "totalLines": 3}}))
    return logs


def run(*args, cwd):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, cwd=cwd)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        self.repo = make_repo(root)
        self.logs = make_logs(root, self.repo)
        self.ctx_path = root / "ctx.json"

    def tearDown(self):
        self.tmp.cleanup()

    def context(self, *extra):
        r = run("context", "--logs-dir", str(self.logs), "--base", "HEAD^", "-o", str(self.ctx_path),
                *extra, cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(self.ctx_path.read_text())

    def verdict(self, rules):
        path = self.ctx_path.parent / "verdict.json"
        path.write_text(json.dumps({"rules": rules}))
        return path


class InstructionFiles(Fixture):
    def test_applies_folder_import_and_link_files_only(self):
        head = git(self.repo, "rev-parse", "HEAD").strip()
        files = rules_scan.instruction_files(self.repo, head, ["backend/app.py"])
        self.assertEqual(
            [(f["path"], f["kind"], f["from"]) for f in files],
            [(".agents/rules/always.md", "rule", None),
             (".agents/rules/python.md", "rule", None),
             ("AGENTS.md", "folder", None),
             ("CLAUDE.md", "folder", None),
             ("backend/AGENTS.md", "folder", None),
             ("docs/guide.md", "link", "AGENTS.md"),
             ("rules/extra.md", "import", "AGENTS.md")])

    def test_rule_paths_and_globs(self):
        self.assertEqual(rules_scan.frontmatter_paths('---\npaths:\n  - "a/**"\n  - b.py\n---\nx'),
                         ["a/**", "b.py"])
        self.assertEqual(rules_scan.frontmatter_paths('---\npaths: ["x/*.ts", y]\n---\n'), ["x/*.ts", "y"])
        self.assertIsNone(rules_scan.frontmatter_paths("# no front matter\n"))
        self.assertIsNone(rules_scan.frontmatter_paths("---\ntitle: x\n---\n"))
        g = rules_scan.glob_re
        self.assertTrue(g("**/*.py").match("a.py"))
        self.assertTrue(g("**/*.py").match("a/b/c.py"))
        self.assertTrue(g("backend/**/*.py").match("backend/app.py"))
        self.assertFalse(g("backend/**/*.py").match("frontend/app.py"))
        self.assertTrue(g("infrahub_sdk/**").match("infrahub_sdk/ctl/x.py"))
        self.assertFalse(g("tests/*.py").match("tests/unit/x.py"))
        self.assertTrue(g("src/*.{ts,tsx}").match("src/a.tsx"))

    def test_a_symlinked_rule_file_is_its_target_once(self):
        head = git(self.repo, "rev-parse", "HEAD").strip()
        tree = rules_scan.GitTree(self.repo, head)
        self.assertEqual(tree.file("backend/CLAUDE.md"), "backend/AGENTS.md")
        self.assertEqual(tree.file(".claude/rules/python.md"), ".agents/rules/python.md")
        self.assertIsNone(tree.file("backend/missing.md"))
        paths = [f["path"] for f in rules_scan.instruction_files(self.repo, head, ["backend/app.py"])]
        self.assertNotIn("backend/CLAUDE.md", paths)
        self.assertEqual(paths.count("backend/AGENTS.md"), 1)

    def test_a_folder_below_the_change_does_not_apply(self):
        head = git(self.repo, "rev-parse", "HEAD").strip()
        paths = {f["path"] for f in rules_scan.instruction_files(self.repo, head, ["README"])}
        self.assertNotIn("backend/AGENTS.md", paths)
        self.assertNotIn("frontend/AGENTS.md", paths)

    def test_code_blocks_web_links_and_mail_are_skipped(self):
        text = FILES["AGENTS.md"]
        self.assertEqual(rules_scan.links_of(text, "AGENTS.md"), ["docs/guide.md"])
        self.assertEqual(rules_scan.imports_of(text, "AGENTS.md"), ["rules/extra.md"])

    def test_targets_resolve_from_the_file_and_never_leave_the_repo(self):
        self.assertEqual(rules_scan.links_of("[a](../x.md)", "docs/AGENTS.md"), ["x.md"])
        self.assertEqual(rules_scan.links_of("[a](../../x.md)", "docs/AGENTS.md"), [])
        self.assertEqual(rules_scan.links_of("[a](/dev/x.md#part)", "docs/AGENTS.md"), ["dev/x.md"])
        self.assertEqual(rules_scan.imports_of("@./sub/r.md", "a/CLAUDE.md"), ["a/sub/r.md"])


class ShellReads(unittest.TestCase):
    def reads(self, command, cwd="/repo"):
        return [(r["path"], r["start"], r["end"], r["tail"]) for r in rules_scan.shell_reads(command, cwd)]

    def test_cat_is_whole_and_follows_cd(self):
        self.assertEqual(self.reads("cd sub && cat A.md B.md"),
                         [("/repo/sub/A.md", 1, None, None), ("/repo/sub/B.md", 1, None, None)])

    def test_a_pipe_into_head_keeps_only_those_lines(self):
        self.assertEqual(self.reads("cat A.md | head -150"), [("/repo/A.md", 1, 150, None)])

    def test_a_pipe_into_a_filter_is_never_whole(self):
        self.assertEqual(self.reads("cat A.md | grep x"), [("/repo/A.md", 1, 0, None)])

    def test_head_tail_and_sed_ranges(self):
        self.assertEqual(self.reads("head -n 40 A.md"), [("/repo/A.md", 1, 40, None)])
        self.assertEqual(self.reads("head A.md"), [("/repo/A.md", 1, 10, None)])
        self.assertEqual(self.reads("head -c 100 A.md"), [("/repo/A.md", 1, 0, None)])
        self.assertEqual(self.reads("tail -n 5 A.md"), [("/repo/A.md", 1, None, 5)])
        self.assertEqual(self.reads("tail -n +1 A.md"), [("/repo/A.md", 1, None, None)])
        self.assertEqual(self.reads("sed -n '20,30p' A.md"), [("/repo/A.md", 20, 30, None)])

    def test_redirects_of_other_streams_keep_the_read(self):
        self.assertEqual(self.reads("cat A.md 2>/dev/null"), [("/repo/A.md", 1, None, None)])
        self.assertEqual(self.reads("cat A.md 2>&1"), [("/repo/A.md", 1, None, None)])
        self.assertEqual(self.reads("head -n 200 A.md 2> err.txt"), [("/repo/A.md", 1, 200, None)])
        self.assertEqual(self.reads("cat A.md 1>out.md"), [])

    def test_every_stage_of_a_pipeline_counts(self):
        self.assertEqual(self.reads("cat A.md | head -n 1000 | grep -i test"), [("/repo/A.md", 1, 0, None)])
        self.assertEqual(self.reads("cat A.md | head -5 | cat"), [("/repo/A.md", 1, 5, None)])
        self.assertEqual(self.reads("cat A.md | head -50 | head -5"), [("/repo/A.md", 1, 0, None)])

    def test_output_to_a_file_and_other_commands_are_not_reads(self):
        self.assertEqual(self.reads("cat A.md > B.md"), [])
        self.assertEqual(self.reads("grep -n rule A.md"), [])
        self.assertEqual(self.reads("cat <<EOF > f\nhello\nEOF"), [])

    def test_unbalanced_quotes_are_skipped(self):
        self.assertEqual(self.reads("cat 'A.md"), [])


class RefusedCommands(unittest.TestCase):
    def log(self, results):
        d = Path(tempfile.mkdtemp())
        lines = []
        for i, (body, error) in enumerate(results):
            lines.append(entry(type="assistant", cwd="/repo", message={"content": [{
                "type": "tool_use", "id": "t%d" % i, "name": "Bash",
                "input": {"command": "cat F%d.md" % i}}]}))
            lines.append(entry(type="user", cwd="/repo", message={"content": [{
                "type": "tool_result", "tool_use_id": "t%d" % i, "is_error": error, "content": body}]}))
        (d / "s.jsonl").write_text("".join(lines))
        return sorted(r["path"] for r in rules_scan.reads_in_log(d / "s.jsonl"))

    def test_a_command_that_never_ran_is_not_a_read(self):
        reads = self.log([
            ("# rules", False),                                                # ran
            ("Exit code 1\n# rules", True),                                    # ran, failed later
            ("Permission for this command was denied", True),                  # never ran
            ([{"type": "text", "text": "The user doesn't want to proceed"}], True),
        ])
        self.assertEqual(reads, ["/repo/F0.md", "/repo/F1.md"])


class Coverage(unittest.TestCase):
    def ev(self, start=1, end=None, tail=None):
        return {"start": start, "end": end, "tail": tail}

    def test_union_of_parts_is_whole(self):
        self.assertEqual(rules_scan.coverage_of([self.ev(1, 2), self.ev(3, 5)], 5), "whole")

    def test_a_gap_is_partial(self):
        self.assertEqual(rules_scan.coverage_of([self.ev(1, 2), self.ev(4, 5)], 5), "partial")

    def test_tail_and_bytes(self):
        self.assertEqual(rules_scan.coverage_of([self.ev(tail=10)], 5), "whole")
        self.assertEqual(rules_scan.coverage_of([self.ev(1, 0)], 5), "partial")
        self.assertEqual(rules_scan.coverage_of([], 5), "no")

    def test_levels(self):
        self.assertEqual([rules_scan.coverage_level(r, 4) for r in (4, 3, 2, 1, 0)], [0, 1, 2, 3, 4])
        self.assertEqual(rules_scan.verdict_level(0, 0), 0)
        self.assertEqual(rules_scan.verdict_level(0, 1), 1)
        self.assertEqual(rules_scan.verdict_level(0, 5), 2)
        self.assertEqual(rules_scan.verdict_level(1, 0), 3)
        self.assertEqual(rules_scan.verdict_level(2, 0), 4)


class Context(Fixture):
    def test_coverage_from_the_session_log(self):
        ctx = self.context("--session", SESSION)
        self.assertTrue(ctx["scored"])
        read = {f["path"]: (f["read"], f["via"], f["subagent_only"]) for f in ctx["instructions"]}
        self.assertEqual(read, {
            "AGENTS.md": ("whole", ["auto"], False),
            "CLAUDE.md": ("whole", ["auto"], False),
            "backend/AGENTS.md": ("whole", ["read"], False),
            "docs/guide.md": ("partial", ["shell"], False),     # the sidechain read does not count
            "rules/extra.md": ("no", [], True),                 # read by a subagent only
            ".agents/rules/always.md": ("no", [], False),
            ".agents/rules/python.md": ("whole", ["auto"], False),
        })
        self.assertEqual(ctx["coverage"], {"read": 4, "total": 7, "percent": 57.1})
        self.assertEqual(ctx["outside_reads"], 2)                # ~/.claude/CLAUDE.md, /etc/hosts
        self.assertEqual(ctx["changed_files"], ["backend/app.py"])

    def test_no_session_is_not_scored_never_zero(self):
        ctx = self.context()
        self.assertFalse(ctx["scored"])
        self.assertIn("No agent session log", ctx["reason"])
        r = run("score", "--context", str(self.ctx_path), "--pr-score", cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("--rules na "))

    def test_latest_and_sessions_find_the_log(self):
        r = run("sessions", "--logs-dir", str(self.logs), cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(SESSION, r.stdout)
        ctx = self.context("--session", "latest")
        self.assertEqual(ctx["sessions"], [SESSION])

    def test_a_sibling_folder_with_the_same_prefix_is_not_the_repo(self):
        log = self.logs / "-tmp-repo" / (SESSION + ".jsonl")
        sibling = self.logs.parent / "other.jsonl"
        sibling.write_text(entry(type="user", cwd=str(self.repo) + "-old"))
        self.assertEqual(rules_scan.touches_repo(sibling, [str(self.repo)]), 0)
        self.assertGreater(rules_scan.touches_repo(log, [str(self.repo)]), 0)


class PromptAndScore(Fixture):
    def setUp(self):
        super().setUp()
        self.context("--session", SESSION)

    def prompt(self):
        r = run("prompt", "--context", str(self.ctx_path), cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_prompt_holds_what_was_read_and_the_diff_only(self):
        text = self.prompt()
        self.assertIn("(4 of 7 that apply)", text)
        self.assertIn("### backend/AGENTS.md", text)
        self.assertIn("- Never print secrets.", text)
        self.assertNotIn("### docs/guide.md", text)              # partly read: not given
        self.assertNotIn("### rules/extra.md", text)             # not read: not given
        self.assertIn("+    print(TOKEN)", text)
        self.assertEqual(text, self.prompt())                     # same input, same prompt

    def test_score_takes_the_worse_of_coverage_and_verdict(self):
        v = self.verdict([
            {"file": "AGENTS.md", "rule": "Never print secrets.", "severity": "must",
             "verdict": "broken", "evidence": "print(TOKEN)"},
            {"file": "backend/AGENTS.md", "rule": "Add a test.", "severity": "should",
             "verdict": "broken", "evidence": "No test file in the diff."},
            {"file": "backend/AGENTS.md", "rule": "Use type hints.", "severity": "should",
             "verdict": "followed", "evidence": ""},
        ])
        r = run("score", "--context", str(self.ctx_path), "--verdict", str(v), "--json", cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout)
        self.assertEqual((res["coverage_level"], res["verdict_level"], res["level"]), (2, 3, 3))
        self.assertEqual(res["note"], "4 of 7 rule files read; 1 must, 1 other rule broken.")
        quoted = {r["rule"]: r["quoted"] for r in res["rules"]}
        self.assertTrue(quoted["Never print secrets."])
        self.assertFalse(quoted["Add a test."])                    # names what is missing

    def test_pr_score_flags_render_a_card(self):
        v = self.verdict([{"file": "AGENTS.md", "rule": "Never print secrets.", "severity": "must",
                           "verdict": "followed", "evidence": ""}])
        r = run("score", "--context", str(self.ctx_path), "--verdict", str(v), "--pr-score", cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        import shlex
        flags = shlex.split(r.stdout)
        self.assertEqual(flags[:2], ["--rules", "2"])
        with tempfile.TemporaryDirectory() as d:
            card = subprocess.run([sys.executable, str(PR_SCORE), "1", "1", "1", "0", "0", *flags,
                                   "--no-png", "--json", "-o", d + "/c"], capture_output=True, text=True)
            self.assertEqual(card.returncode, 0, card.stderr)
            self.assertEqual(json.loads(card.stdout)["rules"]["level"], 2)

    def test_markdown_section(self):
        v = self.verdict([{"file": "AGENTS.md", "rule": "Never print secrets.", "severity": "must",
                           "verdict": "broken", "evidence": "print(TOKEN)"}])
        r = run("score", "--context", str(self.ctx_path), "--verdict", str(v), "--markdown", cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("## Agent Rules\n"))
        self.assertIn("Level 3 (Large gaps), set by rules broken.", r.stdout)
        self.assertIn("Must rule in `AGENTS.md`: Never print secrets. Evidence: `print(TOKEN)`", r.stdout)
        self.assertIn("`docs/guide.md` (partly read)", r.stdout)
        self.assertIn("`rules/extra.md` (read by a subagent only)", r.stdout)

    def test_a_verdict_that_does_not_fit_is_refused(self):
        bad = [
            [{"file": "rules/extra.md", "rule": "x", "severity": "must", "verdict": "followed"}],
            [{"file": "AGENTS.md", "rule": "x", "severity": "must", "verdict": "broken", "evidence": ""}],
            [{"file": "AGENTS.md", "rule": "x", "severity": "high", "verdict": "followed"}],
            [{"file": "AGENTS.md", "rule": "x", "severity": "must", "verdict": "maybe"}],
        ]
        for rules in bad:
            r = run("score", "--context", str(self.ctx_path), "--verdict", str(self.verdict(rules)),
                    cwd=self.repo)
            self.assertEqual(r.returncode, 2, rules)
            self.assertIn("does not fit", r.stderr)

    def test_one_violation_reported_under_two_rules_counts_once(self):
        v = self.verdict([
            {"file": "AGENTS.md", "rule": "Never print secrets.", "severity": "must",
             "verdict": "broken", "evidence": "print(TOKEN)"},
            {"file": "backend/AGENTS.md", "rule": "Log with the logger.", "severity": "should",
             "verdict": "broken", "evidence": " print(TOKEN) "},
        ])
        r = run("score", "--context", str(self.ctx_path), "--verdict", str(v), "--json", cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout)
        self.assertEqual((res["broken"], res["verdict_level"]), ({"must": 1, "should": 0}, 3))

    def test_a_field_of_the_wrong_type_is_refused_not_a_crash(self):
        v = self.verdict([{"file": ["AGENTS.md"], "rule": "x", "severity": "must", "verdict": "followed"}])
        r = run("score", "--context", str(self.ctx_path), "--verdict", str(v), cwd=self.repo)
        self.assertEqual(r.returncode, 2)
        self.assertIn("file must be text", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_prompt_shows_the_target_of_a_symlinked_file(self):
        text = self.prompt()
        self.assertNotIn("### backend/CLAUDE.md", text)
        self.assertIn("- Use type hints.", text)

    def test_a_fenced_json_answer_is_accepted(self):
        path = self.ctx_path.parent / "fenced.json"
        path.write_text('```json\n{"rules": []}\n```\n')
        r = run("score", "--context", str(self.ctx_path), "--verdict", str(path), "--json", cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_score_needs_the_verdict_when_files_were_read(self):
        r = run("score", "--context", str(self.ctx_path), cwd=self.repo)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--verdict", r.stderr)

    def test_nothing_read_is_level_4_without_a_checker(self):
        ctx = json.loads(self.ctx_path.read_text())
        for f in ctx["instructions"]:
            f["read"] = "no"
        ctx["coverage"] = {"read": 0, "total": 7, "percent": 0.0}
        self.ctx_path.write_text(json.dumps(ctx))
        r = run("score", "--context", str(self.ctx_path), "--json", cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout)
        self.assertEqual((res["level"], res["note"]), (4, "0 of 7 rule files read."))
        r = run("prompt", "--context", str(self.ctx_path), cwd=self.repo)
        self.assertEqual(r.returncode, 2)


class NotesFitTheCard(unittest.TestCase):
    def test_level_names_match_the_card(self):
        import pr_score
        self.assertEqual(rules_scan.LEVEL_NAMES, pr_score.RULES["levels"])

    def test_longest_notes_fit(self):
        import pr_score
        for note in (rules_scan.note_for(12, 15, 12, 12), rules_scan.note_for(9, 12, 0, 0),
                     "No instruction file applies to the changed files.",
                     "The session logs never read a file of this repository.",
                     "No changed file between base and head."):
            rules = pr_score.rules_line(3, note)
            pr_score.validate_notes(
                {k: "ok" for k in pr_score.FACTOR_ORDER}, pr_score.REQUIRED_SECTIONS, rules)


if __name__ == "__main__":
    unittest.main()
