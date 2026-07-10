"""Tool behavior against the handcrafted corpus (see conftest for counts)."""

import pytest

from es_error_lens import (
    analyze_error_trend,
    compare_errors,
    get_error_context,
    get_error_patterns,
    health_check,
    search_errors,
)

pytestmark = pytest.mark.asyncio


async def test_search_errors_filters_by_level_and_window():
    result = await search_errors(time_range="1h", log_level="error")
    # 3 gateway timeouts + 2 billing renders + 1 traced error; the 7h-old one excluded
    assert result["total"] == 6
    assert all(e["level"] == "error" for e in result["errors"])


async def test_search_errors_service_filter():
    result = await search_errors(time_range="1h", service="billing", log_level="error")
    assert result["total"] == 2
    assert {e["service"] for e in result["errors"]} == {"billing"}


async def test_search_errors_all_levels_includes_warn_and_info():
    result = await search_errors(time_range="1h", log_level="all")
    assert result["total"] == 9  # 6 errors + 1 warn + 2 info


async def test_search_errors_newest_first_and_max_results():
    result = await search_errors(time_range="1h", log_level="error", max_results=2)
    assert len(result["errors"]) == 2
    assert result["total"] == 6  # total unaffected by page size
    timestamps = [e["timestamp"] for e in result["errors"]]
    assert timestamps == sorted(timestamps, reverse=True)


async def test_get_error_patterns_groups_and_thresholds():
    result = await get_error_patterns(time_range="1h", min_occurrences=2)
    messages = {p["message"]: p["occurrences"] for p in result["patterns"]}
    assert messages == {"Upstream timeout": 3, "Invoice render failed": 2}
    # the singleton "Orders backend unreachable" is below min_occurrences
    types = {t["type"]: t["count"] for t in result["error_types"]}
    assert types["TimeoutError"] == 3


async def test_get_error_patterns_carries_sample_metadata():
    result = await get_error_patterns(time_range="1h", min_occurrences=2)
    top = result["patterns"][0]
    assert top["message"] == "Upstream timeout"
    assert top["error_type"] == "TimeoutError"
    assert top["service"] == "api-gateway"
    assert top["sample_trace_id"].startswith("trace-gw-")


async def test_get_error_context_returns_error_and_chronological_related():
    result = await get_error_context(trace_id="trace-t1")
    assert result["error"]["error_type"] == "ConnectionError"
    assert result["total_related"] == 2
    messages = [log["message"] for log in result["related_logs"]]
    assert messages == ["GET /orders started", "Auth OK for session"]


async def test_get_error_context_unknown_trace():
    result = await get_error_context(trace_id="trace-does-not-exist")
    assert result["error"] is None
    assert "No error found" in result["message"]


async def test_analyze_error_trend_counts_and_peak():
    result = await analyze_error_trend(service="api-gateway", time_range="1h", interval="15m")
    assert result["service"] == "api-gateway"
    assert result["total_errors"] == 4  # 3 timeouts + 1 traced error
    assert sum(b["error_count"] for b in result["histogram"]) == 4
    assert result["peak_error_time"]["error_count"] >= 1


async def test_analyze_error_trend_detects_increase(now):
    # escalating errors: 1 in the first half-window, 6 in the second
    from datetime import timedelta
    from es_error_lens import FakeElasticsearch, set_transport
    from es_error_lens.demo import _doc

    docs = [_doc(now - timedelta(minutes=55), "spiky", "error", "boom", error_type="Boom")]
    for i in range(6):
        docs.append(_doc(now - timedelta(minutes=20 - i), "spiky", "error", "boom",
                         error_type="Boom"))
    set_transport(FakeElasticsearch(docs).transport())

    result = await analyze_error_trend(service="spiky", time_range="1h", interval="5m")
    assert result["trend"] == "increasing"


async def test_compare_errors_related_pair():
    result = await compare_errors(trace_id_1="trace-gw-0", trace_id_2="trace-gw-1")
    assert result["similarities"]["service"] == "api-gateway"
    assert result["similarities"]["error_type"] == "TimeoutError"
    assert result["similarities"]["message_match"] == "exact"
    assert result["likely_related"] is True


async def test_compare_errors_unrelated_pair():
    result = await compare_errors(trace_id_1="trace-gw-0", trace_id_2="trace-bill-0")
    assert "service" in result["differences"]
    assert result["similarities"]["message_match"] == "none"


async def test_compare_errors_missing_trace():
    result = await compare_errors(trace_id_1="trace-gw-0", trace_id_2="nope")
    assert result["error"] == "One or both errors not found"


async def test_health_check_healthy():
    result = await health_check()
    assert result["status"] == "healthy"
    assert result["cluster_info"]["name"] == "fake-es"


async def test_health_check_unreachable():
    import httpx
    from es_error_lens import set_transport

    def refuse(request):
        raise httpx.ConnectError("connection refused")

    set_transport(httpx.MockTransport(refuse))
    result = await health_check()
    assert result["status"] == "unhealthy"
    assert "error" in result
