"""Paths and settings of a catalogue workspace.

A workspace has two trees:

- ``var/``: authoring state, never published (authoring catalog, inbox, cache).
- ``public/``: the published tree. ``public/stac/`` is the Portolan catalogue and DuckLake's
  DATA_PATH (D15), so each table's Parquet files sit in their STAC collection folder.
  ``views/``, ``records/``, ``_lake/`` and ``_index/`` are its siblings.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path


ORIGINAL_POLICIES = ("keep", "reference")


@dataclass(frozen=True)
class Settings:
    root: Path = field(default_factory=lambda: Path(os.environ.get("CHARTROOM_ROOT", Path.cwd())))
    base_url: str = os.environ.get("CHARTROOM_BASE_URL", "http://localhost:8000/")
    # Base of the URIs minted for resources and concepts (PLAN.md Q7): independent of where
    # the public tree is served, so that identifiers survive a move.
    id_base: str = os.environ.get("CHARTROOM_ID_BASE", "https://catalogue.example/id/")
    user_agent: str = "chartroom/0.1"
    host_name: str = os.environ.get("CHARTROOM_HOST_NAME", "Chartroom")
    # A built portolan-browser (DYNAMIC_CONFIG=true pnpm build): copied to public/browser/ at release.
    browser_dist: str = os.environ.get("CHARTROOM_BROWSER_DIST", "../portolan-browser/dist")

    @cached_property
    def config(self) -> dict:
        """chartroom.toml at the workspace root (optional)."""
        p = self.root / "chartroom.toml"
        return tomllib.loads(p.read_text()) if p.exists() else {}

    def original_policy(self, filename: str, members: list[str] | None = None) -> str:
        """'keep' or 'reference' for an original file, by extension ([originals] in chartroom.toml).
        A zip with no rule of its own follows its ``members`` when they all have the same policy
        (a zip of LAZ files converted to one COPC is no more worth keeping than the LAZ files)."""
        table = self.config.get("originals", {})
        suffix = Path(filename).suffix.lower()
        if suffix == ".zip" and members and suffix not in table:
            policies = {self.original_policy(m) for m in members}
            if len(policies) == 1:
                return policies.pop()
        policy = table.get(suffix, table.get("default", "keep"))
        if policy not in ORIGINAL_POLICIES:
            raise ValueError(f"chartroom.toml [originals]: {policy!r} for {filename}: use one of {ORIGINAL_POLICIES}")
        return policy

    @property
    def var(self) -> Path:
        return self.root / "var"

    @property
    def public(self) -> Path:
        return self.root / "public"

    @property
    def stac(self) -> Path:
        """Portolan catalogue root = DuckLake DATA_PATH (D15). views/, records/, _lake/ are siblings."""
        return self.public / "stac"

    @property
    def catalog_file(self) -> Path:
        return self.var / "authoring.ducklake"

    @property
    def cache(self) -> Path:
        return self.var / "cache"

    @property
    def inbox(self) -> Path:
        return self.var / "inbox"

    @property
    def browser_dist_path(self) -> Path:
        return (self.root / self.browser_dist).resolve()

    def ensure(self) -> None:
        for p in (self.var, self.public, self.stac, self.cache, self.inbox):
            p.mkdir(parents=True, exist_ok=True)


SETTINGS = Settings()
