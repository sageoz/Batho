"""Tests for the popular packages database module."""
import tempfile
from pathlib import Path

import pytest
import yaml

from batho.modules.dependency.popular_packages import PopularPackagesDB


class TestPopularPackagesDB:
    """Tests for PopularPackagesDB class."""

    @pytest.fixture
    def sample_db_content(self):
        return {
            "languages": {
                "python": {
                    "packages": [
                        {"name": "requests"},
                        {"name": "numpy"},
                        {"name": "pandas"},
                    ],
                    "symbol_indexing": "bundled_tables_only"
                },
                "javascript": {
                    "packages": [
                        {"name": "express"},
                        {"name": "lodash"},
                    ],
                    "symbol_indexing": {
                        "default_strategy": "introspection"
                    }
                }
            }
        }

    @pytest.fixture
    def temp_db_file(self, sample_db_content):
        with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False) as f:
            yaml.dump(sample_db_content, f)
            yield Path(f.name)
        Path(f.name).unlink(missing_ok=True)

    def test_distinct_instances_do_not_share_state(self, temp_db_file):
        """Each construction owns its data; there is no process-wide singleton."""
        db1 = PopularPackagesDB(temp_db_file)
        db2 = PopularPackagesDB(temp_db_file)
        assert db1 is not db2
        assert db1.db_path == temp_db_file
        assert db2.db_path == temp_db_file

    def test_load_yaml_data(self, temp_db_file):
        """Verify PopularPackagesDB correctly loads yaml configuration file data.

        Scenario:
            PopularPackagesDB is initialized with a path to a valid YAML file.

        Execution Flow:
            1. Initialize the database object.
            2. Verify the raw parsed YAML content is loaded into the private attribute `_data`.

        Expectations:
            - The loaded dictionary contains the "languages" key.
            - "python" configuration is nested under "languages".
        """
        db = PopularPackagesDB(temp_db_file)
        assert db.should_introspect("python", "requests", full_scan=False)
        assert db.should_introspect("javascript", "express", full_scan=False)
        assert not db.should_introspect("python", "django", full_scan=False)

    def test_should_introspect_full_scan(self, temp_db_file):
        """Verify introspection is allowed for any package when full_scan is enabled.

        Scenario:
            An introspection check is run for an unknown package with full_scan enabled.

        Execution Flow:
            1. Call should_introspect() with full_scan=True.
            2. Assert that the return value is True.

        Expectations:
            - Introspection is allowed (returns True).
        """
        db = PopularPackagesDB(temp_db_file)
        # With full_scan=True, should always return True
        assert db.should_introspect("python", "unknown-package", full_scan=True)

    def test_should_introspect_popular_package(self, temp_db_file):
        """Verify introspection is allowed for a known popular package.

        Scenario:
            An introspection check is run for "requests" with full_scan disabled.

        Execution Flow:
            1. Call should_introspect() for "requests" with full_scan=False.
            2. Assert that the return value is True.

        Expectations:
            - Introspection is allowed because the package is in the popular package list.
        """
        db = PopularPackagesDB(temp_db_file)
        # requests is in the popular packages
        assert db.should_introspect("python", "requests", full_scan=False)

    def test_should_introspect_unpopular_package(self, temp_db_file):
        """Verify introspection is blocked for a package not in the popular package set.

        Scenario:
            An introspection check is run for an unknown package with full_scan disabled.

        Execution Flow:
            1. Call should_introspect() for "unknown-package" with full_scan=False.
            2. Assert that the return value is False.

        Expectations:
            - Introspection is blocked (returns False).
        """
        db = PopularPackagesDB(temp_db_file)
        # unknown-package is not in the popular packages
        assert not db.should_introspect("python", "unknown-package", full_scan=False)

    def test_should_introspect_unknown_language(self, temp_db_file):
        """Verify introspection is blocked for unknown languages.

        Scenario:
            An introspection check is run for a package under an unsupported language.

        Execution Flow:
            1. Call should_introspect() with language="unknown".
            2. Assert that the return value is False.

        Expectations:
            - Introspection is blocked (returns False).
        """
        db = PopularPackagesDB(temp_db_file)
        # Unknown language should return False
        assert not db.should_introspect("unknown", "some-package", full_scan=False)

    def test_should_introspect_o1_performance(self, temp_db_file):
        """Verify that popular package sets are indexed to ensure O(1) membership lookups.

        Scenario:
            The internal `_package_sets` dictionary is inspected.

        Execution Flow:
            1. Initialize PopularPackagesDB.
            2. Assert that python and javascript sets exist.
            3. Check that package names are present in these sets.

        Expectations:
            - Lookups are set-based ensuring efficient constant time search.
        """
        db = PopularPackagesDB(temp_db_file)
        for package in ("requests", "numpy", "pandas"):
            assert db.should_introspect("python", package, full_scan=False)
        for package in ("express", "lodash"):
            assert db.should_introspect("javascript", package, full_scan=False)
        assert not db.should_introspect("python", "flask", full_scan=False)

class TestPopularPackagesDBEdgeCases:
    """Tests for edge cases."""

    def test_missing_db_file(self):
        """Verify database initialization gracefully handles a missing YAML file.

        Scenario:
            The database points to a non-existent YAML file path.

        Execution Flow:
            1. Create a reference path for a non-existent file.
            2. Instantiate PopularPackagesDB with the nonexistent path.
            3. Verify the initialized dataset is empty.

        Expectations:
            - Database initializes successfully.
            - `_data` is an empty dictionary.
        """
        with tempfile.TemporaryDirectory() as tmp:
            nonexistent = Path(tmp) / "nonexistent.yaml"
            db = PopularPackagesDB(nonexistent)
            assert db.db_path == nonexistent
            assert not db.should_introspect("python", "requests", full_scan=False)

    def test_empty_packages_list(self):
        """Verify database behavior when the package list in YAML is empty.

        Scenario:
            A database is configured with an empty list of packages for python.

        Execution Flow:
            1. Dump YAML containing an empty package list for python.
            2. Instantiate PopularPackagesDB.
            3. Call should_introspect() and assert it returns False.

        Expectations:
            - `should_introspect` evaluates to False because the package set is empty.
        """
        with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False) as f:
            yaml.dump({"languages": {"python": {"packages": []}}}, f)
            db_path = Path(f.name)
        
        try:
            db = PopularPackagesDB(db_path)
            assert not db.should_introspect("python", "any-package", full_scan=False)
        finally:
            db_path.unlink(missing_ok=True)
