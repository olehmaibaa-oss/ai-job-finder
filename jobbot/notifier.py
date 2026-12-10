"""Telegram digest delivery.

After a run, this posts a short summary plus the new Top / Maybe jobs to a
Telegram chat and attaches the xlsx workbook (the full table). Delivery is
**best-effort**: any failure is logged and swallowed so it never fails the
pipeline — the report and the dedup store have already been written by then.

Only jobs not previously pushed are sent (tracked in ``notified_jobs`` via
``JobStore``), and a job is marked sent only after the text digest is delivered,
so a transient Telegram outage retries on the next run.

Credentials come from the environment: ``TELEGRAM_BOT_TOKEN`` and a chat-id
variable (``TELEGRAM_CHAT_ID`` by default, or the one named by
``telegram.chat_id_env``; several ids may be comma-separated). On/off and
formatting knobs live in ``config.yaml`` under ``telegram``.
"""

from __future__ import annotations

import html
import logging
import os
import tempfile
from pathlib import Path
from typing import List, Optional, Tuple

import requests

from .models import Analysis, Job
from .report import format_salary

log = logging.getLogger(__name__)

_API = "https://api.telegram.org/bot{token}/{method}"
_MAX_LEN = 4096          # Telegram hard limit per text message
_CAPTION_LEN = 1024      # Telegram caption limit
_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _score(job: Job) -> int:
    """Match score for sorting; un-analysed jobs sort last."""
    a = job.analysis
    return a.match_score if (a and a.analyzed) else -1


def _fmt_job(job: Job) -> str:
    """One Telegram-HTML block for a single job (title links to the posting)."""
    a = job.analysis
    score = f"{a.match_score}/10" if (a and a.analyzed) else "n/a"
    title = html.escape(job.title or "—")
    company = html.escape(job.company or "—")
    work = html.escape(job.work_arrangement or "—")
    salary = html.escape(format_salary(job))
    url = (job.url or "").strip()
    head = (
        f'<a href="{html.escape(url, quote=True)}">{title}</a>' if url
        else f"<b>{title}</b>"
    )
    block = f"{head}\n{company} · score {score} · {work} · {salary}"
    # LinkedIn jobs carry the recruiter who posted — surface a direct line to
    # message them. Kept to one extra line so the block stays phone-readable.
    poster_url = (job.poster_profile_url or "").strip()
    if poster_url:
        name = html.escape(job.poster_name or "recruiter profile")
        block += f'\n👤 <a href="{html.escape(poster_url, quote=True)}">{name}</a>'
    return block


def _classify(jobs: List[Job]) -> Tuple[List[Job], List[Job], List[Job]]:
    """Split into (top ≥7, maybe 4-6, not_analyzed), each sorted by score.

    Low (0-3) jobs are intentionally omitted from the text digest — they still
    travel in the attached xlsx.
    """
    top, maybe, na = [], [], []
    for j in jobs:
        a = j.analysis
        if not (a and a.analyzed):
            na.append(j)
        elif a.match_score >= 7:
            top.append(j)
        elif a.match_score >= 4:
            maybe.append(j)
    top.sort(key=_score, reverse=True)
    maybe.sort(key=_score, reverse=True)
    return top, maybe, na


def _build_blocks(
    reported: List[Job], unsent: List[Job], collected: int, fallback_count: int,
    label: str = "",
) -> List[str]:
    """Assemble the digest as a list of self-contained blocks (joined later)."""
    top, maybe, na = _classify(unsent)

    fallback = False
    if not top:
        # No strong matches — show the best-available few by score so the digest
        # is never empty when there are jobs worth a glance.
        scored = sorted(
            [j for j in unsent if j.analysis and j.analysis.analyzed],
            key=_score, reverse=True,
        )
        top = scored[:fallback_count]
        fallback = True
        top_ids = {j.uid for j in top}
        maybe = [j for j in maybe if j.uid not in top_ids]

    title = f"Job digest · {html.escape(label)}" if label else "Job digest"
    summary = (
        f"🔎 <b>{title}</b>\n"
        f"Collected {collected} → {len(reported)} in the report "
        f"(Top: {len(top)}, Maybe: {len(maybe)})"
    )
    if len(unsent) != len(reported):
        summary += f"\nNew to send: {len(unsent)} (the rest were sent before)"
    blocks = [summary]

    if not unsent:
        blocks.append("No new jobs this run.")
        return blocks

    if top:
        blocks.append(
            f"⭐️ <b>Top</b> (nothing scored 7+, best {len(top)} shown)"
            if fallback else "⭐️ <b>Top</b>"
        )
        blocks.extend(_fmt_job(j) for j in top)
    if maybe:
        blocks.append("🟡 <b>Maybe</b>")
        blocks.extend(_fmt_job(j) for j in maybe)
    if na:
        blocks.append("⚪️ <b>Not analysed</b>")
        blocks.extend(_fmt_job(j) for j in na)
    return blocks


def _chunk(blocks: List[str], limit: int = _MAX_LEN) -> List[str]:
    """Pack blocks into messages ≤ ``limit`` chars, never splitting a block
    unless a single block is itself larger than the limit."""
    messages: List[str] = []
    cur = ""
    for block in blocks:
        sep = "\n\n" if cur else ""
        if len(cur) + len(sep) + len(block) <= limit:
            cur += sep + block
            continue
        if cur:
            messages.append(cur)
            cur = ""
        # A lone block bigger than the limit must be hard-split.
        while len(block) > limit:
            messages.append(block[:limit])
            block = block[limit:]
        cur = block
    if cur:
        messages.append(cur)
    return messages


class TelegramNotifier:
    def __init__(self, config) -> None:
        t = config.telegram
        self.enabled = bool(t.get("enabled", True))
        self.attach_document = bool(t.get("send_document", True))
        self.fallback_count = int(t.get("top_fallback_count", 5))
        self.timeout = float(t.get("timeout_seconds", 30))
        self.label = config.label
        self.token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        # Per-profile chat: name the env var holding this profile's chat id
        # (default TELEGRAM_CHAT_ID = the shared chat).
        # One or more chat ids, comma-separated (e.g. "111,222" = send to both).
        self.chat_env = str(t.get("chat_id_env", "TELEGRAM_CHAT_ID"))
        self.chat_id = os.getenv(self.chat_env, "").strip()
        self.chat_ids = [c.strip() for c in self.chat_id.split(",") if c.strip()]
        self._session = requests.Session()

    def ready(self) -> bool:
        if not self.enabled:
            log.info("Telegram disabled in config; digest skipped")
            return False
        if not self.token or not self.chat_id:
            log.warning(
                "TELEGRAM_BOT_TOKEN / %s missing; Telegram skipped. Add them to "
                ".env (local) or the repo's Actions secrets to enable digests.",
                self.chat_env,
            )
            return False
        return True

    def _post(self, method: str, **kwargs) -> dict:
        resp = self._session.post(
            _API.format(token=self.token, method=method),
            timeout=self.timeout, **kwargs,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"{method} HTTP {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"{method} not ok: {str(data)[:300]}")
        return data

    def send_text(self, text: str) -> None:
        for chat_id in self.chat_ids:
            self._post("sendMessage", data={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": "true",
            })

    def send_doc(self, path: Path, caption: str = "") -> None:
        for chat_id in self.chat_ids:
            with open(path, "rb") as fh:
                self._post(
                    "sendDocument",
                    data={"chat_id": chat_id, "caption": caption[:_CAPTION_LEN]},
                    files={"document": (path.name, fh, _XLSX_MIME)},
                )


def _deliver(
    notifier: "TelegramNotifier", reported: List[Job], unsent: List[Job],
    collected: int, report_path, caption: str = "Full report",
) -> int:
    """Build, split and send the digest, then attach the xlsx. Returns the number
    of text messages sent. Raises on any Telegram error (callers decide policy).
    This is the single code path shared by the real run and the test mode, so the
    formatting they produce is guaranteed identical."""
    messages = _chunk(_build_blocks(reported, unsent, collected,
                                    notifier.fallback_count, notifier.label))
    for message in messages:
        notifier.send_text(message)
    path = Path(report_path) if report_path else None
    if notifier.attach_document and unsent and path and path.exists():
        if notifier.label:
            caption = f"{caption} · {notifier.label}"
        notifier.send_doc(path, caption=caption)
    return len(messages)


def send_digest(reported: List[Job], config, store, report_path, collected: int,
                mark_all: bool = False) -> Optional[bool]:
    """Send the run's digest to Telegram. Returns a delivery status:

    * ``None``  — Telegram not configured / disabled → intentionally skipped, NOT
      a failure (caller should not fail the run).
    * ``True``  — delivered, or nothing new to send.
    * ``False`` — Telegram IS configured but delivery failed → caller should
      surface this (e.g. non-zero exit) so a silent outage doesn't pass as green.

    Delivery itself is still best-effort: it never raises, so the report and dedup
    store (already written by now) are untouched regardless of the outcome.
    """
    notifier = TelegramNotifier(config)
    if not notifier.ready():
        return None

    unsent = store.filter_unsent(reported)
    if not unsent:
        # V1: don't post a "nothing new" message — would spam twice a day.
        log.info("Telegram: no new jobs this run — nothing to send")
        return True

    try:
        sent = _deliver(notifier, reported, unsent, collected, report_path)
    except Exception as exc:  # noqa: BLE001 — delivery must never raise into the pipeline
        log.warning("Telegram delivery failed (%s): %s — not marking sent",
                    type(exc).__name__, exc)
        return False

    # Mark ONLY genuinely-analysed jobs as sent. A job that failed analysis
    # (shown once under "Not analysed") stays unsent, so the next run re-sends
    # it with its real score instead of suppressing it forever.
    # ``mark_all``: analysis is deliberately OFF for this profile, so nothing
    # would ever come back with a score — mark everything sent to avoid repeats.
    analysed_sent = (list(unsent) if mark_all
                     else [j for j in unsent if j.analysis and j.analysis.analyzed])
    store.mark_sent(analysed_sent)
    log.info("Telegram: digest delivered (%d new jobs in %d message(s); %d marked sent)",
             len(unsent), sent, len(analysed_sent))
    return True


# --- Test mode ---------------------------------------------------------------
def _mock_jobs() -> List[Job]:
    """Three invented jobs covering Top (2) and Maybe (1), for the test digest."""
    specs = [
        ("Senior Mobile QA Engineer", "Acme Payments", 9, "Remote", 65000, 75000,
         "https://example.com/jobs/senior-mobile-qa"),
        ("Product Designer (iOS / Android)", "Example Travel", 8, "Hybrid",
         58000, 68000, "https://example.com/jobs/product-designer"),
        ("Test Engineer", "Sample Corp", 5, "On-site", 50000, 55000,
         "https://example.com/jobs/test-engineer"),
    ]
    jobs: List[Job] = []
    for i, (title, company, score, work, lo, hi, url) in enumerate(specs):
        job = Job(
            source="mock", external_id=f"test-{i}", title=title, company=company,
            description="(mock job for Telegram delivery test)", url=url,
            location="London", salary_min=lo, salary_max=hi, salary_unit="year",
            work_arrangement=work, experience_level="Senior",
        )
        job.analysis = Analysis(
            software_qa=True, mobile_relevance=9 if score >= 8 else 5,
            match_score=score, category="manual+growth",
            employment_type="permanent",
            work_mode=work.split("-")[0].lower() if work != "On-site" else "office",
            red_flags=[], verdict="mock verdict",
        )
        jobs.append(job)
    return jobs


def send_test_digest(config, report_path=None) -> bool:
    """Send a mock digest (invented jobs + a stub/last xlsx) and return success.

    No collection, filtering, analysis or DB writes happen — this is purely to
    eyeball that delivery and formatting work. If no xlsx exists at
    ``report_path``, a throwaway one is generated from the mock jobs so the
    document-attachment path is exercised too.
    """
    notifier = TelegramNotifier(config)
    if not notifier.ready():
        return False

    jobs = _mock_jobs()
    path = Path(report_path) if report_path else None
    if not (path and path.exists()):
        from .report import write_report
        path = Path(tempfile.gettempdir()) / "jobbot_test_report.xlsx"
        write_report(jobs, path)
        log.info("Test mode: generated stub xlsx at %s", path)

    try:
        notifier.send_text("🧪 <b>TEST</b>: mock digest (invented jobs)")
        sent = _deliver(notifier, jobs, jobs, collected=len(jobs),
                        report_path=path, caption="🧪 Test report")
    except Exception as exc:  # noqa: BLE001
        log.warning("Telegram TEST delivery failed (%s): %s", type(exc).__name__, exc)
        return False

    log.info("Telegram TEST digest delivered (%d message(s) + document)", sent)
    return True
