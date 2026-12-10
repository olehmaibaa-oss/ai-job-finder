"""SQLite-backed de-duplication.

The store remembers every job UID it has ever seen. A run reports only jobs
whose UID is new, then records them so the next run won't repeat them.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from .location import HomeArea
from .models import Job

log = logging.getLogger(__name__)

# Fields a lower-priority duplicate may carry that the kept primary copy lacks.
# Used to graft LinkedIn-only signals (recruiter contact, resume-match score)
# onto the richer ATS copy instead of discarding them with the duplicate.
_MERGE_FIELDS = (
    "poster_name", "poster_profile_url", "apply_url", "apply_type",
    "applications_count", "resume_match_score", "resume_match_count",
)


# --- Fuzzy identity for cross-source / cross-city de-dup ----------------------
# The same vacancy arrives with cosmetic differences: "Trading212" vs
# "Trading 212", "Careers at Acme" vs "Acme", "Example Banking Group" vs
# "Example Bank", "Senior Product Designer - London" vs "... - Manchester", or
# the same role re-posted for 3 cities. Each copy used to be analysed (and sent)
# separately, often with different scores. We now key on a normalised title +
# company and keep ONE copy per role, preferring the home area, then remote.
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
# Place words stripped from a trailing title tail ("Designer - Manchester").
# Only used to compare titles; add your own cities if you search elsewhere.
_PLACES = (
    "london", "manchester", "bristol", "leeds", "birmingham", "edinburgh",
    "glasgow", "cardiff", "belfast", "liverpool", "newcastle", "sheffield",
    "nottingham", "cambridge", "oxford", "brighton", "reading", "dublin",
    "amsterdam", "berlin", "munich", "paris", "madrid", "barcelona", "lisbon",
    "warsaw", "prague", "new york", "san francisco", "toronto",
    "remote", "hybrid", "uk", "united kingdom", "england", "scotland", "wales",
    "ireland", "europe", "emea",
)
_PLACE_ALT = "|".join(re.escape(p) for p in _PLACES)
# A trailing " - London" / " – Remote UK" / " | Manchester" / "(London / Dublin)".
_TITLE_PLACE_TAIL = re.compile(
    rf"\s*(?:[-–—|,]\s*|\()(?:[^-–—|,()]*\b(?:{_PLACE_ALT})\b[^-–—|,()]*)\)?\s*$", re.I
)
_COMPANY_PREFIXES = ("careers at ",)
_COMPANY_SUFFIXES = {
    "ltd", "limited", "plc", "inc", "llc", "llp", "group", "uk", "europe", "emea",
    "holdings", "holding", "company", "co", "corp", "corporation", "gmbh", "ag",
    "sa", "bv", "the",
}


def _norm_text(value: str) -> str:
    text = (value or "").lower().replace("&", " and ")
    return _NON_ALNUM.sub(" ", text).strip()


def norm_title(title: str) -> str:
    """Lower-cased title without punctuation or a trailing location tail."""
    t = (title or "").strip()
    for _ in range(3):                      # "X - London - Hybrid" etc.
        stripped = _TITLE_PLACE_TAIL.sub("", t)
        if stripped == t:
            break
        t = stripped
    return _norm_text(t)


def norm_company(company: str) -> str:
    """Compact company name: no punctuation, prefixes or legal suffixes."""
    c = (company or "").strip().lower()
    for pre in _COMPANY_PREFIXES:
        if c.startswith(pre):
            c = c[len(pre):]
    words = _norm_text(c).split()
    while len(words) > 1 and words[-1] in _COMPANY_SUFFIXES:
        words.pop()
    return "".join(words)


def same_company(a: str, b: str) -> bool:
    """Equal compact names, or one is a prefix of the other ("examplebank" /
    "examplebanking"), with a minimum length so short names don't over-match."""
    if not a or not b:
        return a == b
    if a == b:
        return True
    short, long_ = sorted((a, b), key=len)
    return len(short) >= 5 and long_.startswith(short)


def _merge_supplemental(primary: Job, dup: Job) -> None:
    """Copy supplemental fields from ``dup`` into ``primary`` where ``primary``
    hasn't got them. Only fills blanks — never overwrites the primary's own data."""
    for f in _MERGE_FIELDS:
        cur = getattr(primary, f)
        if (cur in (None, "")) and getattr(dup, f) not in (None, ""):
            setattr(primary, f, getattr(dup, f))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS seen_jobs (
    uid          TEXT PRIMARY KEY,
    source       TEXT NOT NULL,
    external_id  TEXT NOT NULL,
    title        TEXT,
    company      TEXT,
    url          TEXT,
    sheet        TEXT,
    tags         TEXT,
    loc_key      TEXT,            -- normalised city, part of the dedup key
    first_seen   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_analysis (
    uid          TEXT PRIMARY KEY,
    result       TEXT NOT NULL,   -- JSON-encoded Analysis
    version      TEXT,            -- analyzer prompt/schema version (cache key)
    analyzed_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notified_jobs (
    uid      TEXT PRIMARY KEY,    -- jobs already pushed to Telegram
    sent_at  TEXT NOT NULL
);

-- One row per (recruiting-agency company, run) so companyExclude can grow itself:
-- a company seen as an agency in 2+ DISTINCT runs is auto-excluded (free, pre-fetch).
CREATE TABLE IF NOT EXISTS agency_sightings (
    company  TEXT NOT NULL,
    run_id   TEXT NOT NULL,
    seen_at  TEXT NOT NULL,
    PRIMARY KEY (company, run_id)
);
"""


class JobStore:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        # Migrate older DBs that predate added columns.
        for table, col in (("job_analysis", "version"), ("seen_jobs", "loc_key")):
            try:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
            except sqlite3.OperationalError:
                pass  # column already exists
        self.conn.commit()

    @staticmethod
    def _norm_city(location: str) -> str:
        """Normalised city for de-dup — the first part of the location string.

        "London, England, United Kingdom" -> "london"; "Dundee" -> "dundee".
        Keeps same-city duplicates (across sources) merging, while two different
        cities of the same role stay distinct so location variants aren't lost.
        """
        first = (location or "").split(",")[0]
        return first.strip().lower()

    def _key(self, title: str, company: str, location: str) -> tuple:
        """Normalised (title, company, city) key for content de-duplication."""
        return (
            (title or "").strip().lower(),
            (company or "").strip().lower(),
            self._norm_city(location),
        )

    def is_new(self, uid: str) -> bool:
        cur = self.conn.execute("SELECT 1 FROM seen_jobs WHERE uid = ?", (uid,))
        return cur.fetchone() is None

    def is_key_seen(self, title: str, company: str, location: str) -> bool:
        """True if a job with the same (title, company, city) was already stored."""
        t, c, loc = self._key(title, company, location)
        cur = self.conn.execute(
            "SELECT 1 FROM seen_jobs "
            "WHERE LOWER(TRIM(title)) = ? AND LOWER(TRIM(company)) = ? "
            "AND COALESCE(loc_key, '') = ?",
            (t, c, loc),
        )
        return cur.fetchone() is not None

    def _seen_index(self) -> Dict[str, List[Tuple[str, str]]]:
        """norm_title -> [(norm_company, loc_key)] for every job ever stored."""
        index: Dict[str, List[Tuple[str, str]]] = {}
        cur = self.conn.execute("SELECT title, company, loc_key FROM seen_jobs")
        for row in cur.fetchall():
            index.setdefault(norm_title(row["title"]), []).append(
                (norm_company(row["company"]), row["loc_key"] or "")
            )
        return index

    def split_new(self, jobs: List[Job],
                  home: Optional[HomeArea] = None) -> Tuple[List[Job], Dict[str, int]]:
        """Return ``(new_jobs, stats)``.

        De-duplicates by UID *and* by a fuzzy (title, company) identity — see
        :func:`norm_title` / :func:`same_company` — within this run and against
        the store. The same role posted for several cities or by several sources
        becomes ONE job. The copy kept is the one inside the profile's home area
        if any, else a country-wide/unknown one (often remote), else another
        city; ties go to the full-description copy, then to source priority
        (registry order). Fields only a dropped copy carries (recruiter contact,
        resume match) are grafted onto the kept one.

        Against the store, a role already seen is skipped — unless every earlier
        copy was outside the home area and this one is inside it, so a local
        re-post isn't hidden behind an earlier, location-capped regional copy.

        ``stats`` splits the drops into ``dup_in_run`` (same job twice this run)
        and ``seen_before`` (already in the store from a previous run).
        """
        home = home or HomeArea(None)
        stats = {"dup_in_run": 0, "seen_before": 0}

        # 1. Group this run's jobs into roles.
        groups: List[List[Job]] = []
        group_company: List[str] = []
        by_title: Dict[str, List[int]] = {}
        by_uid: Dict[str, int] = {}
        for job in jobs:
            t, c = norm_title(job.title), norm_company(job.company)
            gi = by_uid.get(job.uid)
            if gi is None:
                gi = next((i for i in by_title.get(t, [])
                           if same_company(group_company[i], c)), None)
            if gi is None:
                gi = len(groups)
                groups.append([])
                group_company.append(c)
                by_title.setdefault(t, []).append(gi)
            groups[gi].append(job)
            by_uid.setdefault(job.uid, gi)

        # 2. Pick one copy per role; check it against history.
        seen = self._seen_index()
        new_jobs: List[Job] = []
        for group in groups:
            order = {id(j): i for i, j in enumerate(group)}
            primary = min(group, key=lambda j: (home.rank(j.location),
                                                not j.description_is_full,
                                                order[id(j)]))
            for dup in group:
                if dup is not primary:
                    _merge_supplemental(primary, dup)
            stats["dup_in_run"] += len(group) - 1

            if not self.is_new(primary.uid):
                stats["seen_before"] += 1
                continue
            t, c = norm_title(primary.title), norm_company(primary.company)
            prior = [loc for pc, loc in seen.get(t, []) if same_company(pc, c)]
            if prior and not (home.rank(primary.location) == 0
                              and all(home.rank(loc) == 2 for loc in prior)):
                stats["seen_before"] += 1
                continue
            new_jobs.append(primary)

        log.info("De-dup: %d new of %d candidates (dup_in_run=%d, seen_before=%d)",
                 len(new_jobs), len(jobs), stats["dup_in_run"], stats["seen_before"])
        return new_jobs, stats

    def record(self, jobs: List[Job]) -> None:
        """Persist jobs as seen. Safe to call with already-seen UIDs."""
        ts = datetime.now(timezone.utc).isoformat()
        rows = [
            (
                job.uid, job.source, job.external_id, job.title, job.company,
                job.url, job.sheet, ",".join(job.tags),
                self._norm_city(job.location), ts,
            )
            for job in jobs
        ]
        self.conn.executemany(
            "INSERT OR IGNORE INTO seen_jobs "
            "(uid, source, external_id, title, company, url, sheet, tags, loc_key, first_seen) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        self.conn.commit()

    # -- analysis cache -----------------------------------------------------
    def get_analysis(self, uid: str, version: str = "") -> Optional[dict]:
        """Return a cached analysis dict for ``uid``, or None.

        When ``version`` is given, a cached entry is only reused if it was
        produced by the same analyzer prompt/schema version — so editing the
        prompt automatically invalidates stale verdicts (no manual DB reset).
        """
        cur = self.conn.execute(
            "SELECT result, version FROM job_analysis WHERE uid = ?", (uid,)
        )
        row = cur.fetchone()
        if row is None:
            return None
        if version and (row["version"] or "") != version:
            return None  # stale — produced by a different prompt version
        try:
            return json.loads(row["result"])
        except (ValueError, TypeError):
            return None

    def save_analysis(self, uid: str, result: dict, version: str = "") -> None:
        """Cache an analysis dict for ``uid`` (overwrites any prior entry)."""
        ts = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "INSERT OR REPLACE INTO job_analysis (uid, result, version, analyzed_at) "
            "VALUES (?, ?, ?, ?)",
            (uid, json.dumps(result), version, ts),
        )
        self.conn.commit()

    # -- Telegram delivery ledger -------------------------------------------
    def filter_unsent(self, jobs: List[Job]) -> List[Job]:
        """Return only jobs whose UID has not yet been pushed to Telegram.

        Most ``reported`` jobs are already new this run, but jobs that failed
        analysis (``not_analyzed``) are deliberately not recorded in
        ``seen_jobs`` and so get re-collected and re-reported on later runs.
        This ledger stops them being notified about more than once.
        """
        unsent: List[Job] = []
        for job in jobs:
            cur = self.conn.execute(
                "SELECT 1 FROM notified_jobs WHERE uid = ?", (job.uid,)
            )
            if cur.fetchone() is None:
                unsent.append(job)
        return unsent

    def mark_sent(self, jobs: List[Job]) -> None:
        """Record jobs as delivered. Safe to call with already-sent UIDs."""
        ts = datetime.now(timezone.utc).isoformat()
        self.conn.executemany(
            "INSERT OR IGNORE INTO notified_jobs (uid, sent_at) VALUES (?, ?)",
            [(job.uid, ts) for job in jobs],
        )
        self.conn.commit()

    # -- self-growing agency exclude list -----------------------------------
    def record_agency_sightings(self, companies: Iterable[str], run_id: str) -> None:
        """Log this run's recruiting-agency company names (one row per company/run).

        The (company, run_id) primary key means a company seen many times in one
        run still counts as a single run — we track *distinct runs*, not volume.
        """
        ts = datetime.now(timezone.utc).isoformat()
        rows = [(c.strip(), run_id, ts) for c in companies if c and c.strip()]
        if not rows:
            return
        self.conn.executemany(
            "INSERT OR IGNORE INTO agency_sightings (company, run_id, seen_at) "
            "VALUES (?, ?, ?)", rows,
        )
        self.conn.commit()

    def agency_autoexcludes(self, min_runs: int = 2) -> List[str]:
        """Companies flagged as an agency in at least ``min_runs`` distinct runs."""
        cur = self.conn.execute(
            "SELECT company FROM agency_sightings GROUP BY company "
            "HAVING COUNT(DISTINCT run_id) >= ? ORDER BY company", (min_runs,),
        )
        return [r["company"] for r in cur.fetchall()]

    def close(self) -> None:
        self.conn.close()
