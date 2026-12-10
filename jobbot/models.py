"""Normalised data model shared by every job source."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional


@dataclass
class Analysis:
    """The AI analyzer's verdict on a single job."""

    software_qa: bool
    mobile_relevance: int          # 0-10
    match_score: int               # 0-10
    category: str                  # manual | manual+growth | lead | not_fit
    employment_type: str           # contract | permanent | unclear
    work_mode: str                 # remote | hybrid | office | unclear
    red_flags: List[str]
    verdict: str                   # one-line rationale
    partial: bool = False          # True when judged on the truncated API text
    analyzed: bool = True          # False when the API call failed (not_analyzed)

    def to_dict(self) -> dict:
        return {
            "software_qa": self.software_qa,
            "mobile_relevance": self.mobile_relevance,
            "match_score": self.match_score,
            "category": self.category,
            "employment_type": self.employment_type,
            "work_mode": self.work_mode,
            "red_flags": self.red_flags,
            "verdict": self.verdict,
            "partial": self.partial,
            "analyzed": self.analyzed,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Analysis":
        return cls(
            software_qa=bool(d.get("software_qa", False)),
            mobile_relevance=int(d.get("mobile_relevance", 0)),
            match_score=int(d.get("match_score", 0)),
            category=str(d.get("category", "not_fit")),
            employment_type=str(d.get("employment_type", "unclear")),
            work_mode=str(d.get("work_mode", "unclear")),
            red_flags=list(d.get("red_flags", [])),
            verdict=str(d.get("verdict", "")),
            partial=bool(d.get("partial", False)),
            analyzed=bool(d.get("analyzed", True)),
        )


@dataclass
class Job:
    """A single vacancy in source-independent form.

    Every :class:`~jobbot.sources.base.JobSource` is responsible for mapping
    its raw API payload onto these fields so the rest of the pipeline
    (filtering, dedup, reporting) never needs to know where a job came from.
    """

    source: str                      # e.g. "adzuna"
    external_id: str                 # id within that source
    title: str
    company: str
    description: str
    url: str

    location: str = ""
    # Salary figures as the SOURCE gave them. None means "not stated".
    salary_min: Optional[float] = None
    salary_max: Optional[float] = None
    salary_is_predicted: bool = False
    salary_currency: str = "GBP"           # GBP / USD / EUR / ...
    salary_unit: str = "year"              # year / day / hour / month / week

    contract_type: Optional[str] = None   # "permanent" / "contract" / None
    contract_time: Optional[str] = None    # "full_time" / "part_time" / None

    created: Optional[datetime] = None     # publication date, None if unknown

    # The search profile that surfaced this job ("permanent" / "contract").
    profile: str = ""
    # The configured location name that surfaced it ("London" / "Remote UK").
    search_location: str = ""

    # --- Structured signals (richer sources like the Apify actor) -----------
    raw_employment_type: str = ""          # source's FULL_TIME / CONTRACTOR / ...
    work_arrangement: str = ""             # AI work arrangement, e.g. "Remote OK"
    office_days: Optional[int] = None      # required days in office (hybrid)
    experience_level: str = ""             # e.g. "2-5", "Senior"
    key_skills: List[str] = field(default_factory=list)
    requirements: str = ""                 # AI requirements summary
    company_size: str = ""                 # e.g. "201-500 employees"
    industry: str = ""                     # e.g. "Software Development"
    # True when ``description`` is already the full posting (no URL fetch needed).
    description_is_full: bool = False

    # --- LinkedIn-specific signals (only the LinkedIn source sets these) -----
    poster_name: str = ""                  # recruiter / poster full name
    poster_profile_url: str = ""           # recruiter's LinkedIn profile URL
    apply_url: str = ""                    # direct apply link (may differ from url)
    apply_type: str = ""                   # EASY_APPLY | EXTERNAL — competition signal
    applications_count: str = ""           # e.g. "Over 200 applicants"
    # LinkedIn resumeKeywords match, 0-100. None for sources that don't score.
    # The % is a fraction of the keyword list, so it's structurally low; the
    # absolute count of matched keywords is the more meaningful relevance signal.
    resume_match_score: Optional[int] = None
    resume_match_count: Optional[int] = None   # len(matchedKeywords)
    # The actor's "keyword - location" combo that surfaced this job, so the funnel
    # can show which searches ate the shared maxItems quota (blind-spot guard).
    search_string: str = ""

    # --- Populated by the Stage-1 filter ------------------------------------
    tags: List[str] = field(default_factory=list)
    # Which report sheet this job belongs to ("top" / "maybe" / "low").
    # Empty until the analyzer assigns it.
    sheet: str = ""
    # The AI analyzer's verdict (None until analysed).
    analysis: Optional["Analysis"] = None

    @property
    def uid(self) -> str:
        """Stable, source-qualified identity used for SQLite de-duplication."""
        return f"{self.source}:{self.external_id}"

    def best_salary(self) -> Optional[float]:
        """Most representative known annual salary, or None if unknown."""
        if self.salary_max is not None:
            return self.salary_max
        return self.salary_min

    def salary_known(self) -> bool:
        """A salary counts as "known" only if stated and not Adzuna-predicted."""
        return self.best_salary() is not None and not self.salary_is_predicted
