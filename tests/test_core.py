"""Offline tests: no API keys, no network. Run: python -m unittest discover -s tests"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from openpyxl import load_workbook

from jobbot.analyzer import JobAnalyzer, _apply_work_location
from jobbot.config import list_profiles, load_config
from jobbot.filters import filter_jobs
from jobbot.location import HomeArea
from jobbot.models import Analysis, Job
from jobbot.notifier import _build_blocks, _mock_jobs
from jobbot.report import format_salary, write_report
from jobbot.sources.linkedin import LinkedInSource
from jobbot.storage import JobStore, norm_company, norm_title, same_company

LONDON = HomeArea({"name": "London", "keywords": ["london"],
                   "places": ["camden", "brent", "sutton"], "max_score_outside": 2})


def _job(uid="1", title="QA Engineer", company="Acme", location="London",
         source="linkedin", **kw) -> Job:
    return Job(source=source, external_id=uid, title=title, company=company,
               description=kw.pop("description", "Mobile app testing role."),
               url=f"https://example.com/{uid}", location=location, **kw)


def _analysis(score=8, mode="hybrid") -> Analysis:
    return Analysis(software_qa=True, mobile_relevance=5, match_score=score,
                    category="manual", employment_type="permanent", work_mode=mode,
                    red_flags=[], verdict="ok")


class HomeAreaTest(unittest.TestCase):
    def test_status(self):
        self.assertEqual(LONDON.status("London, England, United Kingdom"), "home")
        self.assertEqual(LONDON.status("City of London"), "home")
        self.assertEqual(LONDON.status("Camden, UK"), "home")
        self.assertEqual(LONDON.status("Brentwood, Essex"), "other")   # not "brent"
        self.assertEqual(LONDON.status("Manchester"), "other")
        self.assertEqual(LONDON.status("United Kingdom"), "unknown")
        self.assertEqual(LONDON.status("Remote, United Kingdom"), "unknown")
        self.assertEqual(LONDON.status(""), "unknown")

    def test_disabled(self):
        off = HomeArea(None)
        self.assertFalse(off.enabled)
        self.assertEqual(off.status("Manchester"), "unknown")
        self.assertEqual(off.rank("Manchester"), off.rank("London"))


class OfficeRuleTest(unittest.TestCase):
    def test_hybrid_outside_home_is_capped(self):
        job = _job(location="Leeds", work_arrangement="Hybrid")
        job.analysis = _analysis(score=9)
        _apply_work_location(job, LONDON)
        self.assertEqual(job.analysis.match_score, 2)
        self.assertIn("location-mismatch", job.tags)

    def test_remote_outside_home_is_fine(self):
        job = _job(location="Leeds", work_arrangement="Remote")
        job.analysis = _analysis(score=9, mode="remote")
        _apply_work_location(job, LONDON)
        self.assertEqual(job.analysis.match_score, 9)

    def test_no_home_area_no_cap(self):
        job = _job(location="Leeds", work_arrangement="Hybrid")
        job.analysis = _analysis(score=9)
        _apply_work_location(job, HomeArea(None))
        self.assertEqual(job.analysis.match_score, 9)


class DedupTest(unittest.TestCase):
    def test_normalisation(self):
        self.assertEqual(norm_title("Senior QA Engineer - London"), "senior qa engineer")
        self.assertEqual(norm_title("Product Designer (Remote UK)"), "product designer")
        self.assertEqual(norm_company("Careers at Acme Ltd"), "acme")
        self.assertTrue(same_company("examplebank", "examplebanking"))
        self.assertFalse(same_company("abc", "abcdef"))   # too short to prefix-match

    def test_keeps_home_copy_and_skips_seen(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp) / "jobs.db")
            leeds = _job("1", "QA Engineer - Leeds", location="Leeds")
            london = _job("2", "QA Engineer - London", location="London",
                          source="adzuna")
            new, stats = store.split_new([leeds, london], LONDON)
            self.assertEqual([j.uid for j in new], ["adzuna:2"])
            self.assertEqual(stats["dup_in_run"], 1)
            store.record(new)
            again, stats = store.split_new([_job("3", "QA Engineer", location="London")],
                                           LONDON)
            self.assertEqual(again, [])
            self.assertEqual(stats["seen_before"], 1)
            store.close()


class LinkedInSalaryTest(unittest.TestCase):
    def test_forced_currency(self):
        lo, hi, cur = LinkedInSource._parse_salary(["$61344", "$68160"], "GBP")
        self.assertEqual((lo, hi, cur), (61344, 68160, "GBP"))

    def test_symbol_when_not_forced(self):
        self.assertEqual(LinkedInSource._parse_salary(["€50,000"])[2], "EUR")

    def test_drops_non_annual_figures(self):
        self.assertEqual(LinkedInSource._parse_salary(["$6000", "$13000"], "GBP")[:2],
                         (None, None))


class ProfilesTest(unittest.TestCase):
    """The shipped example profiles must load and their prompts must format."""

    def test_examples_load_and_prompts_format(self):
        names = [n for n, _, _ in list_profiles()]
        for name in ("example-qa", "example-designer"):
            self.assertIn(name, names)
            cfg = load_config(profile=name)
            self.assertFalse(cfg.enabled, f"{name} should ship disabled")
            analyzer = JobAnalyzer(cfg, store=None)
            self.assertEqual(analyzer.disabled, "")
            self.assertIn("£", analyzer._prompt)
            self.assertNotIn("{permanent_min_salary", analyzer._prompt)
            self.assertTrue(cfg.queries and cfg.locations, f"{name}: adzuna section")
            self.assertTrue(HomeArea.from_config(cfg).enabled)

    def test_title_gate(self):
        cfg = load_config(profile="example-designer")
        jobs = [_job("1", "Senior Product Designer"),
                _job("2", "Interior Designer"),
                _job("3", "Building Services Engineer")]
        kept, dropped = filter_jobs(jobs, cfg)
        self.assertEqual([j.title for j in kept], ["Senior Product Designer"])
        self.assertEqual(sorted(r for _, r in dropped),
                         ["title_no_match", "title_rejected"])


class OutputTest(unittest.TestCase):
    def test_report_and_digest(self):
        jobs = _mock_jobs()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.xlsx"
            write_report(jobs, path, focus_label="Product fit")
            wb = load_workbook(path)
            self.assertEqual(wb.sheetnames, ["Top (best 10)", "Maybe (4-6)", "Low (0-3)"])
            self.assertIn("Product fit", [c.value for c in wb.worksheets[0][1]])
        text = "\n".join(_build_blocks(jobs, jobs, collected=10, fallback_count=5,
                                       label="Test"))
        self.assertIn("Collected 10", text)
        self.assertIn("Top", text)
        self.assertEqual(format_salary(jobs[0]), "£65,000–£75,000/yr")


if __name__ == "__main__":
    unittest.main()
