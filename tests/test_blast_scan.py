"""Tests for blast_scan.py: the count is uses outside the definition, imports and
tests are kept apart, and the suggested level follows the documented thresholds.

    python3 -m unittest discover -s tests
"""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "blast_scan.py"
sys.path.insert(0, str(HERE.parent))
import blast_scan  # noqa: E402

ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
           GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
           GIT_CONFIG_NOSYSTEM="1")


def sh(cwd, *args):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True,
                          env=ENV, check=True)


def make_repo(files: dict) -> Path:
    d = Path(tempfile.mkdtemp())
    sh(d, "git", "init", "-q")
    write(d, files)
    sh(d, "git", "add", "-A")
    sh(d, "git", "commit", "-qm", "base")
    return d


def write(root: Path, files: dict):
    for name, body in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(body).lstrip())


def commit(root: Path, files: dict, msg="change"):
    write(root, files)
    sh(root, "git", "add", "-A")
    sh(root, "git", "commit", "-qm", msg)


def scan(root: Path, *args):
    return subprocess.run([sys.executable, str(SCRIPT), "--base", "HEAD^", *args],
                          cwd=root, capture_output=True, text=True, env=ENV)


class Counting(unittest.TestCase):
    def test_uses_exclude_definition_imports_and_tests(self):
        root = make_repo({
            "pkg/util.py": """
                def parse_price(text):
                    return int(text)
            """,
            "pkg/cart.py": """
                from pkg.util import parse_price
                total = parse_price("1") + parse_price("2")
            """,
            "pkg/sub/receipt.py": """
                from pkg.util import parse_price
                x = parse_price("3")
            """,
            "tests/test_util.py": """
                from pkg.util import parse_price
                assert parse_price("4") == 4
            """,
        })
        commit(root, {"pkg/util.py": """
            def parse_price(text):
                return int(str(text).strip())
        """})
        r = scan(root, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        sym = json.loads(r.stdout)["symbols"][0]
        self.assertEqual(sym["name"], "parse_price")
        self.assertEqual(sym["uses"], 4)          # 2 in cart, 1 in receipt, 1 test
        self.assertEqual(sym["test_uses"], 1)
        self.assertEqual(sym["imports"], 3)
        self.assertEqual(sym["external_uses"], 3)
        self.assertEqual(sym["external_files"], 2)
        self.assertEqual(sym["module_count"], 1)  # pkg and pkg/sub are one module

    def test_a_method_is_counted_by_dot_calls(self):
        root = make_repo({
            "app/store.py": """
                class Store:
                    def save(self, row):
                        return row

                def save(row):
                    return row
            """,
            "app/api.py": """
                from app.store import Store

                def put(store, row):
                    store.save(row)
                    save(row)
            """,
        })
        commit(root, {"app/store.py": """
            class Store:
                def save(self, row):
                    return dict(row)
        """})
        r = scan(root, "--json")
        sym = json.loads(r.stdout)["symbols"][0]
        self.assertEqual(sym["name"], "save")
        self.assertTrue(sym["method"])
        # the changed symbol is the method: only `.save(` counts, not the bare
        # call to the unrelated module-level `save`
        self.assertEqual(sym["uses"], 1)

    def test_a_change_without_a_function_reports_nothing(self):
        root = make_repo({"conf.py": "LIMIT = 1\n"})
        commit(root, {"conf.py": "LIMIT = 2\n"})
        r = scan(root, "--json")
        result = json.loads(r.stdout)
        self.assertEqual(result["blast"]["level"], 0)
        self.assertEqual(result["symbols"], [])
        self.assertIn("--symbol", r.stderr)


class Deletions(unittest.TestCase):
    def test_a_removed_function_is_still_counted(self):
        root = make_repo({
            "lib/old.py": "def legacy_rate(x):\n    return x * 2\n",
            "app/use.py": "from lib.old import legacy_rate\nr = legacy_rate(10)\n",
        })
        sh(root, "git", "rm", "-q", "lib/old.py")
        sh(root, "git", "commit", "-qm", "drop legacy_rate")
        r = scan(root, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        sym = json.loads(r.stdout)["symbols"][0]
        self.assertEqual(sym["name"], "legacy_rate")
        self.assertEqual(sym["external_uses"], 1)


class Levels(unittest.TestCase):
    def repo_with_callers(self, callers: dict):
        root = make_repo({
            "lib/format.py": """
                def money(v):
                    return v
            """,
            **{name: "from lib.format import money\nx = money(1)\n" for name in callers},
        })
        commit(root, {"lib/format.py": """
            def money(v):
                return round(v, 2)
        """})
        return root

    def test_one_module_is_local(self):
        r = scan(self.repo_with_callers({"lib/a.py": "", "lib/b.py": ""}), "--json")
        self.assertEqual(json.loads(r.stdout)["blast"]["level"], 1)

    def test_several_modules_are_module_wide(self):
        r = scan(self.repo_with_callers({"web/a.py": "", "jobs/b.py": ""}), "--json")
        self.assertEqual(json.loads(r.stdout)["blast"]["level"], 2)

    def test_system_wide_is_never_inferred(self):
        callers = {"m%d/f.py" % i: "" for i in range(8)}
        r = scan(self.repo_with_callers(callers), "--json")
        self.assertEqual(json.loads(r.stdout)["blast"]["level"], 3)


class Cli(unittest.TestCase):
    def test_pr_score_flags_are_ready_to_eval(self):
        root = make_repo({"a.py": "def f(x):\n    return x\n",
                          "b.py": "from a import f\nf(1)\n"})
        commit(root, {"a.py": "def f(x):\n    return x + 1\n"})
        r = scan(root, "--pr-score")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout.strip(), r"^--blast [0-4] --blast-note '.+'$")

    def test_symbol_flag_covers_a_diff_git_cannot_name(self):
        root = make_repo({"a.py": "def f(x):\n    return x\n",
                          "b.py": "from a import f\nf(1)\n"})
        commit(root, {"b.py": "from a import f\nf(1)\nf(2)\n"})
        r = scan(root, "--symbol", "f", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        names = [s["name"] for s in json.loads(r.stdout)["symbols"]]
        self.assertIn("f", names)
        sym = next(s for s in json.loads(r.stdout)["symbols"] if s["name"] == "f")
        self.assertEqual(sym["external_uses"], 2)

    def test_outside_a_repository_it_fails_cleanly(self):
        d = Path(tempfile.mkdtemp())
        r = subprocess.run([sys.executable, str(SCRIPT)], cwd=d,
                           capture_output=True, text=True,
                           env=dict(os.environ, GIT_CEILING_DIRECTORIES=str(d)))
        self.assertEqual(r.returncode, 2)
        self.assertIn("error:", r.stderr)


class Notes(unittest.TestCase):
    def test_notes_fit_the_card(self):
        sym = {"external_uses": 1234, "external_files": 99, "module_count": 12}
        self.assertLessEqual(len(blast_scan.note_for(sym)), 55)
        self.assertEqual(blast_scan.note_for(None), "No function changed in the diff.")


if __name__ == "__main__":
    unittest.main()
