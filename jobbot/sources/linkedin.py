"""Apify 'cheap_scraper/linkedin-job-scraper' source — public LinkedIn jobs.

Scrapes public LinkedIn job pages (no cookies / no account) via the same Apify
``run-sync-get-dataset-items`` plumbing as the career-site actor (see
:func:`jobbot.sources.apify.run_sync_dataset`). Pay-per-result on Apify; on the
FREE tier that is $0.0007/result + $0.005/run, billed per job actually scraped
(``maxItems`` caps it, minimum 150 is an input floor, not a billing floor).

Cost hygiene relies on the actor's filter split (verified against its README):

- **Universal filters** — ``jobTitleExclude`` / ``companyExclude`` /
  ``subLocationExclude`` — drop jobs BEFORE fetch, so excluded jobs are never
  billed. This is where we shed junk cheaply, mirroring our Stage-1 title gate.
- **Native LinkedIn facets** — ``jobType`` / ``experienceLevel`` / ``workType``
  / ``publishedAt`` — narrow the search itself, also free.
- **Dynamic filters** — ``excludeRecruitingAgencies`` & co. — are fetched AND
  billed, then only flagged ``dynamicFilterMatch: false``. We set
  ``excludeRecruitingAgencies`` and drop those flagged rows in mapping so they
  don't reach the analyzer/report (they're paid for regardless).

``resumeKeywords`` add no cost and return ``keywordMatchScorePercentage`` (0-100)
per job — carried onto :class:`Job` as ``resume_match_score`` for a cheap
pre-Claude filter (threshold configured separately once we see the distribution).
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone
from typing import Dict, List, Optional

import requests

from ..models import Job
from .apify import run_sync_dataset
from .base import JobSource

log = logging.getLogger(__name__)

_ACTOR = "cheap_scraper~linkedin-job-scraper"
# Actor floor for pay-per-result billing; the input schema rejects anything less.
_MIN_ITEMS = 150
_MONEY_RE = re.compile(r"[\d][\d,]*\.?\d*")
_CURRENCY = [("£", "GBP"), ("$", "USD"), ("€", "EUR")]
# The actor formats EVERY salary with "$", whatever the posting's real currency
# (e.g. a UK bank's £61,344-£68,160 role came back as ["$61344", "$68160"]).
# Without a fix the analyzer saw "$50,000" and either flagged it as "salary in
# USD" or converted it and called it below the minimum. So when your searches
# are in one country, set ``linkedin.salary_currency`` (e.g. GBP, EUR) and every
# LinkedIn figure is read in that currency.
#
# Figures under ``linkedin.min_annual_salary`` (default 15000) aren't plausible
# ANNUAL salaries: they're hourly/daily rates or one-off bonuses (e.g. a
# "$6,000-$13,000" relocation bonus showed up as "/yr"). They are dropped instead
# of reported as a fake yearly salary; the analyzer still reads any real rate
# from the description.
_MIN_ANNUAL = 15000


class LinkedInSource(JobSource):
    name = "linkedin"

    def __init__(self, config) -> None:
        super().__init__(config)
        li = config.linkedin
        self.enabled = bool(li.get("enabled", False))
        self.token = os.getenv("APIFY_API_TOKEN", "").strip()
        self.keywords = list(li.get("keyword", []) or [])
        self.locations = list(li.get("locations", []) or [])
        self.salary_currency = str(li.get("salary_currency", "") or "").strip().upper()
        self.min_annual = float(li.get("min_annual_salary", _MIN_ANNUAL))
        self.published_at = li.get("published_at", "r86400")
        self.job_type = list(li.get("job_type", ["full-time", "contract"]))
        self.experience_level = list(li.get("experience_level", ["mid-senior", "associate"]))
        self.work_type = list(li.get("work_type", ["remote", "hybrid", "on-site"]))
        self.job_title_exclude = list(li.get("job_title_exclude", []))
        self.company_exclude = list(li.get("company_exclude", []))
        self.exclude_agencies = bool(li.get("exclude_recruiting_agencies", True))
        self.unique_only = bool(li.get("save_only_unique_items", True))
        self.max_items = max(_MIN_ITEMS, int(li.get("max_items", _MIN_ITEMS)))
        self.resume_keywords = list(li.get("resume_keywords", []))
        self.run_timeout = float(li.get("run_timeout_seconds", 300))

    # -- iteration ----------------------------------------------------------
    def collect(self) -> List[Job]:
        if not self.enabled:
            log.info("LinkedIn source disabled in config")
            return []
        if not self.token:
            log.warning("APIFY_API_TOKEN missing; LinkedIn source skipped")
            return []
        if not self.keywords:
            log.warning("linkedin.keyword is empty; nothing to search")
            return []

        items = run_sync_dataset(
            requests.Session(), _ACTOR, self.token, self._payload(), self.run_timeout
        )
        jobs = [j for it in items if (j := self._to_job(it)) is not None]
        agency = sum(1 for j in jobs if "agency" in j.tags)
        log.info("LinkedIn: %d jobs (billed) for %d keywords; %d tagged agency "
                 "(dropped at title gate)", len(jobs), len(self.keywords), agency)
        return jobs

    def search(self, query: str, location: Dict, profile: Dict) -> List[Job]:
        """Single-keyword search (satisfies the base interface)."""
        items = run_sync_dataset(
            requests.Session(), _ACTOR, self.token,
            {**self._payload(), "keyword": [query]}, self.run_timeout,
        )
        return [j for it in items if (j := self._to_job(it)) is not None]

    # -- actor plumbing -----------------------------------------------------
    def _payload(self) -> dict:
        return {
            "keyword": self.keywords,
            "locations": self.locations,
            "publishedAt": self.published_at,
            "jobType": self.job_type,
            "experienceLevel": self.experience_level,
            "workType": self.work_type,
            "jobTitleExclude": self.job_title_exclude,     # Universal — free pre-fetch
            "companyExclude": self.company_exclude,        # Universal — free pre-fetch
            "excludeRecruitingAgencies": self.exclude_agencies,  # Dynamic — billed+flagged
            "saveOnlyUniqueItems": self.unique_only,
            "maxItems": self.max_items,
            "resumeKeywords": self.resume_keywords,        # no extra cost; adds match score
        }

    # -- mapping ------------------------------------------------------------
    @staticmethod
    def _parse_date(value: Optional[str]) -> Optional[datetime]:
        if not value:
            return None
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _parse_salary(info, currency: str = "", min_annual: float = _MIN_ANNUAL) -> tuple:
        """Best-effort (min, max, currency) from LinkedIn's ``salaryInfo`` list.

        ``salaryInfo`` is a list of formatted strings like ``["$55000", "$70000"]``
        (empty when not stated). We only surface figures the source actually gave;
        the analyzer still judges money from the description text. The actor's "$"
        is unreliable, so a configured ``currency`` (linkedin.salary_currency)
        always wins over the symbol.
        """
        fallback = currency or "USD"
        if not isinstance(info, list) or not info:
            return None, None, fallback
        blob = " ".join(str(x) for x in info)
        cur = currency or next((c for sym, c in _CURRENCY if sym in blob), "USD")
        nums = [float(m.replace(",", "")) for m in _MONEY_RE.findall(blob)]
        if not nums or max(nums) < min_annual:      # rates/bonuses, not a salary
            return None, None, cur
        nums = [n for n in nums if n >= min_annual]
        return min(nums), (max(nums) if len(nums) > 1 else None), cur

    def _to_job(self, it: dict) -> Optional[Job]:
        # Dynamic filters (e.g. excludeRecruitingAgencies) still return — and bill —
        # the job, only flagged dynamicFilterMatch:false. We keep it (so it's
        # counted in the funnel's billed searchString breakdown) but tag it so the
        # Stage-1 gate drops it before analysis. Nothing paid-for is invisible.
        agency = it.get("dynamicFilterMatch") is False

        lo, hi, currency = self._parse_salary(it.get("salaryInfo"),
                                              self.salary_currency, self.min_annual)
        exp = it.get("experienceLevel")
        if isinstance(exp, list):
            exp = ", ".join(str(x) for x in exp)
        score = it.get("keywordMatchScorePercentage")
        matched = it.get("matchedKeywords")
        match_count = len(matched) if isinstance(matched, list) else None

        return Job(
            source=self.name,
            external_id=str(it.get("jobId", "")),
            title=it.get("jobTitle", "") or "",
            company=it.get("companyName", "") or "",
            description=it.get("jobDescription", "") or "",
            url=it.get("jobUrl", "") or "",
            location=it.get("location", "") or "",
            salary_min=lo,
            salary_max=hi,
            salary_currency=currency,
            salary_unit="year",
            created=self._parse_date(it.get("publishedAt")),
            search_location=" / ".join(self.locations),
            raw_employment_type=str(it.get("contractType") or ""),
            experience_level=str(exp or ""),
            description_is_full=True,                       # actor returns full text
            poster_name=str(it.get("posterFullName") or ""),
            poster_profile_url=str(it.get("posterProfileUrl") or ""),
            apply_url=str(it.get("applyUrl") or ""),
            apply_type=str(it.get("applyType") or ""),
            applications_count=str(it.get("applicationsCount") or ""),
            resume_match_score=int(score) if isinstance(score, (int, float)) else None,
            resume_match_count=match_count,
            search_string=str(it.get("searchString") or ""),
            tags=["agency"] if agency else [],
        )
