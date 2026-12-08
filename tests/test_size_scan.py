"""Tests for size_scan.py: authored-line counting, generated-file exclusion, level thresholds.

    python3 -m unittest discover -s tests
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import size_scan  # noqa: E402


def git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def make_repo() -> Path:
    repo = Path(tempfile.mkdtemp())
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "t@t")
    git(repo, "config", "user.name", "t")
    (repo / "app.py").write_text("def f():\n    return 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    return repo


class Level(unittest.TestCase):
    def test_thresholds(self):
        cases = {0: 0, 100: 0, 101: 1, 400: 1, 401: 2, 1000: 2, 1001: 3, 2500: 3, 2501: 4, 10000: 4}
        for authored, level in cases.items():
            self.assertEqual(size_scan.level_for(authored), level, authored)

    def test_note_pluralises(self):
        self.assertEqual(size_scan.note_for(1, 1), "1 authored line, 1 file.")
        self.assertEqual(size_scan.note_for(3004, 2), "3004 authored lines, 2 files.")


class Scan(unittest.TestCase):
    def test_generated_and_lock_files_do_not_count(self):
        repo = make_repo()
        # tiny authored change plus a huge lockfile, a vendored blob and a migration
        (repo / "app.py").write_text("def f():\n    x = 1\n    y = 2\n    return x + y\n")
        (repo / "package-lock.json").write_text('{"x":1}\n' * 5000)
        (repo / "db" / "migrations").mkdir(parents=True)
        (repo / "db" / "migrations" / "0001.py").write_text("# generated\n" * 300)
        (repo / "vendor").mkdir()
        (repo / "vendor" / "lib.js").write_text("// big\n" * 5000)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "change")

        r = size_scan.scan(repo, "HEAD~1", "HEAD")
        self.assertEqual(r["level"], 0)              # a handful of authored lines
        self.assertEqual(r["files"], 1)
        self.assertEqual(r["excluded_files"], 3)
        self.assertLess(r["authored"], 20)

    def test_a_huge_authored_change_is_level_4(self):
        repo = make_repo()
        (repo / "app.py").write_text("".join("line_%d = %d\n" % (i, i) for i in range(3000)))
        git(repo, "commit", "-qam", "big")
        r = size_scan.scan(repo, "HEAD~1", "HEAD")
        self.assertEqual(r["level"], 4)
        self.assertGreater(r["authored"], 2500)

    def test_cited_thresholds_count_deletions_too(self):
        repo = make_repo()
        (repo / "app.py").write_text("".join("v%d = %d\n" % (i, i) for i in range(3000)))
        git(repo, "commit", "-qam", "grow")
        (repo / "app.py").write_text("")
        git(repo, "commit", "-qam", "delete")
        r = size_scan.scan(repo, "HEAD~1", "HEAD")
        self.assertEqual(r["level"], 4)              # deletions are authored work too


if __name__ == "__main__":
    unittest.main()
