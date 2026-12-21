"""batho/modules/dependency/popular_packages.py — Bundled popular-packages lookup."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

from batho.utils.logging import get_logger

logger = get_logger(__name__, component="dependency")


class PopularPackagesDB:
    """Loader for the bundled ``popular-packages.yaml`` database.

    Uses set-based lookup for O(1) performance and caches package name sets.
    """

    _instance: PopularPackagesDB | None = None
    _data: dict[str, Any] = {}
    _package_sets: dict[str, set[str]] = {}

    def __new__(cls, db_path: Path | None = None):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self, db_path: Path | None = None):
        if self._initialized:
            return

        if db_path is None:
            db_env = os.environ.get("BATHO_POPULAR_PACKAGES_PATH")
            if db_env:
                db_path = Path(db_env)
            else:
                base_dir = Path(__file__).parent.parent.parent
                db_path = base_dir / "core" / "batho_data" / "popular-packages.yaml"

        self.db_path = db_path
        self._load()
        self._build_package_sets()
        self._initialized = True

    def _load(self) -> None:
        if self.db_path and self.db_path.exists():
            try:
                with open(self.db_path, "r", encoding="utf-8") as f:
                    self._data = yaml.safe_load(f) or {}
            except Exception as exc:
                logger.warning(
                    "popular_packages_load_failed",
                    db_path=str(self.db_path),
                    error=str(exc),
                )
                self._data = {}

    def _build_package_sets(self) -> None:
        """Build O(1) lookup sets for each language."""
        languages = self._data.get("languages", {})
        for lang, config in languages.items():
            packages = config.get("packages", [])
            self._package_sets[lang.lower()] = {
                p.get("name") for p in packages if p.get("name")
            }

    def should_introspect(
        self, language: str, package_name: str, full_scan: bool
    ) -> bool:
        """Check if a package should be introspected (O(1) set lookup)."""
        if full_scan:
            return True

        package_set = self._package_sets.get(language.lower())
        if package_set is None:
            return False

        return package_name in package_set
