"""Home-area rule: where you can actually commute to an office.

Hybrid and on-site roles only work when the office is somewhere you can get
to. ``home_area`` in a profile's config.yaml describes that area, and this
module classifies a job's location string against it:

    "home"     the office is inside the home area
    "other"    a named place outside it
    "unknown"  too vague to place ("United Kingdom", "Remote", empty),
               or the rule is switched off

The analyzer uses it to cap hybrid / on-site roles outside the area, and the
de-dup step uses it to keep the home-area copy when one role is posted for
several cities. Matching is deliberately simple and deterministic (no LLM).
"""

from __future__ import annotations

import re
from typing import Dict, Optional

# Location strings that name no particular place.
_VAGUE = {
    "", "remote", "anywhere", "worldwide", "global", "nan", "none", "n/a",
    "uk", "u.k.", "united kingdom", "great britain", "gb", "england",
    "scotland", "wales", "northern ireland",
}
_SPLIT = re.compile(r"[,/|]")


class HomeArea:
    """The ``home_area`` block of a profile config.

    keywords   substring match on any comma-separated part of the location
               ("london" also catches "City of London", "Greater London")
    places     exact match on one part ("brent" must not hit "Brentwood")
    vague      extra strings to treat as "unknown", on top of the built-ins
    max_score_outside
               score cap for hybrid / on-site roles outside the area
    """

    def __init__(self, cfg: Optional[Dict] = None) -> None:
        cfg = cfg or {}
        self.enabled = bool(cfg) and bool(cfg.get("enabled", True))
        self.name = str(cfg.get("name") or "home area")
        self.keywords = [str(k).strip().lower()
                         for k in (cfg.get("keywords") or []) if str(k).strip()]
        self.places = {str(p).strip().lower()
                       for p in (cfg.get("places") or []) if str(p).strip()}
        self.vague = _VAGUE | {str(v).strip().lower() for v in (cfg.get("vague") or [])}
        self.max_score_outside = int(cfg.get("max_score_outside", 2))

    @classmethod
    def from_config(cls, config) -> "HomeArea":
        return cls(config.raw.get("home_area"))

    def status(self, location: str) -> str:
        """Classify a location as 'home', 'other' or 'unknown'."""
        s = (location or "").strip().lower()
        if not self.enabled or s in self.vague:
            return "unknown"
        parts = [p.strip() for p in _SPLIT.split(s) if p.strip()]
        if any(k in p for p in parts for k in self.keywords):
            return "home"
        if any(p in self.places for p in parts):
            return "home"
        if all(p in self.vague for p in parts):     # "Remote, United Kingdom"
            return "unknown"
        return "other"

    def rank(self, location: str) -> int:
        """0 = home, 1 = unknown (often remote), 2 = elsewhere. Lower is better."""
        return {"home": 0, "unknown": 1}.get(self.status(location), 2)
