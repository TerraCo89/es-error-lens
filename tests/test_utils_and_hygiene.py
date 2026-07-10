"""Time-range parsing, demo integrity, and synthetic-data hygiene."""

import json
from datetime import datetime, timezone

import pytest

from es_error_lens.demo import build_incident_corpus
from es_error_lens.server import parse_time_range


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@pytest.mark.parametrize(
    "spec,seconds",
    [("15m", 15 * 60), ("1h", 3600), ("24h", 24 * 3600), ("7d", 7 * 24 * 3600)],
)
def test_parse_time_range_windows(spec, seconds):
    gte, lte = parse_time_range(spec)
    assert (_parse(lte) - _parse(gte)).total_seconds() == pytest.approx(seconds, abs=2)


def test_parse_time_range_unknown_suffix_defaults_to_1h():
    gte, lte = parse_time_range("banana")
    assert (_parse(lte) - _parse(gte)).total_seconds() == pytest.approx(3600, abs=2)


def test_demo_corpus_is_deterministic():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    a = build_incident_corpus(now)
    b = build_incident_corpus(now)
    assert a == b
    assert len(a) > 50


def test_no_real_looking_identifiers_in_demo_corpus():
    """Demo data must stay synthetic: hosts under .example, no real domains/emails."""
    corpus = build_incident_corpus(datetime(2026, 1, 1, tzinfo=timezone.utc))
    blob = json.dumps(corpus).lower()
    for host in {doc["host"]["name"] for doc in corpus}:
        assert host.endswith(".example")
    assert "@" not in blob.replace("@timestamp", "")  # no email addresses
    for real_tld in (".com", ".net", ".org", ".io", ".ai"):
        assert real_tld not in blob
