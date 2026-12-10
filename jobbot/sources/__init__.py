"""Job sources. Add new scrapers (Reed, Indeed, ...) as modules here.

Each source subclasses :class:`jobbot.sources.base.JobSource` and is registered
in :data:`SOURCES` so ``main`` can iterate over whatever is enabled. A source
whose key is missing or which is disabled in the profile config simply returns
no jobs.
"""

from .adzuna import AdzunaSource
from .apify import ApifySource
from .linkedin import LinkedInSource

# Registry of available sources, keyed by name, in PRIORITY order. Sources are
# collected first-to-last, and when de-dup collapses the same (title, company)
# across sources the FIRST source's copy is the one kept:
#   1. Apify career-site (ATS) — richest copy (full text + AI enrichment that
#      drives the home-area office rule), so it wins collisions.
#   2. LinkedIn — its recruiter contact + resume-match score are merged onto the
#      kept ATS copy in de-dup, so nothing LinkedIn-only is lost.
#   3. Adzuna — fallback.
SOURCES = {
    ApifySource.name: ApifySource,
    LinkedInSource.name: LinkedInSource,
    AdzunaSource.name: AdzunaSource,
}

__all__ = ["ApifySource", "LinkedInSource", "AdzunaSource", "SOURCES"]
