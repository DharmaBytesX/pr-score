"""Tests for pr_score.py: the card is never cropped, and the pull request carries the three sections
with the benchmark table in Performance.

    python3 -m unittest discover -s tests
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "pr_score.py"
sys.path.insert(0, str(HERE.parent))
import pr_score  # noqa: E402

TABLE = """| Benchmark | Before | After | Delta | n |
|---|---|---|---|---|
| generator, ms | 40 | 41 | +2.5% | 20 |"""


def run(*args, cwd=None):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True,
                          cwd=cwd or tempfile.mkdtemp())


def body(performance=None):
    return (
        "## Performance\n\n" + (TABLE if performance is None else performance) + "\n\n"
        "## Merge Danger\nlow\n\n"
        "## Blast Radius\nmodule\n"
    )


class NoteFits(unittest.TestCase):
    def test_short_note_renders_with_the_section_name(self):
        with tempfile.TemporaryDirectory() as d:
            r = run("1", "3", "3", "--perf-note", "One packet per change.", "-o", f"{d}/c", "--no-png")
            self.assertEqual(r.returncode, 0, r.stderr)
            svg = Path(f"{d}/c.svg").read_text()
            for ref in ("See Performance", "See Merge Danger", "See Blast Radius"):
                self.assertIn(ref, svg)

    def test_a_note_that_would_be_cropped_is_an_error(self):
        long_note = "A sentence that goes on and on about the mechanism and every number behind it, far too long."
        r = run("1", "3", "3", "--perf-note", long_note, "--no-png")
        self.assertEqual(r.returncode, 2)
        self.assertIn("does not fit", r.stderr)
        self.assertIn("characters at most", r.stderr)

    def test_validate_uses_the_pixels_not_a_character_count(self):
        # wide capitals run out of room before the same number of narrow letters would
        with self.assertRaises(ValueError):
            pr_score.validate_notes({"perf": "W" * 60, "merge": "ok", "blast": "ok"}, pr_score.REQUIRED_SECTIONS)
        pr_score.validate_notes({"perf": "n" * 50, "merge": "ok", "blast": "ok"}, pr_score.REQUIRED_SECTIONS)

    def test_the_built_in_notes_fit(self):
        for level in range(5):
            notes = {k: pr_score.NOTES[k][level] for k in pr_score.FACTOR_ORDER}
            pr_score.validate_notes(notes, pr_score.REQUIRED_SECTIONS)


class BodySections(unittest.TestCase):
    def write(self, text):
        path = Path(tempfile.mkdtemp()) / "body.md"
        path.write_text(text)
        return path

    def test_the_three_sections_in_order_pass(self):
        pr_score.check_body(self.write(body()))

    def test_a_missing_section_is_an_error(self):
        text = "## Performance\n\n" + TABLE + "\n\n## Blast Radius\nmodule\n"
        with self.assertRaises(ValueError) as e:
            pr_score.check_body(self.write(text))
        self.assertIn("Merge Danger", str(e.exception))

    def test_the_wrong_name_is_an_error(self):
        text = ("## Performance\n\n" + TABLE + "\n\n## Merge danger\nlow\n\n## Blast Radius\nmodule\n")
        with self.assertRaises(ValueError) as e:
            pr_score.check_body(self.write(text))
        self.assertIn("Merge Danger", str(e.exception))

    def test_the_wrong_order_is_an_error(self):
        text = ("## Blast Radius\nmodule\n\n## Performance\n\n" + TABLE + "\n\n## Merge Danger\nlow\n")
        with self.assertRaises(ValueError) as e:
            pr_score.check_body(self.write(text))
        self.assertIn("order", str(e.exception))

    def test_an_empty_section_is_an_error(self):
        text = "## Performance\n\n## Merge Danger\nlow\n\n## Blast Radius\nmodule\n"
        with self.assertRaises(ValueError) as e:
            pr_score.check_body(self.write(text))
        self.assertIn("empty", str(e.exception))

    def test_performance_without_a_benchmark_table_is_an_error(self):
        with self.assertRaises(ValueError) as e:
            pr_score.check_body(self.write(body("No benchmark was run.")))
        self.assertIn("benchmark table", str(e.exception))

    def test_a_table_without_a_data_row_is_an_error(self):
        table = "| Benchmark | Before | After |\n|---|---|---|"
        with self.assertRaises(ValueError):
            pr_score.check_body(self.write(body(table)))


if __name__ == "__main__":
    unittest.main()
