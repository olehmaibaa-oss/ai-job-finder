"""Stage-1 title gate + tagging.

Stage-1 filtering is deliberately light — the AI analyzer (``analyzer.py``) is
the main filter. Here we only:

  TITLE GATE (hard)  the title must contain one of ``keywords.title_keep``
                     (e.g. "qa", "test" / "designer", "ux") AND none of
                     ``keywords.title_reject`` (e.g. "developer", "junior")
                     -> else dropped outright, before any paid API call.

  TAGS (never drop)  computed from the text and attached to the job so they show
                     up as a column in the report next to the analyzer's score:
    mobile            a ``keywords.mobile`` word in the title or first 200 chars
    salary-unknown    no stated salary figure
    salary-predicted  figure is Adzuna-predicted, not employer-stated
    mixed-web-mobile  a ``keywords.web`` word anywhere in the text
    growth            a ``keywords.growth`` phrase (path to lead, etc.)
    betting-warning   a ``keywords.betting`` word (gambling companies)

Employment type (contract/permanent), work mode (office/hybrid/remote), money
floors and how well the role fits are ALL decided by the analyzer from the full
description text — not here. Stale postings are still dropped as a safety net
(the sources already filter by date).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from .models import Job

log = logging.getLogger(__name__)


@dataclass
class FilterDecision:
    keep: bool
    reason: str = ""   # populated when keep is False


def _contains_any(text: str, keywords: List[str], whole_word: bool = False) -> bool:
    """Substring match by default. ``whole_word`` (config ``keywords.whole_word``)
    matches each keyword only as whole word(s) — needed when short keywords would
    hit inside other words ("ui" in "building", "ux" in "luxury")."""
    if not whole_word:
        return any(kw.lower() in text for kw in keywords)
    return any(
        re.search(rf"(?<![a-z0-9]){re.escape(kw.lower())}(?![a-z0-9])", text)
        for kw in keywords
    )


def _is_fresh(created: Optional[datetime], fresh_days: int) -> bool:
    """True when ``created`` is within the freshness window."""
    if created is None:
        return True  # unknown date is not treated as stale
    now = datetime.now(timezone.utc)
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return (now - created).days <= fresh_days


class JobFilter:
    """Applies the Stage-1 title gate and computes tags."""

    def __init__(self, config) -> None:
        kw = config.keywords
        self.title_keep = kw.get("title_keep", [])
        self.title_reject = kw.get("title_reject", [])
        self.mobile = kw.get("mobile", kw.get("must_have_mobile", []))
        self.web = kw.get("web", [])
        self.growth = kw.get("growth", [])
        self.betting = kw.get("betting", [])
        self.whole_word = bool(kw.get("whole_word", False))
        self.fresh_days = config.fresh_days

    def classify(self, job: Job) -> FilterDecision:
        """Apply the title gate; mutate ``job.tags`` when kept."""
        title = job.title.lower()
        text = f"{job.title}\n{job.description}".lower()

        # --- Title gate (hard) ---------------------------------------------
        # Recruiting-agency posts (LinkedIn's excludeRecruitingAgencies dynamic
        # filter flagged them) are billed and carried this far only so they show
        # in the funnel's billed breakdown — drop them before analysis.
        if "agency" in job.tags:
            return FilterDecision(False, "agency")
        ww = self.whole_word
        if self.title_keep and not _contains_any(title, self.title_keep, ww):
            return FilterDecision(False, "title_no_match")
        if _contains_any(title, self.title_reject, ww):
            return FilterDecision(False, "title_rejected")

        # Stale safety net (the sources already filter by date).
        if job.created is not None and not _is_fresh(job.created, self.fresh_days):
            return FilterDecision(False, "stale")

        # --- Tags (informational; never cause a drop) ----------------------
        # Mobile signal: scan only the title + first 200 chars of the body, so
        # incidental words deep in the description don't produce false positives.
        #
        # NOTE: employment type (contract/permanent) and work mode
        # (office/hybrid/remote) are deliberately NOT decided here. Adzuna's
        # contract_type field is unreliable (it mislabels permanent roles with
        # an LTI / "base salary range" as contract), and remote/hybrid is buried
        # in the description. The analyzer judges both from the full text; only
        # text-stable tags are set here.
        mobile_text = f"{job.title}\n{job.description[:200]}".lower()

        tags: List[str] = []
        if _contains_any(mobile_text, self.mobile, ww):
            tags.append("mobile")
        if _contains_any(text, self.web, ww):
            tags.append("mixed-web-mobile")
        if job.best_salary() is None:
            tags.append("salary-unknown")
        elif job.salary_is_predicted:
            tags.append("salary-predicted")
        if _contains_any(text, self.growth, ww):
            tags.append("growth")
        if _contains_any(text, self.betting, ww):
            tags.append("betting-warning")

        job.tags = tags
        return FilterDecision(True)


def filter_jobs(jobs: List[Job], config) -> Tuple[List[Job], List[Tuple[Job, str]]]:
    """Run every job through the title gate.

    Returns ``(kept, dropped)`` where ``dropped`` is a list of ``(job, reason)``
    so callers can both count drops by reason and eyeball which titles were cut.
    """
    jf = JobFilter(config)
    kept: List[Job] = []
    dropped: List[Tuple[Job, str]] = []

    for job in jobs:
        decision = jf.classify(job)
        if decision.keep:
            kept.append(job)
        else:
            dropped.append((job, decision.reason))

    log.info("Stage-1 title gate: kept %d / %d", len(kept), len(jobs))
    if dropped:
        counts: Dict[str, int] = {}
        for _, reason in dropped:
            counts[reason] = counts.get(reason, 0) + 1
        breakdown = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        log.info("Dropped breakdown: %s", breakdown)
    return kept, dropped
