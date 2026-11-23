"""Tests for pr_score.py: text never gets cropped, the grade follows the documented
weights and bands, the render is deterministic, and the pull request carries the three
sections with the benchmark table in Performance.

    python3 -m unittest discover -s tests
"""
import json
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


class TestText(unittest.TestCase):
    def test_clean_nfc(self):
        self.assertEqual(pr_score.clean("e\u0301"), "\u00e9")

    def test_clean_collapses_and_strips_control(self):
        self.assertEqual(pr_score.clean(" a\t b\n\x00 c "), "a b c")

    def test_clean_none_and_numbers(self):
        self.assertEqual(pr_score.clean(None), "")
        self.assertEqual(pr_score.clean(42), "42")

    def test_escape(self):
        self.assertEqual(pr_score.esc('<a&"\'>'), "&lt;a&amp;&quot;&apos;&gt;")

    def test_width_known(self):
        self.assertAlmostEqual(pr_score.text_w("A", 10), 6.899, places=3)
        self.assertAlmostEqual(pr_score.text_w(" ", 10), 2.812, places=3)

    def test_width_unknown_fallback(self):
        self.assertAlmostEqual(pr_score.text_w("\u4e2d", 10), 6.2, places=3)

    def test_fit_keeps_short(self):
        self.assertEqual(pr_score.fit("hello", 10 ** 6, 12), "hello")

    def test_fit_impossible(self):
        self.assertEqual(pr_score.fit("hello", 0, 12), "")

    def test_fit_truncates_and_marks(self):
        out = pr_score.fit("a" * 100, 100, 12)
        self.assertLessEqual(pr_score.text_w(out, 12), 100)
        self.assertTrue(out.endswith("\u2026"))

    def test_fit_never_exceeds(self):
        for text in ("W" * 40, "n" * 40, "Mixed Case Text Here"):
            for width in (5, 17, 40, 90, 150):
                out = pr_score.fit(text, width, 14)
                self.assertLessEqual(pr_score.text_w(out, 14), width, (text, width, out))

    def test_caption(self):
        self.assertEqual(pr_score.build_caption("no dot", "Performance"), "no dot. See Performance")
        self.assertEqual(pr_score.build_caption("done.", "Merge Danger"), "done. See Merge Danger")
        self.assertEqual(pr_score.build_caption("", ""), "")

    def test_ref_text(self):
        self.assertEqual(pr_score.ref_text("Performance"), "See Performance")
        self.assertEqual(pr_score.ref_text("4.2"), "See Section 4.2")
        self.assertEqual(pr_score.ref_text(""), "")

    def test_longest_fit(self):
        avail = 60
        n = pr_score.longest_fit("W" * 20, avail, 14)
        self.assertLessEqual(pr_score.text_w("W" * n, 14), avail)
        self.assertGreater(pr_score.text_w("W" * (n + 1), 14), avail)

    def test_has_table(self):
        self.assertTrue(pr_score.has_table("\n" + TABLE + "\n"))
        self.assertFalse(pr_score.has_table("| Benchmark | Before |\n|---|---|"))
        self.assertFalse(pr_score.has_table("no table here"))


class TestScoring(unittest.TestCase):
    def test_weights_sum_to_one(self):
        self.assertAlmostEqual(sum(pr_score.WEIGHTS.values()), 1.0)

    def test_clamp_level_accepts_zero_to_four(self):
        for level in range(5):
            self.assertEqual(pr_score.clamp_level(level), level)
            self.assertEqual(pr_score.clamp_level(str(level)), level)

    def test_clamp_level_rejects(self):
        for bad in (-1, 5, "x", None):
            with self.assertRaises(ValueError):
                pr_score.clamp_level(bad)

    def test_known_score(self):
        self.assertEqual(pr_score.total_score({"perf": 2, "merge": 3, "blast": 1}), 2.0)
        self.assertEqual(pr_score.total_score({k: 0 for k in pr_score.FACTOR_ORDER}), 0.0)
        self.assertEqual(pr_score.total_score({k: 4 for k in pr_score.FACTOR_ORDER}), 4.0)

    def test_extremes(self):
        self.assertEqual(pr_score.grade_for(0.0), ("A", 0))
        self.assertEqual(pr_score.grade_for(4.0), ("E", 4))

    def test_grade_boundaries(self):
        self.assertEqual(pr_score.grade_for(0.74)[0], "A")
        self.assertEqual(pr_score.grade_for(0.75)[0], "B")
        self.assertEqual(pr_score.grade_for(1.50)[0], "C")
        self.assertEqual(pr_score.grade_for(2.25)[0], "D")
        self.assertEqual(pr_score.grade_for(3.00)[0], "E")

    def test_grade_index_matches_letter(self):
        for score in (0.0, 0.7, 1.2, 2.0, 2.9, 3.5, 4.0):
            letter, idx = pr_score.grade_for(score)
            self.assertEqual(letter, "ABCDE"[idx])

    def test_monotonic_in_every_factor(self):
        for factor in pr_score.FACTOR_ORDER:
            prev = -1
            for level in range(5):
                levels = {k: 2 for k in pr_score.FACTOR_ORDER}
                levels[factor] = level
                idx = pr_score.grade_for(pr_score.total_score(levels))[1]
                self.assertGreaterEqual(idx, prev)
                prev = idx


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

    def test_the_body_flag_checks_the_sections(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "body.md"
            path.write_text(body())
            ok = run("1", "2", "1", "--body", str(path), "--no-png", "-o", f"{d}/c")
            self.assertEqual(ok.returncode, 0, ok.stderr)
            path.write_text("## Performance\n\n" + TABLE + "\n")
            bad = run("1", "2", "1", "--body", str(path), "--no-png", "-o", f"{d}/d")
            self.assertEqual(bad.returncode, 2)
            self.assertIn("Blast Radius", bad.stderr)


class Render(unittest.TestCase):
    def render(self, *args, theme="light"):
        with tempfile.TemporaryDirectory() as d:
            r = run(*args, "--theme", theme, "--no-png", "-o", f"{d}/c")
            self.assertEqual(r.returncode, 0, r.stderr)
            return Path(f"{d}/c.svg").read_text()

    def test_card_geometry_and_grade(self):
        svg = self.render("2", "3", "1")
        self.assertIn('width="800" height="244"', svg)
        self.assertIn("<title>PR score: C</title>", svg)
        for label in ("Performance", "Merge danger", "Blast radius"):
            self.assertIn(label, svg)

    def test_every_level_and_theme_renders(self):
        for theme in pr_score.THEMES:
            for level in range(5):
                svg = self.render(str(level), str(level), str(level), theme=theme)
                self.assertIn("<svg", svg)
                self.assertIn('fill="%s"' % pr_score.THEMES[theme]["bg"], svg)

    def test_output_is_byte_identical(self):
        a = self.render("2", "2", "2")
        b = self.render("2", "2", "2")
        self.assertEqual(a, b)

    def test_title_is_escaped(self):
        svg = self.render("1", "1", "1", "--title", "<acme/api#1>")
        self.assertIn("&lt;acme/api#1&gt;", svg)
        self.assertNotIn("<acme/api#1>", svg)

    def test_custom_section_pointer(self):
        svg = self.render("1", "1", "1", "--section", "4.2")
        self.assertIn("See Section 4.2", svg)


class Cli(unittest.TestCase):
    def test_json_shape(self):
        with tempfile.TemporaryDirectory() as d:
            r = run("2", "3", "1", "--json", "--no-png", "-o", f"{d}/c")
            self.assertEqual(r.returncode, 0, r.stderr)
            data = json.loads(r.stdout)
            self.assertEqual(set(data["sections"]), set(pr_score.FACTOR_ORDER))
            self.assertEqual(data["grade"], "C")
            self.assertEqual(data["score"], 2.0)
            self.assertEqual(data["factors"]["blast"]["level"], 1)
            self.assertEqual(data["factors"]["blast"]["section"], "Blast Radius")
            self.assertTrue(data["factors"]["perf"]["note"].startswith("Measurable"))
            self.assertTrue(data["files"][0].endswith(".svg"))
            self.assertEqual(len(data["files"]), 1)          # --no-png

    def test_json_with_section_override(self):
        with tempfile.TemporaryDirectory() as d:
            r = run("1", "1", "1", "--blast-section", "5.1", "--json", "--no-png", "-o", f"{d}/c")
            data = json.loads(r.stdout)
            self.assertEqual(data["sections"]["blast"], "5.1")
            self.assertIn("See Section 5.1", data["factors"]["blast"]["note"])

    def test_note_override(self):
        with tempfile.TemporaryDirectory() as d:
            r = run("1", "1", "1", "--perf-note", "No hot path.", "--json", "--no-png", "-o", f"{d}/c")
            data = json.loads(r.stdout)
            self.assertEqual(data["factors"]["perf"]["note"], "No hot path. See Performance")

    def test_merge_and_blast_overrides(self):
        with tempfile.TemporaryDirectory() as d:
            r = run("1", "1", "1", "--merge-note", "Revert one commit.",
                    "--blast-note", "Two call sites.", "--json", "--no-png", "-o", f"{d}/c")
            data = json.loads(r.stdout)
            self.assertEqual(data["factors"]["merge"]["note"], "Revert one commit. See Merge Danger")
            self.assertEqual(data["factors"]["blast"]["note"], "Two call sites. See Blast Radius")

    def test_title_in_json(self):
        with tempfile.TemporaryDirectory() as d:
            r = run("1", "1", "1", "--title", "acme/api#7", "--json", "--no-png", "-o", f"{d}/c")
            self.assertEqual(json.loads(r.stdout)["title"], "acme/api#7")

    def test_nested_output_directory_is_created(self):
        with tempfile.TemporaryDirectory() as d:
            r = run("1", "1", "1", "--no-png", "-o", f"{d}/a/b/card")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(Path(f"{d}/a/b/card.svg").is_file())

    def test_check_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            r = run("1", "2", "3", "--check", "-o", f"{d}/c")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("C  2.05/4", r.stdout)
            self.assertEqual(list(Path(d).iterdir()), [])

    def test_strict_fails_on_d_or_e(self):
        self.assertEqual(run("4", "4", "4", "--check", "--strict").returncode, 1)
        self.assertEqual(run("0", "0", "0", "--check", "--strict").returncode, 0)

    def test_a_level_out_of_range_is_a_usage_error(self):
        r = run("9", "0", "0", "--no-png")
        self.assertEqual(r.returncode, 2)
        self.assertIn("between 0 and 4", r.stderr)

    def test_too_many_positional_levels(self):
        self.assertEqual(run("1", "2", "3", "4", "--no-png").returncode, 2)

    def test_empty_out_is_rejected(self):
        self.assertEqual(run("1", "2", "3", "--out", "  ").returncode, 2)

    def test_version(self):
        r = run("--version")
        self.assertEqual(r.returncode, 0)
        self.assertIn("pr_score.py", r.stdout)

    def test_png_requires_a_renderer(self):
        import shutil
        if shutil.which("rsvg-convert"):
            self.skipTest("rsvg-convert is installed")
        with tempfile.TemporaryDirectory() as d:
            r = run("1", "1", "1", "--png", "-o", f"{d}/c")
            self.assertEqual(r.returncode, 1)
            self.assertIn("rsvg-convert", r.stderr)


if __name__ == "__main__":
    unittest.main()
