"""Configuration loading: ``.env`` (secrets) + a profile's ``config.yaml``.

The bot runs per PROFILE (one per person it searches for). Each profile is a
self-contained folder ``profiles/<name>/`` holding its ``config.yaml``, its
analyzer prompt, and its own ``jobs.db`` / report / logs, so two people's
searches never mix. Relative paths inside a profile config resolve against that
profile's folder.

Secrets (API keys, Telegram) only ever come from the environment: a local
``.env`` file or GitHub Actions secrets. Nothing here is hard-coded to an
absolute path, and every path can be overridden by an environment variable, so
the same code runs locally and in GitHub Actions.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml
from dotenv import load_dotenv

# Project root = parent of the package directory.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROFILES_DIR = PROJECT_ROOT / "profiles"


@dataclass
class Credentials:
    """Adzuna credentials. Empty strings when Adzuna isn't configured."""

    app_id: str = ""
    app_key: str = ""

    @property
    def present(self) -> bool:
        return bool(self.app_id and self.app_key)


@dataclass
class Config:
    """Parsed configuration plus resolved absolute paths."""

    raw: Dict[str, Any]
    credentials: Credentials
    db_path: Path
    report_path: Path
    log_file: Path
    profile_dir: Path = PROJECT_ROOT
    name: str = ""

    # --- profile ------------------------------------------------------------
    @property
    def label(self) -> str:
        """Human label for the profile (shown in the Telegram digest header)."""
        return str(self.raw.get("profile", {}).get("label", "") or self.name)

    @property
    def enabled(self) -> bool:
        return bool(self.raw.get("profile", {}).get("enabled", True))

    @property
    def prompt_path(self) -> Optional[Path]:
        """The analyzer system-prompt file, resolved against the profile folder."""
        rel = self.analyzer.get("prompt_file")
        if not rel:
            return None
        p = Path(rel)
        return p if p.is_absolute() else self.profile_dir / p

    @property
    def report_focus_label(self) -> str:
        """Report column header for the analyzer's 0-10 focus score."""
        return str(self.raw.get("report", {}).get("focus_column", "Focus"))

    @property
    def fresh_days(self) -> int:
        return int(self.raw.get("fresh_days", 3))

    @property
    def timezone(self) -> str:
        """IANA time zone used for day-of-week decisions (apify.run_days)."""
        return str(self.raw.get("timezone", "UTC"))

    @property
    def keywords(self) -> Dict[str, list]:
        return self.raw.get("keywords", {})

    @property
    def home_area(self) -> Dict[str, Any]:
        return self.raw.get("home_area") or {}

    # --- Adzuna -------------------------------------------------------------
    # Adzuna settings live under ``adzuna:``. Older configs kept them at the top
    # level, so every key falls back to the top level.
    @property
    def adzuna(self) -> Dict[str, Any]:
        return self.raw.get("adzuna") or {}

    def _adz(self, key: str, default: Any) -> Any:
        if key in self.adzuna:
            return self.adzuna[key]
        return self.raw.get(key, default)

    @property
    def adzuna_enabled(self) -> bool:
        return bool(self.adzuna.get("enabled", True))

    @property
    def country(self) -> str:
        return str(self._adz("country", "gb"))

    @property
    def title_only(self) -> bool:
        return bool(self._adz("title_only", False))

    @property
    def queries(self) -> list:
        return self._adz("queries", []) or []

    @property
    def locations(self) -> list:
        return self._adz("locations", []) or []

    @property
    def profiles(self) -> list:
        """Adzuna search modes (``adzuna.modes``): each is run for every
        query x location. Defaults to a single flag-free mode."""
        modes = self.adzuna.get("modes")
        if modes is None:
            modes = self.raw.get("profiles") or [{"name": "any"}]
        return [m for m in modes if m.get("enabled", True)]

    @property
    def rate_limit(self) -> Dict[str, Any]:
        return self._adz("rate_limit", {}) or {}

    @property
    def paging(self) -> Dict[str, Any]:
        return self._adz("paging", {}) or {}

    # --- other sections -----------------------------------------------------
    @property
    def analyzer(self) -> Dict[str, Any]:
        return self.raw.get("analyzer", {}) or {}

    @property
    def apify(self) -> Dict[str, Any]:
        return self.raw.get("apify", {}) or {}

    @property
    def linkedin(self) -> Dict[str, Any]:
        return self.raw.get("linkedin", {}) or {}

    @property
    def telegram(self) -> Dict[str, Any]:
        return self.raw.get("telegram", {}) or {}

    @property
    def log_level(self) -> str:
        return self.raw.get("logging", {}).get("level", "INFO")


def _resolve(path_str: str, env_override: str | None = None,
             base: Path = PROJECT_ROOT) -> Path:
    """Resolve a (possibly relative) path against ``base``.

    If ``env_override`` names an environment variable that is set, that value
    wins (resolved against the project root).
    """
    if env_override and os.getenv(env_override):
        p = Path(os.environ[env_override])
        return p if p.is_absolute() else PROJECT_ROOT / p
    p = Path(path_str)
    if not p.is_absolute():
        p = base / p
    return p


def _read_yaml(path: Path) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def list_profiles() -> List[Tuple[str, bool, str]]:
    """Every profile under ``profiles/`` as ``(name, enabled, label)``, by name."""
    found: List[Tuple[str, bool, str]] = []
    if not PROFILES_DIR.is_dir():
        return found
    for cfg in sorted(PROFILES_DIR.glob("*/config.yaml")):
        prof = (_read_yaml(cfg).get("profile") or {})
        found.append((cfg.parent.name, bool(prof.get("enabled", True)),
                      str(prof.get("label", "") or cfg.parent.name)))
    return found


def _pick_config(config_path, profile: Optional[str]) -> Tuple[Path, str]:
    """Decide which config file to load and the profile name it belongs to.

    Order: explicit ``config_path`` > ``--profile NAME`` > ``JOBBOT_CONFIG`` env >
    the single enabled profile (when exactly one is enabled) > error.
    """
    if config_path:
        p = Path(config_path)
        p = p if p.is_absolute() else PROJECT_ROOT / p
        return p, p.parent.name
    if profile:
        p = PROFILES_DIR / profile / "config.yaml"
        if not p.exists():
            names = ", ".join(n for n, _, _ in list_profiles()) or "none"
            raise RuntimeError(f"Profile '{profile}' not found (profiles: {names})")
        return p, profile
    if os.getenv("JOBBOT_CONFIG"):
        p = _resolve(os.environ["JOBBOT_CONFIG"])
        return p, p.parent.name
    enabled = [n for n, on, _ in list_profiles() if on]
    if len(enabled) == 1:
        return PROFILES_DIR / enabled[0] / "config.yaml", enabled[0]
    names = ", ".join(n for n, _, _ in list_profiles()) or "none"
    raise RuntimeError(
        f"Pick a profile with --profile NAME (profiles: {names}; "
        f"enabled: {', '.join(enabled) or 'none'})."
    )


def load_config(config_path: str | os.PathLike | None = None,
                profile: Optional[str] = None) -> Config:
    """Load ``.env`` and a profile's ``config.yaml`` into a :class:`Config`.

    Missing API keys are not an error here: each source / the analyzer /
    Telegram checks its own key and is skipped with a clear log line when it's
    absent, so a profile can run with any subset of the services.
    """
    # 1. Secrets from .env (does not override already-set env vars, so GitHub
    #    Actions secrets injected into the environment take precedence).
    load_dotenv(PROJECT_ROOT / ".env")

    # 2. Parameters from the profile's config.yaml.
    cfg_path, name = _pick_config(config_path, profile)
    if not cfg_path.exists():
        raise RuntimeError(f"Config file not found: {cfg_path}")
    raw = _read_yaml(cfg_path)
    base = cfg_path.parent  # profile folder: relative paths live next to config

    output = raw.get("output", {}) or {}
    logging_cfg = raw.get("logging", {}) or {}

    return Config(
        raw=raw,
        credentials=Credentials(
            app_id=os.getenv("ADZUNA_APP_ID", "").strip(),
            app_key=os.getenv("ADZUNA_APP_KEY", "").strip(),
        ),
        db_path=_resolve(output.get("db_path", "jobs.db"), "JOBBOT_DB_PATH", base),
        report_path=_resolve(
            output.get("report_path", "jobs_report.xlsx"), "JOBBOT_REPORT_PATH", base
        ),
        log_file=_resolve(logging_cfg.get("file", "logs/jobbot.log"),
                          "JOBBOT_LOG_FILE", base),
        profile_dir=base,
        name=name,
    )
