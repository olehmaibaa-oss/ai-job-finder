"""XLSX report generation (openpyxl).

One workbook, overwritten every run, with three sheets routed by the AI
analyzer's ``match_score``:

    1. "Top (best 10)" — every 7-10 job, topped up with the next best to 10
    2. "Maybe (4-6)"   — worth a look (also where un-analysable jobs land)
    3. "Low (0-3)"     — weak fits

Main columns: Title | Company | Source | Location | Salary / Rate | Score |
<focus> | Category | Work | Verdict | Red flags | Tags | URL, plus LinkedIn
extras (recruiter, apply link). Within each sheet, rows are sorted by score
then the focus score, descending.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import List

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .models import Job

log = logging.getLogger(__name__)

# Report sheet identifiers (the analyzer routes jobs to these).
SHEET_TOP = "top"
SHEET_MAYBE = "maybe"
SHEET_LOW = "low"

# (sheet id, display title) in workbook order.
_SHEET_ORDER = [
    (SHEET_TOP, "Top (best 10)"),
    (SHEET_MAYBE, "Maybe (4-6)"),
    (SHEET_LOW, "Low (0-3)"),
]

# "Top" always shows the best jobs even when none clear the 7+ bar: any 7-10
# job, topped up with the next-highest-scored jobs until it holds this many.
_TOP_TARGET = 10

_HEADERS = [
    "Title", "Company", "Source", "Location", "Salary / Rate", "Score", "Mobile",
    "Category", "Work", "Office d", "Exp", "Verdict", "Red flags", "Desc",
    "Company size", "Industry", "Tags", "URL",
    # LinkedIn-only signals (blank for other sources):
    "Match %", "Apply", "Recruiter", "Recruiter URL", "Apply URL",
]

_HEADER_FILL = PatternFill("solid", fgColor="2F5496")
_HEADER_FONT = Font(bold=True, color="FFFFFF")
_BETTING_FILL = PatternFill("solid", fgColor="FCE4D6")
_GROWTH_FILL = PatternFill("solid", fgColor="E2EFDA")
_NOT_ANALYZED_FILL = PatternFill("solid", fgColor="F2F2F2")

_CURRENCY_SYMBOL = {"GBP": "£", "USD": "$", "EUR": "€"}
_UNIT_SUFFIX = {
    "year": "/yr", "annum": "/yr", "day": "/day", "hour": "/hr",
    "month": "/mo", "week": "/wk",
}


def format_salary(job: Job) -> str:
    """The job's salary, shown ONLY in the unit the source provided.

    We never synthesise a per-day rate by dividing an annual salary. The unit
    (year / day / hour) comes straight from the source — so a "/day" figure only
    appears when the source itself reported a day rate.
    """
    lo, hi = job.salary_min, job.salary_max
    if lo is None and hi is None:
        return "not stated"
    predicted = " (predicted)" if job.salary_is_predicted else ""
    cur = _CURRENCY_SYMBOL.get((job.salary_currency or "GBP").upper())
    sym = cur or f"{(job.salary_currency or '').upper()} "
    unit = _UNIT_SUFFIX.get((job.salary_unit or "year").lower(), "/yr")
    if lo is not None and hi is not None and lo != hi:
        return f"{sym}{lo:,.0f}–{sym}{hi:,.0f}{unit}{predicted}"
    base = hi if hi is not None else lo
    return f"{sym}{base:,.0f}{unit}{predicted}"


def _desc_source(job: Job) -> str:
    a = job.analysis
    if a is None or not a.analyzed:
        return "n/a"
    return "partial" if a.partial else "full"


def _sort_key(job: Job):
    a = job.analysis
    score = a.match_score if a else -1
    mobile = a.mobile_relevance if a else -1
    # Highest score first, then most mobile, then title for stability.
    return (-score, -mobile, job.title.lower())


def _row(job: Job) -> List[str]:
    a = job.analysis
    if a is not None and a.analyzed:
        score = str(a.match_score)
        mobile = str(a.mobile_relevance)
        category = a.category
        verdict = a.verdict
        red_flags = "; ".join(a.red_flags)
    else:
        score = "n/a"
        mobile = ""
        category = "not_analyzed"
        verdict = "(analysis unavailable)"
        red_flags = ""
    return [
        job.title,
        job.company,
        job.source,
        job.location,
        format_salary(job),
        score,
        mobile,
        category,
        job.work_arrangement,
        "" if job.office_days is None else str(job.office_days),
        job.experience_level,
        verdict,
        red_flags,
        _desc_source(job),
        job.company_size,
        job.industry,
        ", ".join(job.tags),
        job.url,
        "" if job.resume_match_score is None else str(job.resume_match_score),
        job.apply_type,
        job.poster_name,
        job.poster_profile_url,
        job.apply_url,
    ]


def _write_sheet(ws, jobs: List[Job], headers: List[str] = _HEADERS) -> None:
    ws.append(headers)
    for col, _ in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(vertical="center")
    ws.freeze_panes = "A2"

    for job in sorted(jobs, key=_sort_key):
        ws.append(_row(job))
        row_idx = ws.max_row
        if job.analysis is not None and not job.analysis.analyzed:
            fill = _NOT_ANALYZED_FILL
        elif "betting-warning" in job.tags:
            fill = _BETTING_FILL
        elif "growth" in job.tags:
            fill = _GROWTH_FILL
        else:
            fill = None
        if fill:
            for col in range(1, len(headers) + 1):
                ws.cell(row=row_idx, column=col).fill = fill

    _autosize(ws)


def _autosize(ws) -> None:
    widths = {
        1: 38, 2: 22, 3: 12, 4: 16, 5: 18, 6: 6, 7: 7, 8: 13, 9: 12, 10: 8,
        11: 8, 12: 46, 13: 40, 14: 8, 15: 16, 16: 18, 17: 22, 18: 40,
        19: 7, 20: 11, 21: 20, 22: 40, 23: 40,
    }
    for col, width in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = width


def _bucket(jobs: List[Job]) -> dict:
    """Route jobs to Top / Maybe / Low with a best-available Top.

    Top = every 7-10 job, then topped up with the next-highest-scored jobs until
    it holds ``_TOP_TARGET`` (so it's never empty when good-enough jobs exist).
    A job promoted into Top is not repeated in Maybe/Low. Un-analysed jobs have
    no score and always go to Maybe.
    """
    analyzed = [j for j in jobs if j.analysis and j.analysis.analyzed]
    not_analyzed = [j for j in jobs if not (j.analysis and j.analysis.analyzed)]
    analyzed.sort(key=lambda j: j.analysis.match_score, reverse=True)

    top = [j for j in analyzed if j.analysis.match_score >= 7]
    rest = [j for j in analyzed if j.analysis.match_score < 7]
    need = max(0, _TOP_TARGET - len(top))
    top += rest[:need]              # best-available top-up (rest is sorted desc)
    rest = rest[need:]

    return {
        SHEET_TOP: top,
        SHEET_MAYBE: [j for j in rest if j.analysis.match_score >= 4] + not_analyzed,
        SHEET_LOW: [j for j in rest if j.analysis.match_score < 4],
    }


def write_report(jobs: List[Job], report_path: Path, focus_label: str = "Focus") -> None:
    """Write the three-sheet workbook (Top / Maybe / Low), overwriting any
    existing file. Jobs flow into the sheets by score. ``focus_label`` names the
    analyzer's 0-10 focus column for this profile (``report.focus_column``,
    e.g. "Mobile" for QA, "Product fit" for design)."""
    by_sheet = _bucket(jobs)
    headers = [focus_label if h == "Mobile" else h for h in _HEADERS]

    wb = Workbook()
    wb.remove(wb.active)  # drop the default empty sheet

    for sheet_id, title in _SHEET_ORDER:
        ws = wb.create_sheet(title=title)
        _write_sheet(ws, by_sheet.get(sheet_id, []), headers)

    report_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(report_path))

    counts = ", ".join(
        f"{title}={len(by_sheet.get(sid, []))}" for sid, title in _SHEET_ORDER
    )
    log.info("Report written: %s (%s)", report_path, counts)
