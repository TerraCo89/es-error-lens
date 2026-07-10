"""
Offline end-to-end demo: es-error-lens against a synthetic incident.

No Elasticsearch, no API keys — mounts FakeElasticsearch with a deterministic
ECS log corpus simulating a small production incident, then walks the tools:
health check, pattern detection, trend analysis, and trace-context lookup.

Run with: es-error-lens-demo
"""

import asyncio
from datetime import datetime, timedelta, timezone

from .fake_es import FakeElasticsearch, _fmt_ts
from .server import (
    analyze_error_trend,
    get_error_context,
    get_error_patterns,
    health_check,
    search_errors,
    set_transport,
)

STACK_INDENT = "\n  at handler()"


def _doc(ts, service, level, message, error_type=None, trace_id=None, host="web-01.example"):
    doc = {
        "@timestamp": _fmt_ts(ts),
        "log": {"level": level},
        "message": message,
        "service": {"name": service},
        "host": {"name": host},
        "process": {"pid": 4242},
    }
    if error_type:
        doc["error"] = {"type": error_type, "stack_trace": f"{error_type}: {message}{STACK_INDENT}"}
    if trace_id:
        doc["trace"] = {"id": trace_id}
    return doc


def build_incident_corpus(now: datetime) -> list[dict]:
    """A synthetic 24h incident, deterministic (no randomness):

    - checkout-api: payment-provider 502s recurring all day (systemic pattern)
    - search-api: query timeouts RAMPING UP over the last 12 hours (the incident)
    - notify-worker: two one-off errors (noise)
    - one traced request: info logs + an error sharing trace id "trace-checkout-7f3a"
    """
    docs: list[dict] = []

    # checkout-api: steady systemic pattern, ~1 per 2h
    for i in range(12):
        docs.append(_doc(
            now - timedelta(hours=23) + timedelta(hours=2 * i),
            "checkout-api", "error",
            "Payment provider returned 502 Bad Gateway",
            error_type="UpstreamHTTPError",
            trace_id=f"trace-pay-{i:04d}",
        ))

    # search-api: escalating timeouts over the last 12h (2 -> 12 per 2h bucket)
    for bucket in range(6):
        per_bucket = 2 + bucket * 2
        for j in range(per_bucket):
            docs.append(_doc(
                now - timedelta(hours=12) + timedelta(hours=2 * bucket, minutes=7 * j),
                "search-api", "error",
                "Search query timed out after 30s",
                error_type="TimeoutError",
                trace_id=f"trace-search-{bucket}{j:03d}",
                host="search-02.example",
            ))

    # notify-worker: one-off noise
    docs.append(_doc(now - timedelta(hours=20), "notify-worker", "error",
                     "Template 'weekly_digest' not found", error_type="TemplateError",
                     trace_id="trace-notify-0001"))
    docs.append(_doc(now - timedelta(hours=5), "notify-worker", "error",
                     "SMTP connection reset by peer", error_type="ConnectionResetError",
                     trace_id="trace-notify-0002"))

    # one fully-traced checkout request for get_error_context
    t0 = now - timedelta(hours=3)
    trace = "trace-checkout-7f3a"
    docs.append(_doc(t0, "checkout-api", "info", "POST /checkout started", trace_id=trace))
    docs.append(_doc(t0 + timedelta(seconds=1), "checkout-api", "info",
                     "Cart validated: 3 items", trace_id=trace))
    docs.append(_doc(t0 + timedelta(seconds=2), "checkout-api", "warn",
                     "Payment provider latency 4100ms exceeds SLO", trace_id=trace))
    docs.append(_doc(t0 + timedelta(seconds=5), "checkout-api", "error",
                     "Payment provider returned 502 Bad Gateway",
                     error_type="UpstreamHTTPError", trace_id=trace))

    return docs


async def run_demo() -> None:
    now = datetime.now(timezone.utc)
    corpus = build_incident_corpus(now)
    set_transport(FakeElasticsearch(corpus).transport())

    print("es-error-lens demo — offline, against FakeElasticsearch")
    print(f"Corpus: {len(corpus)} synthetic ECS log documents, 3 services, 24h window")
    print("=" * 64)

    health = await health_check()
    print(f"\n[health_check]  status={health['status']}  "
          f"cluster={health['cluster_info']['name']} v{health['cluster_info']['version']}")

    errors = await search_errors(time_range="24h", log_level="error", max_results=100)
    print(f"\n[search_errors] {errors['total']} errors across all services in 24h")

    patterns = await get_error_patterns(time_range="24h", min_occurrences=2)
    print(f"\n[get_error_patterns] {len(patterns['patterns'])} recurring patterns "
          f"in {patterns['total_errors']} errors:")
    for p in patterns["patterns"]:
        print(f"  {p['occurrences']:>3}x  [{p['error_type']}] {p['message']}  ({p['service']})")
    print("  error types:", ", ".join(f"{t['type']}={t['count']}" for t in patterns["error_types"]))

    trend = await analyze_error_trend(service="search-api", time_range="24h", interval="1h")
    print(f"\n[analyze_error_trend] search-api: {trend['total_errors']} errors, "
          f"trend={trend['trend'].upper()}")
    print(f"  peak: {trend['peak_error_time']['error_count']} errors at "
          f"{trend['peak_error_time']['timestamp']}")

    context = await get_error_context(trace_id="trace-checkout-7f3a")
    err = context["error"]
    print(f"\n[get_error_context] trace-checkout-7f3a -> [{err['error_type']}] {err['message']}")
    print(f"  {context['total_related']} related logs on the same trace:")
    for log in context["related_logs"]:
        print(f"    {log['level']:<5} {log['message']}")

    print("\nDemo result: OK")
    set_transport(None)


def main() -> None:
    asyncio.run(run_demo())


if __name__ == "__main__":
    main()
