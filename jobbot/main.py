"""Orchestration: collect -> title gate -> de-dup -> AI analysis -> report
-> Telegram.

Run with ``python -m jobbot --profile NAME``. ``--check`` validates a profile's
setup without calling any API; ``--test-telegram`` sends a mock digest.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime, timezone
from typing import List

from .analyzer import JobAnalyzer, analyze_jobs
from .config import Config, list_profiles, load_config
from .filters import filter_jobs
from .location import HomeArea
from .logging_setup import setup_logging
from .models import Job
from .notifier import send_digest, send_test_digest
from .report import write_report
from .sources import SOURCES
from .storage import JobStore

log = logging.getLogger("jobbot")


def collect_jobs(config: Config) -> List[Job]:
    """Run every enabled source and gather all raw jobs.

    Sources are tried in registry order (primary first), so when the de-dup
    step later collapses the same (title, company) across sources, the
    primary source's copy is the one that's kept.
    """
    all_jobs: List[Job] = []

    for source_name, source_cls in SOURCES.items():
        try:
            source = source_cls(config)
            jobs = source.collect()
            log.info("Source %s: %d raw jobs", source_name, len(jobs))
            all_jobs.extend(jobs)
        except Exception:  # noqa: BLE001 — one dead source shouldn't kill the run
            log.exception("Source %s failed entirely", source_name)

    log.info("Collected %d raw jobs across all sources", len(all_jobs))
    return all_jobs


def run(profile: str | None = None) -> int:
    config = load_config(profile=profile)
    setup_logging(config.log_level, config.log_file)
    log.info("=== jobbot run starting — profile: %s ===", config.label)

    store = JobStore(config.db_path)
    run_id = datetime.now(timezone.utc).isoformat()
    telegram_failed = False
    try:
        # Grow LinkedIn's companyExclude from history: any agency seen in 2+ prior
        # runs is excluded for free (pre-fetch), on top of the manual config seed.
        auto = store.agency_autoexcludes(min_runs=2)
        if auto:
            li = config.raw.setdefault("linkedin", {})
            seed = list(li.get("company_exclude", []))
            li["company_exclude"] = seed + [c for c in auto if c not in seed]
            log.info("LinkedIn: %d agencies auto-excluded from history (%s)",
                     len(auto), ", ".join(auto))

        raw_jobs = collect_jobs(config)

        # Remember which companies came back flagged as agencies this run, so the
        # exclude list can grow itself once one recurs across runs.
        store.record_agency_sightings(
            {j.company for j in raw_jobs if "agency" in j.tags and j.company}, run_id,
        )

        kept, title_drops = filter_jobs(raw_jobs, config)
        new_jobs, dedup_stats = store.split_new(kept, HomeArea.from_config(config))

        # AI analyzer: score each job; software_qa=false dropped, location
        # mismatches kept but ranked low.
        reported, an_stats = analyze_jobs(new_jobs, config, store)

        # Record only jobs the analyzer actually scored so the next run doesn't
        # re-surface them. Jobs that failed analysis ("not_analyzed", e.g. an
        # API/billing error) are deliberately NOT recorded, so they get retried.
        analyzed = [j for j in new_jobs if j.analysis and j.analysis.analyzed]
        # Analysis deliberately OFF for this profile (no prompt / disabled): a
        # retry can't change anything, so record everything — otherwise the same
        # unscored jobs would be re-sent on every run of the freshness window.
        analysis_off = bool(an_stats.get("disabled"))
        if analysis_off:
            analyzed = list(new_jobs)

        write_report(reported, config.report_path,
                     focus_label=config.report_focus_label)
        store.record(analyzed)

        # Push the digest to Telegram. Best-effort for the pipeline (the report +
        # dedup store are already written), but a delivery failure while Telegram
        # IS configured returns False so we can fail the run loudly (see below).
        telegram_status = send_digest(reported, config, store, config.report_path,
                                      collected=len(raw_jobs), mark_all=analysis_off)
        telegram_failed = telegram_status is False

        _log_funnel(config, raw_jobs, title_drops, kept, new_jobs, dedup_stats,
                    reported, an_stats)
        log.info(
            "=== jobbot run finished: %d reported, %d recorded ===",
            len(reported), len(analyzed),
        )
    finally:
        store.close()

    # K3: if Telegram was configured but the digest didn't go out, exit non-zero
    # so CI turns red instead of silently passing. The report + dedup DB are
    # already persisted, so this only affects the run's visibility, not its data.
    if telegram_failed:
        log.error("Telegram is configured but delivery failed — failing the run "
                  "so the outage is visible (report + dedup DB were still saved).")
        return 1

    return 0


def _log_funnel(config, raw_jobs, title_drops, kept, new_jobs, dedup_stats,
                reported, an_stats) -> None:
    """Print an end-to-end funnel: what was collected and what was cut where."""
    from collections import Counter

    by_source = Counter(j.source for j in raw_jobs)
    # ATS names come from the career-site actor; adzuna + linkedin are their own.
    apify_ats = {s: n for s, n in by_source.items() if s not in ("adzuna", "linkedin")}
    title_counts: dict = {}
    for _, reason in title_drops:
        title_counts[reason] = title_counts.get(reason, 0) + 1

    lines = ["", "================ FUNNEL ================"]
    lines.append(f"COLLECTED: {len(raw_jobs)}")
    lines.append(f"  adzuna:   {by_source.get('adzuna', 0)}")
    lines.append(f"  linkedin: {by_source.get('linkedin', 0)}")
    lines.append(f"  apify:    {sum(apify_ats.values())}  across {len(apify_ats)} ATS")
    for ats, n in sorted(apify_ats.items(), key=lambda x: -x[1]):
        lines.append(f"      {ats}: {n}")

    # LinkedIn shares ONE maxItems quota across every keyword x location search.
    # Show each search as a VALUE funnel — billed -> passed title-gate -> 2+ resume
    # matches — not just cost. A big-but-productive search (high 2+) is worth its
    # quota; a big-but-empty one (high billed, ~0 relevant) is the real waste.
    li_billed = [j for j in raw_jobs if j.source == "linkedin"]
    if li_billed:
        li_kept = [j for j in kept if j.source == "linkedin"]
        billed = Counter(j.search_string or "(none)" for j in li_billed)
        passed = Counter(j.search_string or "(none)" for j in li_kept)
        rel2 = Counter(j.search_string or "(none)" for j in li_kept
                       if (j.resume_match_count or 0) >= 2)
        total2 = sum(rel2.values())
        # One comparable number per run: relevant (2+) as a share of what we paid
        # for. Track it across runs to tell a good keyword mix from a wasteful one.
        yield_pct = (100 * total2 / len(li_billed)) if li_billed else 0
        lines.append(f"  LinkedIn RUN YIELD (2+/billed): "
                     f"{total2}/{len(li_billed)} = {yield_pct:.1f}%")
        lines.append(f"  LinkedIn value funnel (billed {len(li_billed)} -> "
                     f"title-gate {len(li_kept)} -> 2+ {total2}):")
        lines.append(f"      {'bill':>4} {'pass':>4} {'2+':>3}  searchString")
        for s, b in billed.most_common():
            lines.append(f"      {b:>4} {passed.get(s, 0):>4} {rel2.get(s, 0):>3}  {s}")
        li_cfg = config.linkedin
        expected = {f"{k} - {loc}"
                    for k in li_cfg.get("keyword", [])
                    for loc in li_cfg.get("locations", [])}
        missing = sorted(e for e in expected if e not in billed)
        if missing:
            lines.append(f"      ZERO-scrape combos ({len(missing)}/{len(expected)}): "
                         + "; ".join(missing))
        # Recurring recruiting agencies -> free companyExclude candidates.
        agencies = Counter(j.company for j in li_billed
                           if "agency" in j.tags and j.company)
        if agencies:
            top = ", ".join(f"{n}x {c}" for c, n in agencies.most_common(6))
            lines.append(f"      agency cos (add recurring to companyExclude): {top}")

    # Resume-match COUNT among title-gate survivors — the exact population the
    # pre-filter gates on. The % is a fraction of the keyword list (structurally
    # low), so we watch the absolute match count instead.
    kept_li = [j for j in kept if j.resume_match_count is not None]
    if kept_li:
        cnt = {"0": 0, "1": 0, "2": 0, "3": 0, "4+": 0}
        for j in kept_li:
            cnt["4+" if j.resume_match_count >= 4 else str(j.resume_match_count)] += 1
        keep2 = sum(1 for j in kept_li if j.resume_match_count >= 2)
        lines.append(f"  resume-match COUNT, post-title-gate (n={len(kept_li)}): "
                     + ", ".join(f"{k}: {v}" for k, v in cnt.items())
                     + f"  | gate>=2 would keep {keep2}")
    drop_t = ", ".join(f"{k}={v}" for k, v in sorted(title_counts.items())) or "none"
    lines.append(f"TITLE GATE: {len(raw_jobs)} -> {len(kept)} kept "
                 f"(dropped {len(title_drops)}: {drop_t})")
    lines.append(f"DE-DUP: {len(kept)} -> {len(new_jobs)} new "
                 f"(dropped {dedup_stats['dup_in_run'] + dedup_stats['seen_before']}: "
                 f"dup_in_run={dedup_stats['dup_in_run']}, "
                 f"seen_before={dedup_stats['seen_before']})")
    lines.append(f"ANALYZER: {len(new_jobs)} analyzed "
                 f"(fresh={an_stats['analyzed']}, cached={an_stats['cached']}, "
                 f"not_analyzed={an_stats['not_analyzed']})")
    if an_stats.get("resume_prefiltered"):
        lines.append(f"  resume-prefiltered (skipped Claude): {an_stats['resume_prefiltered']}")
    if an_stats.get("disabled"):
        lines.append(f"  analyzer OFF: {an_stats['disabled']}")
    lines.append(f"  dropped role-gate=false: {an_stats['software_qa_false']}")
    lines.append(f"  location-mismatch (kept, ranked low): {an_stats['location_mismatch']}"
                 f"  | location-unclear: {an_stats['location_unclear']}")
    lines.append(f"  -> REPORTED: {len(reported)}")
    lines.append("=======================================")
    # Title-gate casualties, so relevant roles aren't silently cut.
    cut_titles = [j.title for j, r in title_drops if r == "title_no_match"]
    if cut_titles:
        lines.append(f"title_no_match dropped ({len(cut_titles)}):")
        for t in cut_titles:
            lines.append(f"    · {t}")
    log.info("\n".join(lines))


def run_test_telegram(profile: str | None = None) -> int:
    """Send a mock Telegram digest and exit — no collection / analysis / DB writes.

    A fast way to verify Telegram delivery + formatting without a real run.
    """
    config = load_config(profile=profile)
    setup_logging(config.log_level, config.log_file)
    log.info("=== jobbot --test-telegram ===")
    ok = send_test_digest(config, config.report_path)
    if not ok:
        log.warning("Test digest NOT sent — check TELEGRAM_* creds / config / logs above.")
        return 1
    log.info("Test digest sent. Check your Telegram chat.")
    return 0


def run_check(profile: str | None = None) -> int:
    """Validate a profile's setup without calling any external API.

    Prints one line per component (sources, analyzer, Telegram, home area) and
    returns non-zero when something that is switched on can't work.
    """
    config = load_config(profile=profile)
    logging.disable(logging.WARNING)   # the report below says it all, no log noise
    lines = [f"Profile '{config.name}' ({config.label})"]
    problems = 0
    usable_sources = 0

    def row(status: str, what: str, detail: str = "") -> None:
        lines.append(f"  [{status}] {what}" + (f": {detail}" if detail else ""))

    def fail(what: str, detail: str) -> None:
        nonlocal problems
        problems += 1
        row("FAIL", what, detail)

    if config.enabled:
        row(" OK ", "profile.enabled", "true")
    else:
        row("WARN", "profile.enabled",
            "false, so scheduled runs skip this profile until you set it to true")

    # --- sources ------------------------------------------------------------
    lines.append("Sources")
    apify_token = bool(os.getenv("APIFY_API_TOKEN", "").strip())
    li = config.linkedin
    if not li.get("enabled", False):
        row("off ", "linkedin")
    elif not apify_token:
        fail("linkedin", "enabled, but the APIFY_API_TOKEN secret is missing")
    elif not li.get("keyword"):
        fail("linkedin", "enabled, but linkedin.keyword is empty")
    else:
        usable_sources += 1
        row(" OK ", "linkedin", f"{len(li['keyword'])} keyword(s) x "
            f"{len(li.get('locations') or [])} location(s), max {li.get('max_items', 150)} jobs/run")
    ap = config.apify
    if not ap.get("enabled", False):
        row("off ", "apify (company career sites)")
    elif not apify_token:
        fail("apify (company career sites)", "enabled, but the APIFY_API_TOKEN secret is missing")
    elif not ap.get("keywords"):
        fail("apify (company career sites)", "enabled, but apify.keywords is empty")
    else:
        usable_sources += 1
        days = ", ".join(ap.get("run_days") or []) or "every run"
        row(" OK ", "apify (company career sites)",
            f"{len(ap['keywords'])} keyword(s), max {ap.get('max_items', 100)} jobs/run, runs: {days}")
    if not config.adzuna_enabled:
        row("off ", "adzuna")
    elif not config.credentials.present:
        fail("adzuna", "enabled, but ADZUNA_APP_ID / ADZUNA_APP_KEY are missing "
             "(add them, or set adzuna.enabled: false)")
    elif not config.queries or not config.locations:
        fail("adzuna", "enabled, but adzuna.queries or adzuna.locations is empty")
    else:
        usable_sources += 1
        row(" OK ", "adzuna", f"{len(config.queries)} query(ies) x {len(config.locations)} "
            f"location(s), country '{config.country}'")
    if usable_sources == 0:
        fail("sources", "no source can run: enable at least one and add its key")

    # --- analyzer -----------------------------------------------------------
    lines.append("AI analyzer")
    try:
        analyzer = JobAnalyzer(config, store=None)
    except (KeyError, ValueError, IndexError) as exc:
        fail("prompt", f"{config.prompt_path}: can't fill the placeholders ({exc!r}). "
             "Literal { and } in prompt.md must be doubled: {{ }}")
    else:
        if analyzer.disabled:
            row("WARN", "analyzer", f"off ({analyzer.disabled}), so jobs are reported unscored")
        elif not os.getenv("ANTHROPIC_API_KEY", "").strip():
            fail("analyzer", "the ANTHROPIC_API_KEY secret is missing, so jobs would be unscored")
        else:
            row(" OK ", "analyzer", f"model {analyzer.model}, prompt {config.prompt_path.name}")

    # --- delivery + location rule -------------------------------------------
    lines.append("Delivery")
    t = config.telegram
    chat_env = str(t.get("chat_id_env", "TELEGRAM_CHAT_ID"))
    if not t.get("enabled", True):
        row("off ", "telegram", "the report is only saved as a file / Actions artifact")
    elif not os.getenv("TELEGRAM_BOT_TOKEN", "").strip():
        row("WARN", "telegram", "TELEGRAM_BOT_TOKEN missing: no digest, report file only")
    elif not os.getenv(chat_env, "").strip():
        row("WARN", "telegram", f"{chat_env} missing: no digest, report file only")
    else:
        n = len([c for c in os.getenv(chat_env, "").split(",") if c.strip()])
        row(" OK ", "telegram", f"{n} chat(s) from {chat_env}")

    lines.append("Office location rule")
    home = HomeArea.from_config(config)
    if not home.enabled:
        row("off ", "home_area", "hybrid / on-site offices are not checked")
    elif not (home.keywords or home.places):
        fail("home_area", "enabled, but keywords and places are empty, so every "
             "hybrid / on-site job would be capped")
    else:
        row(" OK ", "home_area", f"{home.name}: hybrid / on-site elsewhere is capped "
            f"at {home.max_score_outside}/10")

    print("\n".join(lines))
    print("\nAll good." if not problems else f"\n{problems} problem(s) to fix.")
    return 0 if not problems else 1


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="jobbot", description="Job bot — search, score and report jobs, per profile."
    )
    parser.add_argument(
        "--profile", metavar="NAME",
        help="Profile to run (a folder under profiles/). Optional when exactly "
             "one profile is enabled.",
    )
    parser.add_argument(
        "--list-enabled", action="store_true",
        help="Print the names of enabled profiles, one per line, and exit "
             "(CI loops over this).",
    )
    parser.add_argument(
        "--test-telegram", action="store_true",
        help="Send a mock Telegram digest (invented jobs + stub xlsx) and exit. "
             "No collection, filtering, analysis or DB writes.",
    )
    parser.add_argument(
        "--check", action="store_true",
        help="Validate the profile's setup (keys, sources, prompt) and exit. "
             "Calls no external API and costs nothing.",
    )
    args = parser.parse_args()

    if args.list_enabled:
        for name, enabled, _label in list_profiles():
            if enabled:
                print(name)
        sys.exit(0)

    try:
        if args.check:
            sys.exit(run_check(args.profile))
        sys.exit(run_test_telegram(args.profile) if args.test_telegram
                 else run(args.profile))
    except RuntimeError as exc:
        # Configuration / credential errors: clear message, no stack trace.
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
