"""AI job analyzer — the main filter.

For every job that survives the Stage-1 title gate, this module:

  1. Pulls the full posting from the job URL (Adzuna only returns a truncated
     description). If the page can't be fetched, it falls back to the truncated
     API text and marks the analysis ``partial``.
  2. Scores the job with Claude (``analyzer.model``, ``claude-haiku-5-5`` by
     default) against the candidate profile in the profile's prompt file,
     returning strict JSON (structured outputs).
  3. Caches the verdict in SQLite keyed by job uid, so re-runs don't re-pay for
     the same posting.

Errors from the Anthropic API are retried with backoff by the SDK itself
(``max_retries``); if a call still fails the job is kept but marked
``not_analyzed`` (no score) rather than dropped.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from typing import Dict, List, Optional

import requests

try:  # the SDK is optional at import time so the rest of the app still loads
    import anthropic
except ImportError:  # pragma: no cover
    anthropic = None  # type: ignore

from .location import HomeArea
from .models import Analysis, Job
from .report import SHEET_LOW, SHEET_MAYBE, SHEET_TOP, format_salary

log = logging.getLogger(__name__)

# --- Candidate profile -------------------------------------------------------
# The system prompt is per PROFILE: ``analyzer.prompt_file`` in the profile's
# config.yaml (e.g. profiles/<name>/prompt.md). Money thresholds from the config
# are interpolated into it with str.format, so the file uses {permanent_min_salary:,}
# style placeholders and must double any literal brace ({{ }}).
_DEFAULT_CATEGORIES = ["manual", "manual+growth", "lead", "not_fit"]

def _build_schema(gate_key: str, focus_key: str, categories: List[str]) -> Dict:
    """Strict JSON schema for one verdict.

    ``gate_key`` is the boolean "is this the right KIND of role" field (QA:
    ``software_qa``), ``focus_key`` the 0-10 focus score (QA: ``mobile_relevance``).
    Both are named per profile so the model sees meaningful field names; the code
    maps them back onto ``Analysis.software_qa`` / ``Analysis.mobile_relevance``.
    """
    return {
        "type": "object",
        "properties": {
            gate_key: {"type": "boolean"},
            focus_key: {"type": "integer"},
            "match_score": {"type": "integer"},
            "category": {"type": "string", "enum": list(categories)},
            "employment_type": {
                "type": "string",
                "enum": ["permanent", "fixed-term", "contract", "unclear"],
            },
            "work_mode": {
                "type": "string",
                "enum": ["remote", "hybrid", "office", "unclear"],
            },
            "red_flags": {"type": "array", "items": {"type": "string"}},
            "verdict": {"type": "string"},
        },
        "required": [
            gate_key, focus_key, "match_score", "category",
            "employment_type", "work_mode", "red_flags", "verdict",
        ],
        "additionalProperties": False,
    }

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}


# An explicit per-day FIGURE in the source text (a number attached to "day").
_DAY_RATE_IN_TEXT = re.compile(
    r"£?\s?\d[\d,]*(?:\.\d+)?\s*(?:per\s*day|/\s*day|a\s*day|per\s*diem)", re.I
)
# A red flag that talks about a day rate at all.
_DAY_RATE_IN_FLAG = re.compile(r"/\s*day|per\s*day|day\s*rate|daily\s*rate|per\s*diem", re.I)


def _sanitize(result: "Analysis", source_text: str) -> "Analysis":
    """Deterministic guard against fabricated day rates.

    The prompt forbids inventing a day rate, but the model still does it
    occasionally (e.g. dividing an annual salary by 260). When the input has no
    explicit "£X/day" figure we enforce the rule in code: a role can't be a
    day-rate contract, and no red flag may mention a day rate.
    """
    if _DAY_RATE_IN_TEXT.search(source_text or ""):
        return result  # a real day rate is present — leave the verdict alone
    if result.employment_type == "contract":
        result.employment_type = "unclear"
    result.red_flags = [
        f for f in result.red_flags if not _DAY_RATE_IN_FLAG.search(f)
    ]
    return result


# --- Office-location rule (deterministic, in code — not the LLM) -------------
# Hybrid / on-site is only acceptable if the office is inside the profile's
# ``home_area`` (see jobbot/location.py).


def _norm_mode(value: str) -> str:
    """Normalise a work-arrangement string to remote/hybrid/office/unclear."""
    s = (value or "").strip().lower()
    if not s or s in ("nan", "unknown", "n/a", "none"):
        return "unclear"
    if "remote" in s:
        return "remote"
    if "hybrid" in s:
        return "hybrid"
    if "on-site" in s or "onsite" in s or "office" in s:
        return "office"
    return "unclear"


def _apply_work_location(job: "Job", home: Optional[HomeArea] = None) -> None:
    """Resolve the effective work mode and apply the home-area office rule.

    - Remote -> always fine (office location irrelevant).
    - Hybrid / on-site (only when ``home_area`` is configured):
        * office inside the home area -> fine.
        * office somewhere else -> "location-mismatch", score capped at
          ``home_area.max_score_outside``, red flag naming the city.
        * office unknown (e.g. Adzuna 'nan') -> "location-unclear", no hard
          penalty.
    The work mode comes from the source's AI field when present, otherwise from
    the analyzer's own work_mode (so Adzuna jobs, which carry no arrangement,
    still get one). All of this is deterministic code, not the LLM.
    """
    a = job.analysis
    if a is None or not a.analyzed:
        return

    mode = _norm_mode(job.work_arrangement)
    if mode == "unclear":
        mode = a.work_mode if a.work_mode in ("remote", "hybrid", "office") else "unclear"
        # Fill the display for sources that gave no arrangement (Adzuna nan).
        if not (job.work_arrangement or "").strip() and mode != "unclear":
            job.work_arrangement = f"{mode.capitalize()} (AI)"

    if mode == "office":
        job.tags = [*job.tags, "office-only"]
    elif mode in ("remote", "hybrid"):
        job.tags = [*job.tags, mode]

    if mode in ("hybrid", "office") and home is not None and home.enabled:
        status = home.status(job.location)
        if status == "other":
            city = job.location or "elsewhere"
            job.tags = [*job.tags, "location-mismatch"]
            a.red_flags = [*a.red_flags,
                           f"hybrid/on-site office in {city}, outside {home.name}"]
            a.match_score = min(a.match_score, home.max_score_outside)
        elif status == "unknown":
            job.tags = [*job.tags, "location-unclear"]


def _clamp(value: int, lo: int = 0, hi: int = 10) -> int:
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return lo


def _strip_html(html: str) -> str:
    text = _TAG_RE.sub(" ", html)
    text = (
        text.replace("&nbsp;", " ").replace("&amp;", "&")
        .replace("&lt;", "<").replace("&gt;", ">").replace("&#39;", "'")
    )
    return _WS_RE.sub(" ", text).strip()


class JobAnalyzer:
    def __init__(self, config, store) -> None:
        a = config.analyzer
        self.store = store
        self.model = a.get("model", "claude-haiku-5-5")
        self.max_tokens = int(a.get("max_tokens", 1024))
        # Optional sampling temperature (0 = most repeatable scores). Newer
        # models reject the parameter, so it is only sent when configured.
        temp = a.get("temperature")
        self.temperature = None if temp is None else float(temp)
        self.fetch_full = bool(a.get("fetch_full_description", True))
        self.fetch_timeout = float(a.get("fetch_timeout_seconds", 15))

        # Field names + categories are per profile (defaults = the QA profile).
        fields = a.get("fields", {}) or {}
        self.gate_key = str(fields.get("role_gate", "software_qa"))
        self.focus_key = str(fields.get("focus", "mobile_relevance"))
        cats = [str(c) for c in a.get("categories", _DEFAULT_CATEGORIES)]
        if "not_fit" not in cats:
            cats.append("not_fit")
        self.schema = _build_schema(self.gate_key, self.focus_key, cats)

        # Prompt comes from the profile folder. No prompt (or analyzer.enabled:
        # false) = analysis deliberately OFF, which is not a failure: see
        # ``self.disabled``.
        self.disabled = ""
        self._prompt = ""
        prompt_path = config.prompt_path
        if not bool(a.get("enabled", True)):
            self.disabled = "analyzer.enabled is false"
        elif prompt_path is None or not prompt_path.exists():
            self.disabled = f"no prompt file ({prompt_path or 'analyzer.prompt_file unset'})"
        else:
            template = prompt_path.read_text(encoding="utf-8").strip()
            self._prompt = template.format(
                permanent_min_salary=int(a.get("permanent_min_salary", 50000)),
                preferred_min_salary=int(a.get("preferred_min_salary",
                                               a.get("permanent_min_salary", 50000))),
                contract_min_day_rate=int(a.get("contract_min_day_rate", 300)),
                office_only_min_salary=int(a.get("office_only_min_salary", 70000)),
            )
        # Cache key: any change to the prompt, schema, or model invalidates
        # previously-cached verdicts automatically (no manual DB reset).
        digest = hashlib.sha256(
            (self._prompt + json.dumps(self.schema) + self.model).encode("utf-8")
        ).hexdigest()
        self.cache_version = digest[:12]

        self.client = None
        max_retries = int(a.get("api_max_retries", 5))
        if self.disabled:
            log.info("Analyzer OFF for profile %s: %s — jobs are reported unscored",
                     config.name or "?", self.disabled)
        elif anthropic is None:
            log.warning("anthropic SDK not installed; jobs will be 'not_analyzed'")
        elif not os.getenv("ANTHROPIC_API_KEY"):
            log.warning(
                "ANTHROPIC_API_KEY missing; jobs will be 'not_analyzed'. "
                "Add it to your .env to enable AI scoring."
            )
        else:
            self.client = anthropic.Anthropic(max_retries=max_retries)
        self._session = requests.Session()

    # -- description fetch --------------------------------------------------
    def _fetch_full_description(self, job: Job) -> Optional[str]:
        if not (self.fetch_full and job.url):
            return None
        try:
            resp = self._session.get(
                job.url, headers=_HTTP_HEADERS, timeout=self.fetch_timeout,
                allow_redirects=True,
            )
        except requests.RequestException as exc:
            log.debug("Full-description fetch failed for %s: %s", job.uid, exc)
            return None
        if resp.status_code != 200:
            log.debug("Full-description fetch %d for %s", resp.status_code, job.uid)
            return None
        text = _strip_html(resp.text)
        # Too short means we hit a redirect stub / consent wall, not the posting.
        if len(text) < 400:
            return None
        return text[:12000]  # keep the prompt bounded

    # -- the LLM call -------------------------------------------------------
    def _build_user_message(self, job: Job, body: str) -> str:
        # Salary is shown exactly as the source gave it (unit included). Where a
        # richer source provides structured signals (work arrangement, office
        # days, experience, skills) we pass them so the analyzer uses them
        # directly instead of guessing from the raw description.
        emp_hint = job.raw_employment_type or job.contract_type or "none"
        office = job.office_days if job.office_days is not None else "n/a"
        skills = ", ".join(job.key_skills) if job.key_skills else "none"
        return (
            f"TITLE: {job.title}\n"
            f"COMPANY: {job.company}\n"
            f"LOCATION: {job.location or job.search_location}\n"
            f"SALARY (as stated by source): {format_salary(job)}\n"
            f"WORK ARRANGEMENT (source AI; authoritative for work_mode): "
            f"{job.work_arrangement or 'unknown'}\n"
            f"OFFICE DAYS PER WEEK: {office}\n"
            f"EXPERIENCE LEVEL (source AI): {job.experience_level or 'unknown'}\n"
            f"SOURCE EMPLOYMENT TYPE (hint: FULL_TIME/PART_TIME = work hours, not "
            f"contract; CONTRACTOR=contract; TEMPORARY/FTC=fixed-term): {emp_hint}\n"
            f"KEY SKILLS (source AI): {skills}\n"
            f"REQUIREMENTS SUMMARY (source AI): {job.requirements or 'none'}\n"
            f"STAGE-1 TAGS: {', '.join(job.tags) or 'none'}\n\n"
            f"JOB DESCRIPTION:\n{body}"
        )

    def _call_api(self, job: Job, body: str) -> Optional[dict]:
        extra = {} if self.temperature is None else {"temperature": self.temperature}
        resp = self.client.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            system=self._prompt,
            messages=[{"role": "user", "content": self._build_user_message(job, body)}],
            output_config={"format": {"type": "json_schema", "schema": self.schema}},
            **extra,
        )
        if resp.stop_reason == "refusal":
            log.warning("Analyzer refused for %s", job.uid)
            return None
        text = next((b.text for b in resp.content if b.type == "text"), None)
        if not text:
            return None
        return json.loads(text)

    def analyze_one(self, job: Job) -> Analysis:
        # 1. Cache hit? (only reused if the prompt version still matches)
        cached = self.store.get_analysis(job.uid, self.cache_version)
        if cached is not None:
            return Analysis.from_dict(cached)

        # 2. No client -> can't analyse.
        if self.client is None:
            return _not_analyzed()

        # 3. Get the description. Rich sources (Apify) already give the full
        #    text; only fetch the URL for sources with a truncated description.
        if job.description_is_full:
            partial = False
            body = (job.description or "")[:12000]
        else:
            full = self._fetch_full_description(job)
            partial = full is None
            body = (full or job.description or "")[:12000]
        try:
            data = self._call_api(job, body)
        except Exception as exc:  # noqa: BLE001 — never let one job kill the run
            log.warning("Analyzer API error for %s (%s): %s",
                        job.uid, type(exc).__name__, exc)
            return _not_analyzed()
        if data is None:
            return _not_analyzed()

        result = Analysis(
            software_qa=bool(data.get(self.gate_key, False)),
            mobile_relevance=_clamp(data.get(self.focus_key, 0)),
            match_score=_clamp(data.get("match_score", 0)),
            category=str(data.get("category", "not_fit")),
            employment_type=str(data.get("employment_type", "unclear")),
            work_mode=str(data.get("work_mode", "unclear")),
            red_flags=[str(x) for x in data.get("red_flags", [])],
            verdict=str(data.get("verdict", "")).strip(),
            partial=partial,
            analyzed=True,
        )
        # 4. Strip any fabricated day rate before caching (the input is the text
        #    the model actually saw plus the annual salary figure).
        result = _sanitize(result, f"{body}\n{format_salary(job)}")
        # 5. Cache successful analyses only (so a failed run retries next time).
        self.store.save_analysis(job.uid, result.to_dict(), self.cache_version)
        return result


def _not_analyzed() -> Analysis:
    return Analysis(
        software_qa=True,            # keep it in the report; the user reviews it
        mobile_relevance=0,
        match_score=0,
        category="not_fit",
        employment_type="unclear",
        work_mode="unclear",
        red_flags=[],
        verdict="",
        partial=True,
        analyzed=False,
    )


def _resume_filtered(count: int) -> Analysis:
    """Verdict for a LinkedIn job with too few matched resume keywords.

    Marked ``analyzed`` (so it's recorded and won't re-run) but capped to Low —
    the point is to spend zero Anthropic tokens on a weak keyword match. We gate
    on the absolute match COUNT, not the %: the % is a fraction of the whole
    keyword list, so it's structurally low regardless of relevance.
    """
    return Analysis(
        software_qa=True, mobile_relevance=0, match_score=0, category="not_fit",
        employment_type="unclear", work_mode="unclear", red_flags=[],
        verdict=f"only {count} resume-keyword match(es) — not sent to analyzer",
        partial=True, analyzed=True,
    )


def _route(job: Job) -> str:
    """Pick the report sheet from the analysis."""
    a = job.analysis
    if a is None or not a.analyzed:
        return SHEET_MAYBE          # unknown score -> middle bucket
    if a.match_score >= 7:
        return SHEET_TOP
    if a.match_score >= 4:
        return SHEET_MAYBE
    return SHEET_LOW


def analyze_jobs(jobs: List[Job], config, store):
    """Analyse every job and return ``(reported, stats)``.

    Roles failing the role gate (``software_qa`` / ``analyzer.fields.role_gate``
    = false) are dropped entirely. ``location-mismatch`` roles (hybrid/on-site
    outside the home area) are kept but score-capped, so they fall to the Low
    sheet, tagged so the reason is visible. ``stats`` feeds the funnel.
    """
    analyzer = JobAnalyzer(config, store)
    home = HomeArea.from_config(config)
    reported: List[Job] = []
    stats = {
        "analyzed": 0, "cached": 0, "not_analyzed": 0,
        "software_qa_false": 0, "location_mismatch": 0, "location_unclear": 0,
        "resume_prefiltered": 0,
        # Non-empty when analysis is OFF by config (no prompt / disabled): the
        # caller then records + marks these jobs sent, since retrying an
        # intentionally-off analyzer would only re-send the same jobs daily.
        "disabled": analyzer.disabled,
    }
    # Cheap pre-filter for scored sources (LinkedIn): fewer than this many matched
    # resume keywords -> skip the paid Claude call. None disables it (gather the
    # count distribution in the FUNNEL first, then pick a floor — 2 is the plan).
    resume_min = config.linkedin.get("resume_match_min_keywords")

    for job in jobs:
        # LinkedIn jobs carry a matched-keyword count; drop the weak ones before
        # spending Anthropic tokens. Other sources have no count and are unaffected.
        if (resume_min is not None and job.resume_match_count is not None
                and job.resume_match_count < resume_min):
            job.analysis = _resume_filtered(job.resume_match_count)
            job.tags = [*job.tags, "resume-prefiltered"]
            job.sheet = SHEET_LOW
            stats["resume_prefiltered"] += 1
            reported.append(job)
            continue

        had_cache = store.get_analysis(job.uid, analyzer.cache_version) is not None
        analysis = analyzer.analyze_one(job)
        job.analysis = analysis

        if not analysis.analyzed:
            stats["not_analyzed"] += 1
            job.tags = [*job.tags, "not_analyzed"]
        elif had_cache:
            stats["cached"] += 1
        else:
            stats["analyzed"] += 1

        # software_qa == false -> drop entirely.
        if analysis.analyzed and not analysis.software_qa:
            stats["software_qa_false"] += 1
            continue

        # Employment-type tag, then the deterministic home-area office rule
        # (may add a location tag / red flag and cap the score -> Low).
        if analysis.analyzed:
            et = analysis.employment_type
            job.tags = [*job.tags, "type-unclear" if et == "unclear" else et]
            _apply_work_location(job, home)

        if "location-mismatch" in job.tags:
            stats["location_mismatch"] += 1
        if "location-unclear" in job.tags:
            stats["location_unclear"] += 1

        job.sheet = _route(job)
        reported.append(job)

    log.info(
        "Analyzer: reported=%d (analyzed=%d cached=%d not_analyzed=%d) | "
        "dropped role-gate=false=%d, location-mismatch=%d (kept, ranked low)",
        len(reported), stats["analyzed"], stats["cached"], stats["not_analyzed"],
        stats["software_qa_false"], stats["location_mismatch"],
    )
    return reported, stats
