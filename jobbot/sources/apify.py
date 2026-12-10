"""Apify 'fantastic-jobs/career-site-job-listing-api' source — company career sites.

Jobs straight from company career pages (dozens of ATS: Greenhouse, Lever,
Workable, Teamtailor, ...), AI-enriched by the actor. One actor run per bot run
for all ``apify.keywords`` (OR-ed), filtered API-side by location and date
(today - ``fresh_days``), then mapped onto our :class:`Job`. Optional
``apify.countries`` drops jobs outside those countries.

Field names were verified against the live API (not the CSV export): keys are
flat, but ``locations`` is an array of ``{address: {addressLocality}}`` objects,
``employment_type`` is an array, and salary carries an explicit
``ai_salary_unit_text`` (YEAR / DAY / HOUR) so we never have to guess a unit.

The actor is invoked via ``run-sync-get-dataset-items`` — it starts the run,
waits for it to finish, and returns the dataset items in one call.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional

import requests

from ..models import Job
from .base import JobSource

log = logging.getLogger(__name__)

_ACTOR = "fantastic-jobs~career-site-job-listing-api"
_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _tz(name: str):
    """ZoneInfo for ``name`` (config ``timezone``), UTC when unknown."""
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 — bad name or tzdata missing
        log.warning("Unknown timezone %r; using UTC", name)
        return timezone.utc


_UNIT_MAP = {
    "YEAR": "year", "ANNUM": "year", "MONTH": "month", "WEEK": "week",
    "DAY": "day", "HOUR": "hour",
}


def run_sync_dataset(session, actor: str, token: str, payload: dict,
                     run_timeout: float) -> List[dict]:
    """POST to an actor's ``run-sync-get-dataset-items`` and return the dataset.

    Shared plumbing for both Apify-backed sources (the career-site ATS actor and
    the LinkedIn actor): starts the run, waits, returns the items in one call.
    Retries 429/5xx up to 3× with exponential back-off; a 4xx (bad input) or a
    non-list body returns ``[]``. Kept deliberately un-wrapped — ``collect_jobs``
    already isolates each source, so a hard network error surfaces there.
    """
    url = f"https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items"
    for attempt in range(3):
        resp = session.post(
            url,
            params={"token": token, "timeout": int(run_timeout)},
            json=payload,
            timeout=run_timeout + 30,
        )
        if resp.status_code < 300:
            data = resp.json()
            return data if isinstance(data, list) else []
        if resp.status_code == 429 or resp.status_code >= 500:
            wait = 5.0 * (2 ** attempt)
            log.warning("Apify %s %d; retry in %.0fs", actor, resp.status_code, wait)
            time.sleep(wait)
            continue
        # 4xx (bad input etc.) won't fix itself.
        log.error("Apify %s error %d: %s", actor, resp.status_code, resp.text[:400])
        return []
    return []


class ApifySource(JobSource):
    name = "apify"

    def __init__(self, config) -> None:
        super().__init__(config)
        a = config.apify
        self.enabled = bool(a.get("enabled", False))
        self.token = os.getenv("APIFY_API_TOKEN", "").strip()
        self.keywords = list(a.get("keywords", []) or [])
        self.locations = list(a.get("locations", []) or [])
        self.max_items = max(10, int(a.get("max_items", 100)))  # actor floor is 10
        self.description_type = a.get("description_type", "text")
        self.include_company = bool(a.get("include_company_details", True))
        self.run_timeout = float(a.get("run_timeout_seconds", 300))
        # Keep only jobs in these countries (names as in the actor's
        # countries_derived, or ISO codes as in addressCountry). Empty = no filter.
        # Legacy ``uk_only: true`` = United Kingdom.
        countries = a.get("countries")
        if countries is None and a.get("uk_only"):
            countries = ["United Kingdom", "GB", "UK"]
        self.countries = {str(c).strip().lower() for c in (countries or []) if str(c).strip()}
        self.tz = _tz(config.timezone)
        # ATS is billed per job, so its window must not overlap between runs or
        # the same job is paid for again. apify.fresh_days overrides the global
        # window; apify.run_days (e.g. [tue, fri]) limits runs to those weekdays
        # (in the profile's ``timezone``) and sizes each window to the gap since
        # the previous run day.
        self.fresh_days = int(a.get("fresh_days", config.fresh_days))
        self.run_days = [str(d).strip().lower()[:3] for d in a.get("run_days", []) or []]
        bad = [d for d in self.run_days if d not in _DAYS]
        if bad:
            log.warning("apify.run_days has unknown days %s (use mon..sun); ignored", bad)
            self.run_days = [d for d in self.run_days if d in _DAYS]
        # Manual runs can force ATS on any day: JOBBOT_IGNORE_RUN_DAYS=1.
        self.ignore_run_days = os.getenv("JOBBOT_IGNORE_RUN_DAYS", "") in ("1", "true", "yes")
        self._session = requests.Session()

    # -- iteration ----------------------------------------------------------
    def collect(self) -> List[Job]:
        if not self.enabled:
            log.info("Apify source disabled in config")
            return []
        if not self.token:
            log.warning("APIFY_API_TOKEN missing; Apify source skipped")
            return []
        if not self.keywords:
            log.warning("apify.keywords is empty; nothing to search")
            return []
        today = self._today()
        if self.run_days and not self.ignore_run_days and _DAYS[today.weekday()] not in self.run_days:
            log.info("Apify (ATS): not a run day (%s; runs on %s) — skipped",
                     _DAYS[today.weekday()], ", ".join(self.run_days))
            return []
        log.info("Apify (ATS): window %d day(s), posted after %s, max %d jobs",
                 self._window_days(today), self._date_after(), self.max_items)

        # ONE actor run for all keywords — titleSearch ORs the terms, so this
        # returns the same set as one run per keyword at a fraction of the cost.
        items = self._run(self.keywords, self._date_after())
        kept = [it for it in items if self._in_countries(it)]
        dropped = len(items) - len(kept)
        if dropped:
            log.info("Apify: dropped %d jobs outside %s", dropped, sorted(self.countries))
        jobs = [self._to_job(it) for it in kept]
        log.info("Apify: %d jobs for %d keywords", len(jobs), len(self.keywords))
        return jobs

    def search(self, query: str, location: Dict, profile: Dict) -> List[Job]:
        """Single-keyword search (satisfies the base interface)."""
        items = self._run([query], self._date_after())
        return [self._to_job(it) for it in items if self._in_countries(it)]

    # -- actor plumbing -----------------------------------------------------
    def _today(self) -> date:
        return datetime.now(self.tz).date()

    def _window_days(self, today: date) -> int:
        """Days back to search: the gap since the previous run day when run_days
        is set (Tue after Fri = 4, Fri after Tue = 3), else apify.fresh_days."""
        if not self.run_days or self.ignore_run_days:
            return self.fresh_days
        idx = [_DAYS.index(d) for d in self.run_days]
        wd = today.weekday()
        gaps = [(wd - i) % 7 or 7 for i in idx if i != wd] or [7]
        return min(gaps)

    def _date_after(self) -> str:
        today = self._today()
        return (today - timedelta(days=self._window_days(today))).strftime("%Y-%m-%d")

    def _in_countries(self, it: dict) -> bool:
        if not self.countries:
            return True
        derived = {str(c).strip().lower() for c in (it.get("countries_derived") or [])}
        if derived & self.countries:
            return True
        locs = it.get("locations") or []
        if locs and isinstance(locs[0], dict):
            country = str((locs[0].get("address") or {}).get("addressCountry") or "")
            return country.strip().lower() in self.countries
        return False

    def _run(self, keywords: List[str], date_after: str) -> List[dict]:
        payload = {
            "titleSearch": keywords,
            "locationSearch": self.locations,
            "datePostedAfter": date_after,
            "limit": self.max_items,
            "descriptionType": self.description_type,
            "includeCompanyDetails": self.include_company,
        }
        return run_sync_dataset(
            self._session, _ACTOR, self.token, payload, self.run_timeout
        )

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
    def _first(value, default=""):
        if isinstance(value, list):
            return value[0] if value else default
        return value if value not in (None, "") else default

    def _to_job(self, it: dict) -> Job:
        # location: locations[0].address.addressLocality, fallback cities_derived[0]
        location = ""
        locs = it.get("locations") or []
        if locs and isinstance(locs[0], dict):
            location = (locs[0].get("address") or {}).get("addressLocality") or ""
        if not location:
            location = self._first(it.get("cities_derived"), "")

        unit = _UNIT_MAP.get(str(it.get("ai_salary_unit_text") or "YEAR").upper(), "year")
        raw_emp = self._first(it.get("employment_type") or it.get("ai_employment_type"), "")
        office_days = it.get("ai_work_arrangement_office_days")

        return Job(
            source=it.get("source") or self.name,          # ATS name (teamtailor, greenhouse, ...)
            external_id=str(it.get("id", "")),
            title=it.get("title", "") or "",
            company=it.get("organization", "") or "",
            description=it.get("description_text", "") or "",
            url=it.get("url", "") or "",
            location=location,
            salary_min=it.get("ai_salary_min_value"),
            salary_max=it.get("ai_salary_max_value"),
            salary_is_predicted=False,
            salary_currency=(it.get("ai_salary_currency") or "GBP"),
            salary_unit=unit,
            created=self._parse_date(it.get("date_posted")),
            search_location=" / ".join(self.locations),
            raw_employment_type=str(raw_emp or ""),
            work_arrangement=str(it.get("ai_work_arrangement") or ""),
            office_days=int(office_days) if isinstance(office_days, (int, float)) else None,
            experience_level=str(it.get("ai_experience_level") or ""),
            key_skills=[str(s) for s in (it.get("ai_key_skills") or [])][:25],
            requirements=str(it.get("ai_requirements_summary") or ""),
            company_size=str(it.get("linkedin_org_size") or it.get("org_linkedin_size") or ""),
            industry=str(it.get("linkedin_org_industry") or it.get("org_linkedin_industry") or ""),
            description_is_full=True,                       # actor returns the full text
        )
