"""Common interface every job source must implement.

Keeping the contract tiny (one method, ``search``) is what makes it cheap to
add Reed / Indeed / etc. later: implement ``search`` and register the class in
``jobbot/sources/__init__.py``.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Dict, List

from ..config import Config
from ..models import Job

log = logging.getLogger(__name__)


class JobSource(ABC):
    """Abstract base for a vacancy provider."""

    #: Unique, lower-case source name (also used as the SOURCES registry key).
    name: str = "base"

    def __init__(self, config: Config) -> None:
        self.config = config

    def collect(self) -> List[Job]:
        """Run all of this source's Stage-1 searches and return the jobs.

        Default behaviour walks ``query x location x profile`` from the config
        and calls :meth:`search` for each combination — the right shape for
        keyword-search APIs like Adzuna. Sources with a different run model
        (e.g. one actor run per keyword) override this method instead.
        """
        jobs: List[Job] = []
        for location in self.config.locations:
            for profile in self.config.profiles:
                for query in self.config.queries:
                    try:
                        jobs.extend(self.search(query, location, profile))
                    except Exception:  # noqa: BLE001 — one bad search != dead run
                        log.exception(
                            "Search failed: source=%s query=%r location=%s profile=%s",
                            self.name, query, location.get("name"), profile.get("name"),
                        )
        return jobs

    @abstractmethod
    def search(self, query: str, location: Dict, profile: Dict) -> List[Job]:
        """Run one Stage-1 search and return normalised :class:`Job` objects.

        Args:
            query: the search text (the "what").
            location: a location entry from ``config.yaml`` (``name`` /
                ``where`` / ``distance`` / ``remote``).
            profile: a profile entry from ``config.yaml`` (``permanent`` /
                ``contract`` / ``salary_min`` ...).

        Implementations must apply Stage-1 (API-side) filtering — location,
        salary floor, freshness window — and translate raw payloads into
        :class:`Job` instances. They should respect rate limits and handle
        HTTP 429 gracefully.
        """
        raise NotImplementedError
