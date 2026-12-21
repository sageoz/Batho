"""ARCH-CLI-006: checksum lookup must fail closed on a missing asset name
instead of accepting the digest of an unrelated asset."""

from __future__ import annotations

import pytest

from batho.install.fetch import SkillsError, _expected_sha256

_DIGEST = "a" * 64


def test_arch_cli_006_missing_filename_in_multi_line_sums_raises() -> None:
    sums = (
        f"{'b' * 64}  batho-skills-batho-1.0.0.tar.gz\n"
        f"{'c' * 64}  install.sh\n"
    )
    with pytest.raises(SkillsError, match="no checksum for batho-skills-1.0.0.tar.gz"):
        _expected_sha256(sums, "batho-skills-1.0.0.tar.gz")


def test_arch_cli_006_matching_asset_returns_its_own_digest() -> None:
    sums = (
        f"{'b' * 64}  batho-skills-batho-1.0.0.tar.gz\n"
        f"{_DIGEST}  *batho-skills-1.0.0.tar.gz\n"
        f"{'c' * 64}  install.sh\n"
    )
    assert _expected_sha256(sums, "batho-skills-1.0.0.tar.gz") == _DIGEST


def test_arch_cli_006_single_line_minimal_sums_still_supported() -> None:
    assert _expected_sha256(f"{_DIGEST}  batho-skills.tar.gz\n", "whatever-name") == _DIGEST


def test_arch_cli_006_single_line_non_hex_digest_rejected() -> None:
    with pytest.raises(SkillsError):
        _expected_sha256("deadbeef  batho-skills.tar.gz\n", "whatever-name")


def test_arch_cli_006_empty_sums_raises() -> None:
    with pytest.raises(SkillsError, match="empty"):
        _expected_sha256("\n\n", "batho-skills.tar.gz")
