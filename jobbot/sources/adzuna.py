"""Adzuna job source (free API key; UK by default, ``adzuna.country`` for others).

API docs: https://developer.adzuna.com/docs/search

Stage-1 (API-side) filtering happens here:
  * location (``where`` + ``distance``)
  * salary floor (``salary_min`` of a search mode)
  * freshness window (``max_days_old`` = config ``fresh_days``)
  * permanent / contract / full_time flags

Rate limiting (free tier) is respected via a polite delay between requests and
exponential back-off on HTTP 429 / 5xx. Skipped (no jobs) when
``adzuna.enabled`` is false or ADZUNA_APP_ID / ADZUNA_APP_KEY aren't set.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Dict, List, Optional

import requests

from ..models import Job
from .base import JobSource

log = logging.getLogger(__name__)

_BASE_URL = "https://api.adzuna.com/v1/api/jobs/{country}/search/{page}"


class AdzunaSource(JobSource):
    name = "adzuna"

    def __init__(self, config) -> None:
        super().__init__(config)
        rl = config.rate_limit
        self._delay = float(rl.get("request_delay_seconds", 2.0))
        self._max_retries = int(rl.get("max_retries", 4))
        self._backoff_base = float(rl.get("backoff_base_seconds", 5.0))
        self._session = requests.Session()
        self._last_request_ts: float = 0.0

    # -- public API ---------------------------------------------------------
    def collect(self) -> List[Job]:
        if not self.config.adzuna_enabled:
            log.info("Adzuna source disabled in config")
            return []
        if not self.config.credentials.present:
            log.warning("ADZUNA_APP_ID / ADZUNA_APP_KEY missing; Adzuna source skipped")
            return []
        return super().collect()

    def search(self, query: str, location: Dict, profile: Dict) -> List[Job]:
        remote = bool(location.get("remote"))
        title_only = self.config.title_only

        paging = self.config.paging
        per_page = int(paging.get("results_per_page", 50))
        max_pages = int(paging.get("max_pages", 3))

        jobs: List[Job] = []
        for page in range(1, max_pages + 1):
            params = self._build_params(query, location, profile, per_page)
            payload = self._request(page, params)
            if payload is None:
                break

            results = payload.get("results", [])
            for raw in results:
                jobs.append(self._to_job(raw, profile, location))

            # Stop early once Adzuna returns a short (final) page.
            if len(results) < per_page:
                break

        log.info(
            "Adzuna: %d results for %s=%r%s where=%r profile=%s",
            len(jobs), "title" if title_only else "what", query,
            " +remote" if remote else "",
            "(all UK)" if remote else location.get("where"), profile.get("name"),
        )
        return jobs

    # -- request plumbing ---------------------------------------------------
    def _build_params(self, query: str, location: Dict, profile: Dict,
                      per_page: int) -> Dict:
        remote = bool(location.get("remote"))
        params: Dict[str, object] = {
            "app_id": self.config.credentials.app_id,
            "app_key": self.config.credentials.app_key,
            "results_per_page": per_page,
            "max_days_old": self.config.fresh_days,
            "sort_by": "date",
            "content-type": "application/json",
        }

        # Keywords. Adzuna has no first-class remote filter, so "remote" goes in
        # as a keyword the ad must contain. With config `title_only: true` the
        # query words must all appear in the job TITLE (Adzuna `title_only`),
        # which cuts body-text noise hard (e.g. "Product Designer" in London:
        # 328 any-text hits vs 35 title hits); "remote" stays a body keyword.
        if self.config.title_only:
            params["title_only"] = query
            if remote:
                params["what"] = "remote"
        else:
            params["what"] = f"{query} remote" if remote else query

        # Location. A remote search spans the whole country: the /gb/ endpoint
        # already scopes it to the UK, and Adzuna does NOT resolve
        # where="United Kingdom" (every such search came back with 0 results),
        # so neither `where` nor `distance` is sent for remote.
        if not remote:
            where = location.get("where")
            if where:
                params["where"] = where
            distance = location.get("distance")
            if distance:
                params["distance"] = distance

        if profile.get("permanent"):
            params["permanent"] = 1
        if profile.get("contract"):
            params["contract"] = 1
        if profile.get("full_time"):
            params["full_time"] = 1

        salary_min = profile.get("salary_min")
        if salary_min:
            params["salary_min"] = int(salary_min)

        return params

    def _throttle(self) -> None:
        """Sleep so consecutive requests are at least ``_delay`` apart."""
        elapsed = time.monotonic() - self._last_request_ts
        if self._last_request_ts and elapsed < self._delay:
            time.sleep(self._delay - elapsed)

    def _request(self, page: int, params: Dict) -> Optional[Dict]:
        url = _BASE_URL.format(country=self.config.country, page=page)

        for attempt in range(self._max_retries + 1):
            self._throttle()
            try:
                resp = self._session.get(url, params=params, timeout=30)
                self._last_request_ts = time.monotonic()
            except requests.RequestException as exc:
                wait = self._backoff_base * (2 ** attempt)
                log.warning("Request error (%s); retry in %.0fs", exc, wait)
                time.sleep(wait)
                continue

            if resp.status_code == 200:
                return resp.json()

            if resp.status_code == 429:
                # Respect Retry-After when present, else exponential back-off.
                retry_after = resp.headers.get("Retry-After")
                wait = float(retry_after) if retry_after else self._backoff_base * (2 ** attempt)
                log.warning("Rate limited (429); backing off %.0fs", wait)
                time.sleep(wait)
                continue

            if 500 <= resp.status_code < 600:
                wait = self._backoff_base * (2 ** attempt)
                log.warning("Server error %d; retry in %.0fs", resp.status_code, wait)
                time.sleep(wait)
                continue

            # 4xx other than 429 won't fix itself — log body and give up.
            log.error("Adzuna error %d: %s", resp.status_code, resp.text[:500])
            return None

        log.error("Giving up on page %d after %d retries", page, self._max_retries)
        return None

    # -- mapping ------------------------------------------------------------
    @staticmethod
    def _parse_created(value: Optional[str]) -> Optional[datetime]:
        if not value:
            return None
        try:
            # Adzuna uses ISO 8601, e.g. "2024-05-01T12:00:00Z".
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            return None

    def _to_job(self, raw: Dict, profile: Dict, location: Dict) -> Job:
        company = (raw.get("company") or {}).get("display_name", "") or ""
        loc = (raw.get("location") or {}).get("display_name", "") or ""

        return Job(
            source=self.name,
            external_id=str(raw.get("id", "")),
            title=raw.get("title", "") or "",
            company=company,
            description=raw.get("description", "") or "",
            url=raw.get("redirect_url", "") or "",
            location=loc,
            salary_min=raw.get("salary_min"),
            salary_max=raw.get("salary_max"),
            salary_is_predicted=str(raw.get("salary_is_predicted", "0")) in ("1", "true", "True"),
            contract_type=raw.get("contract_type"),
            contract_time=raw.get("contract_time"),
            created=self._parse_created(raw.get("created")),
            profile=profile.get("name", ""),
            search_location=location.get("name", ""),
        )
