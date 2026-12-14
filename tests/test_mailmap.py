"""Tests for ISS-041: .mailmap contributor identity hygiene."""

from __future__ import annotations

from pathlib import Path

CANONICAL_NAME = "Mohamed Hussien"
CANONICAL_EMAIL = "Mohamed101hussien@gmail.com"
HISTORICAL_EMAIL = "144645944+xbsdernel@users.noreply.github.com"


def _mailmap_lines() -> list[str]:
    root = Path(__file__).resolve().parent.parent
    text = (root / ".mailmap").read_text(encoding="utf-8")
    return [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")]


def test_mailmap_maps_both_historical_identities():
    lines = _mailmap_lines()
    joined = "\n".join(lines)
    assert CANONICAL_EMAIL in joined
    assert HISTORICAL_EMAIL in joined
    assert any(
        CANONICAL_NAME in line and CANONICAL_EMAIL in line and HISTORICAL_EMAIL in line
        for line in lines
    ), "historical identity must map to the canonical name+email"


def test_mailmap_keeps_canonical_email_mapping():
    assert any(
        CANONICAL_EMAIL in line and line.count(CANONICAL_EMAIL) >= 2 for line in _mailmap_lines()
    )
