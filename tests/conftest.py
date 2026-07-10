"""Shared fixtures: every test runs against FakeElasticsearch, fully offline."""

from datetime import datetime, timedelta, timezone

import pytest

from es_error_lens import FakeElasticsearch, set_transport
from es_error_lens.demo import _doc


@pytest.fixture
def now() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture
def corpus(now):
    """Small handcrafted corpus with known counts.

    Within the last hour:
      - api-gateway: 3x "Upstream timeout" errors (TimeoutError), 1 warn
      - billing:     2x "Invoice render failed" errors (RenderError)
      - api-gateway: traced request "trace-t1": 2 info + 1 error
    Older than 6h:
      - billing:     1x "Invoice render failed" error (outside 1h windows)
    """
    docs = []
    for i in range(3):
        docs.append(_doc(now - timedelta(minutes=10 + i), "api-gateway", "error",
                         "Upstream timeout", error_type="TimeoutError",
                         trace_id=f"trace-gw-{i}"))
    docs.append(_doc(now - timedelta(minutes=15), "api-gateway", "warn",
                     "Retrying upstream call"))
    for i in range(2):
        docs.append(_doc(now - timedelta(minutes=20 + i), "billing", "error",
                         "Invoice render failed", error_type="RenderError",
                         trace_id=f"trace-bill-{i}", host="bill-01.example"))
    docs.append(_doc(now - timedelta(hours=7), "billing", "error",
                     "Invoice render failed", error_type="RenderError",
                     trace_id="trace-bill-old"))

    t0 = now - timedelta(minutes=30)
    docs.append(_doc(t0, "api-gateway", "info", "GET /orders started", trace_id="trace-t1"))
    docs.append(_doc(t0 + timedelta(seconds=1), "api-gateway", "info",
                     "Auth OK for session", trace_id="trace-t1"))
    docs.append(_doc(t0 + timedelta(seconds=3), "api-gateway", "error",
                     "Orders backend unreachable", error_type="ConnectionError",
                     trace_id="trace-t1"))
    return docs


@pytest.fixture(autouse=True)
def fake_es(corpus):
    fake = FakeElasticsearch(corpus)
    set_transport(fake.transport())
    yield fake
    set_transport(None)
