"""Tests for security_scan.py: new-vs-base filtering, severity -> level, the process floor,
and the combined security level.

    python3 -m unittest discover -s tests
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import security_scan  # noqa: E402

SCRIPT = HERE.parent / "security_scan.py"


def trivy(*findings):
    return {"Results": [{"Vulnerabilities": [dict(f) for f in findings]}]}


def vuln(vid, sev, pkg="pkg", installed="1.0", fixed="1.1"):
    """Raw Trivy shape, for writing report files the CLI loads."""
    return {"VulnerabilityID": vid, "PkgName": pkg, "InstalledVersion": installed,
            "Severity": sev, "FixedVersion": fixed}


def nf(vid, sev, pkg="pkg", installed="1.0", fixed="1.1"):
    """Normalized shape, what scan() takes after load_trivy."""
    return {"id": vid, "pkg": pkg, "installed": installed, "severity": sev, "fixed": fixed}


def write(tmp, name, data):
    p = Path(tmp) / name
    p.write_text(json.dumps(data))
    return str(p)


class Filtering(unittest.TestCase):
    def test_only_new_findings_count(self):
        pr = [{"id": "CVE-1", "pkg": "a", "installed": "1", "severity": "HIGH", "fixed": "2"},
              {"id": "CVE-2", "pkg": "b", "installed": "1", "severity": "CRITICAL", "fixed": ""}]
        base = [{"id": "CVE-1", "pkg": "a", "installed": "1", "severity": "HIGH", "fixed": "2"}]
        new = security_scan.new_findings(pr, base)
        self.assertEqual([f["id"] for f in new], ["CVE-2"])

    def test_a_version_bump_makes_a_finding_new(self):
        pr = [{"id": "CVE-1", "pkg": "a", "installed": "2", "severity": "HIGH", "fixed": ""}]
        base = [{"id": "CVE-1", "pkg": "a", "installed": "1", "severity": "HIGH", "fixed": ""}]
        self.assertEqual(len(security_scan.new_findings(pr, base)), 1)


class Scoring(unittest.TestCase):
    def test_process_floor(self):
        self.assertEqual(security_scan.process_floor(True, True), 0)
        self.assertEqual(security_scan.process_floor(True, False), 2)
        self.assertEqual(security_scan.process_floor(False, False), 3)

    def test_severity_maps_to_level(self):
        for sev, level in (("CRITICAL", 4), ("HIGH", 3), ("MEDIUM", 2), ("LOW", 1)):
            r = security_scan.scan([nf("C", sev)], [], None, False, False)
            self.assertEqual(r["findings_level"], level, sev)

    def test_review_severity_maps_to_level(self):
        for sev, level in (("critical", 4), ("high", 3), ("medium", 2), ("low", 1)):
            r = security_scan.scan(None, [], [{"severity": sev}], False, True)
            self.assertEqual(r["findings_level"], level, sev)

    def test_a_skipped_check_floors_an_otherwise_clean_pr(self):
        r = security_scan.scan([], [], None, True, False)     # trivy ran, review did not
        self.assertEqual(r["level"], 2)
        self.assertEqual(r["process_level"], 2)

    def test_findings_beat_the_floor(self):
        r = security_scan.scan([nf("C", "CRITICAL")], [], None, False, False)
        self.assertEqual(r["level"], 4)

    def test_both_clean_and_run_is_zero(self):
        r = security_scan.scan([], [], [], True, True)
        self.assertEqual(r["level"], 0)


class Notes(unittest.TestCase):
    def test_single_critical_names_the_package(self):
        r = security_scan.scan([nf("C", "CRITICAL", pkg="django")], [], None, False, True)
        self.assertEqual(r["note"], "1 critical dep (django); fix first.")

    def test_counts_only_the_worst_severity(self):
        findings = [nf("A", "CRITICAL"), nf("B", "LOW"), nf("C", "LOW")]
        r = security_scan.scan(findings, [], None, False, True)
        self.assertEqual(r["note"], "1 critical dep (pkg); fix first.")

    def test_nothing_ran_is_unverified(self):
        r = security_scan.scan(None, [], None, False, False)
        self.assertEqual(r["note"], "Review and trivy not run; unverified.")


class Cli(unittest.TestCase):
    def test_pr_score_prints_the_flags(self):
        with tempfile.TemporaryDirectory() as d:
            pr = write(d, "pr.json", trivy(vuln("CVE-9", "HIGH", pkg="x")))
            base = write(d, "base.json", trivy())
            r = subprocess.run([sys.executable, str(SCRIPT), "--trivy", pr, "--base-trivy", base,
                                "--trivy-ran", "yes", "--review-ran", "no", "--pr-score"],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("--security 3", r.stdout)
            self.assertIn("--security-review no", r.stdout)
            self.assertIn("--security-trivy yes", r.stdout)


if __name__ == "__main__":
    unittest.main()
