"""
es-error-lens — an MCP server that gives LLM agents eyes on your Elasticsearch logs.

Provides tools for querying Elasticsearch to analyze error patterns,
trends, and root causes from ECS-format application logs.

Architecture:
- FastMCP 2.0 server, Elasticsearch via plain HTTP REST (no ES client dependency)
- Expects ECS (Elastic Common Schema) log documents: @timestamp, log.level,
  message, service.name, error.type, error.stack_trace, trace.id, host.name
- Transport-injectable HTTP layer, so the whole server runs offline against
  the bundled FakeElasticsearch (see fake_es.py) for tests and the demo

Usage:
    es-error-lens                                        # stdio (Claude Desktop / Claude Code)
    es-error-lens --transport streamable-http --port 8080   # HTTP clients

    # With bearer-token authentication on HTTP:
    export MCP_REQUIRE_AUTH=true
    export MCP_AUTH_TOKEN=your-secret-token
    es-error-lens --transport streamable-http --port 8080

Configuration (environment):
    ELASTICSEARCH_URL   Elasticsearch endpoint (default: http://localhost:9200)
    ES_INDEX_PATTERN    Index pattern to search (default: logs-*)
    MCP_REQUIRE_AUTH    Require bearer auth on HTTP transport (default: false)
    MCP_AUTH_TOKEN      The bearer token (required if MCP_REQUIRE_AUTH=true)
"""

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

import httpx
from dotenv import load_dotenv
from fastmcp import FastMCP


class AuthenticationError(Exception):
    """Raised when authentication fails."""


load_dotenv()

ELASTICSEARCH_URL = os.getenv("ELASTICSEARCH_URL", "http://localhost:9200")
INDEX_PATTERN = os.getenv("ES_INDEX_PATTERN", "logs-*")

MCP_AUTH_TOKEN = os.getenv("MCP_AUTH_TOKEN")
REQUIRE_AUTH = os.getenv("MCP_REQUIRE_AUTH", "false").lower() == "true"

mcp = FastMCP(
    name="es-error-lens",
    instructions="Elasticsearch integration for error analysis and pattern detection",
)

# ============================================================================
# HTTP layer (transport-injectable so tests/demo run offline)
# ============================================================================

_transport: Optional[httpx.AsyncBaseTransport] = None


def set_transport(transport: Optional[httpx.AsyncBaseTransport]) -> None:
    """Inject an httpx transport (e.g. FakeElasticsearch().transport()).

    Pass None to restore real HTTP.
    """
    global _transport
    _transport = transport


def _client(timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout, transport=_transport)


# ============================================================================
# Authentication (HTTP transport only)
# ============================================================================

def authenticate_request(headers: dict) -> bool:
    """Validate Bearer token authentication.

    Raises AuthenticationError when auth is required and the header is
    missing, malformed, or wrong.
    """
    if not REQUIRE_AUTH:
        return True

    if not MCP_AUTH_TOKEN:
        raise AuthenticationError("Server misconfigured: MCP_AUTH_TOKEN not set")

    auth_header = headers.get("authorization", "")
    if not auth_header:
        raise AuthenticationError("Missing Authorization header")
    if not auth_header.startswith("Bearer "):
        raise AuthenticationError("Invalid Authorization header format. Expected: Bearer <token>")
    if auth_header[7:] != MCP_AUTH_TOKEN:
        raise AuthenticationError("Invalid authentication token")
    return True


# ============================================================================
# Utilities
# ============================================================================

def parse_time_range(time_range: str) -> tuple[str, str]:
    """Parse a relative time range ("15m", "1h", "24h", "7d") to (gte, lte)
    ISO-8601 UTC strings. Unknown suffixes default to 1 hour."""
    now = datetime.now(timezone.utc)

    if time_range.endswith("m"):
        delta = timedelta(minutes=int(time_range[:-1]))
    elif time_range.endswith("h"):
        delta = timedelta(hours=int(time_range[:-1]))
    elif time_range.endswith("d"):
        delta = timedelta(days=int(time_range[:-1]))
    else:
        delta = timedelta(hours=1)

    fmt = lambda dt: dt.isoformat().replace("+00:00", "Z")  # noqa: E731
    return fmt(now - delta), fmt(now)


async def query_elasticsearch(query: dict, index: str = INDEX_PATTERN) -> dict:
    """Execute an Elasticsearch _search via the HTTP REST API."""
    url = f"{ELASTICSEARCH_URL}/{index}/_search"

    async with _client(timeout=30.0) as client:
        try:
            response = await client.post(url, json=query)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPError as e:
            return {
                "error": str(e),
                "status": "failed",
                "message": f"Elasticsearch query failed: {e}",
            }


def format_error_result(hit: dict) -> dict:
    """Format an Elasticsearch hit as a flat, user-friendly error object."""
    source = hit.get("_source", {})

    return {
        "timestamp": source.get("@timestamp"),
        "level": source.get("log", {}).get("level", "unknown"),
        "message": source.get("message", ""),
        "service": source.get("service", {}).get("name", "unknown"),
        "trace_id": source.get("trace", {}).get("id"),
        "host": source.get("host", {}).get("name"),
        "process_pid": source.get("process", {}).get("pid"),
        "error_type": source.get("error", {}).get("type"),
        "error_stack_trace": source.get("error", {}).get("stack_trace"),
        "index": hit.get("_index"),
        "score": hit.get("_score"),
    }


# ============================================================================
# Tools
# ============================================================================

async def search_errors(
    time_range: str = "1h",
    service: Optional[str] = None,
    log_level: Literal["error", "warn", "info", "debug", "all"] = "error",
    max_results: int = 100,
) -> dict:
    """
    Search for errors in Elasticsearch logs.

    Args:
        time_range: Time range to search (e.g., "15m", "1h", "24h", "7d")
        service: Service name to filter by (e.g., "checkout-api")
        log_level: Log level to filter by ("error", "warn", "info", "debug", "all")
        max_results: Maximum number of results to return (default: 100)

    Returns:
        Dictionary with:
        - total: Total number of matching log entries
        - errors: List of formatted error objects (newest first)
        - time_range: Queried time range
        - query_time_ms: Query execution time

    Example:
        search_errors(time_range="24h", service="checkout-api", log_level="error")
    """
    gte, lte = parse_time_range(time_range)

    query = {
        "size": max_results,
        "sort": [{"@timestamp": {"order": "desc"}}],
        "query": {
            "bool": {
                "must": [{"range": {"@timestamp": {"gte": gte, "lte": lte}}}],
                "filter": [],
            }
        },
    }

    if service:
        query["query"]["bool"]["filter"].append({"term": {"service.name": service}})
    if log_level != "all":
        query["query"]["bool"]["filter"].append({"term": {"log.level": log_level}})

    result = await query_elasticsearch(query)
    if "error" in result:
        return result

    hits = result.get("hits", {}).get("hits", [])
    errors = [format_error_result(hit) for hit in hits]

    return {
        "total": result.get("hits", {}).get("total", {}).get("value", 0),
        "errors": errors,
        "time_range": {"gte": gte, "lte": lte},
        "query_time_ms": result.get("took", 0),
    }


async def get_error_patterns(
    time_range: str = "24h",
    service: Optional[str] = None,
    min_occurrences: int = 2,
    max_patterns: int = 20,
) -> dict:
    """
    Detect recurring error patterns by aggregating similar error messages.

    Groups errors by message and identifies the most common patterns —
    useful for separating systemic issues from one-off errors.

    Args:
        time_range: Time range to analyze (e.g., "15m", "1h", "24h", "7d")
        service: Service name to filter by (optional)
        min_occurrences: Minimum occurrences to be considered a pattern
        max_patterns: Maximum number of patterns to return

    Returns:
        Dictionary with:
        - total_errors: Total number of errors analyzed
        - patterns: List of error patterns with occurrence counts and a sample
        - error_types: Error-type breakdown (e.g. TimeoutError: 40)
        - time_range: Analyzed time range

    Example:
        get_error_patterns(time_range="7d", service="checkout-api", min_occurrences=5)
    """
    gte, lte = parse_time_range(time_range)

    query = {
        "size": 0,
        "query": {
            "bool": {
                "must": [
                    {"range": {"@timestamp": {"gte": gte, "lte": lte}}},
                    {"term": {"log.level": "error"}},
                ],
                "filter": [],
            }
        },
        "aggs": {
            "error_patterns": {
                "terms": {
                    "field": "message.keyword",
                    "size": max_patterns * 2,
                    "min_doc_count": min_occurrences,
                },
                "aggs": {
                    "sample_errors": {
                        "top_hits": {
                            "size": 1,
                            "_source": ["@timestamp", "service.name", "error.type", "trace.id"],
                        }
                    }
                },
            },
            "error_types": {"terms": {"field": "error.type.keyword", "size": 10}},
        },
    }

    if service:
        query["query"]["bool"]["filter"].append({"term": {"service.name": service}})

    result = await query_elasticsearch(query)
    if "error" in result:
        return result

    patterns = []
    for bucket in result.get("aggregations", {}).get("error_patterns", {}).get("buckets", [])[:max_patterns]:
        sample = bucket.get("sample_errors", {}).get("hits", {}).get("hits", [{}])[0].get("_source", {})
        patterns.append(
            {
                "message": bucket.get("key"),
                "occurrences": bucket.get("doc_count"),
                "error_type": sample.get("error", {}).get("type"),
                "service": sample.get("service", {}).get("name"),
                "last_seen": sample.get("@timestamp"),
                "sample_trace_id": sample.get("trace", {}).get("id"),
            }
        )

    error_types = [
        {"type": bucket.get("key"), "count": bucket.get("doc_count")}
        for bucket in result.get("aggregations", {}).get("error_types", {}).get("buckets", [])
    ]

    return {
        "total_errors": result.get("hits", {}).get("total", {}).get("value", 0),
        "patterns": patterns,
        "error_types": error_types,
        "time_range": {"gte": gte, "lte": lte},
        "query_time_ms": result.get("took", 0),
    }


async def get_error_context(trace_id: str, include_related: bool = True) -> dict:
    """
    Get full context for an error using its trace ID (correlation ID).

    Retrieves the error and all related logs sharing the same trace ID,
    providing complete request context for debugging.

    Args:
        trace_id: The trace/correlation ID to search for
        include_related: Also return non-error logs with the same trace ID

    Returns:
        Dictionary with:
        - error: The error log entry (newest if several)
        - related_logs: Chronological logs with the same trace ID
        - total_related: Count of related log entries

    Example:
        get_error_context(trace_id="abc-123-def-456")
    """
    query = {
        "size": 1,
        "sort": [{"@timestamp": {"order": "desc"}}],
        "query": {
            "bool": {
                "must": [
                    {"term": {"trace.id.keyword": trace_id}},
                    {"term": {"log.level": "error"}},
                ]
            }
        },
    }

    error_result = await query_elasticsearch(query)
    if "error" in error_result:
        return error_result

    error_hits = error_result.get("hits", {}).get("hits", [])
    if not error_hits:
        return {"error": None, "message": f"No error found with trace_id: {trace_id}"}

    error = format_error_result(error_hits[0])

    related_logs = []
    if include_related:
        related_query = {
            "size": 100,
            "sort": [{"@timestamp": {"order": "asc"}}],
            "query": {
                "bool": {
                    "must": [{"term": {"trace.id.keyword": trace_id}}],
                    "must_not": [{"term": {"log.level": "error"}}],
                }
            },
        }
        related_result = await query_elasticsearch(related_query)
        if "error" not in related_result:
            related_hits = related_result.get("hits", {}).get("hits", [])
            related_logs = [format_error_result(hit) for hit in related_hits]

    return {"error": error, "related_logs": related_logs, "total_related": len(related_logs)}


async def analyze_error_trend(
    service: str,
    time_range: str = "24h",
    interval: Literal["1m", "5m", "15m", "1h", "1d"] = "1h",
) -> dict:
    """
    Analyze error rate trends over time for a service.

    Builds a time-series histogram of error counts to identify spikes,
    patterns, and direction of travel.

    Args:
        service: Service name to analyze (e.g., "checkout-api")
        time_range: Time range to analyze (e.g., "24h", "7d", "30d")
        interval: Histogram bucket interval ("1m", "5m", "15m", "1h", "1d")

    Returns:
        Dictionary with:
        - service: Service name
        - total_errors: Total errors in the time range
        - histogram: Time-series data points
        - peak_error_time: Bucket with the highest error count
        - trend: "increasing", "decreasing", "stable", or "insufficient_data"

    Example:
        analyze_error_trend(service="checkout-api", time_range="7d", interval="1h")
    """
    gte, lte = parse_time_range(time_range)

    query = {
        "size": 0,
        "query": {
            "bool": {
                "must": [
                    {"range": {"@timestamp": {"gte": gte, "lte": lte}}},
                    {"term": {"service.name": service}},
                    {"term": {"log.level": "error"}},
                ]
            }
        },
        "aggs": {
            "errors_over_time": {
                "date_histogram": {
                    "field": "@timestamp",
                    "fixed_interval": interval,
                    "min_doc_count": 0,
                }
            }
        },
    }

    result = await query_elasticsearch(query)
    if "error" in result:
        return result

    buckets = result.get("aggregations", {}).get("errors_over_time", {}).get("buckets", [])
    histogram = [
        {"timestamp": b.get("key_as_string", b.get("key")), "error_count": b.get("doc_count")}
        for b in buckets
    ]

    peak = max(histogram, key=lambda x: x["error_count"]) if histogram else None

    if len(histogram) >= 4:
        mid = len(histogram) // 2
        first_half_avg = sum(h["error_count"] for h in histogram[:mid]) / mid
        second_half_avg = sum(h["error_count"] for h in histogram[mid:]) / (len(histogram) - mid)
        if second_half_avg > first_half_avg * 1.2:
            trend = "increasing"
        elif second_half_avg < first_half_avg * 0.8:
            trend = "decreasing"
        else:
            trend = "stable"
    else:
        trend = "insufficient_data"

    return {
        "service": service,
        "total_errors": result.get("hits", {}).get("total", {}).get("value", 0),
        "histogram": histogram,
        "peak_error_time": peak,
        "trend": trend,
        "time_range": {"gte": gte, "lte": lte},
        "interval": interval,
    }


async def compare_errors(trace_id_1: str, trace_id_2: str) -> dict:
    """
    Compare two errors to find similarities and differences.

    Useful for judging whether two failures are related or share a root cause.

    Args:
        trace_id_1: First error's trace ID
        trace_id_2: Second error's trace ID

    Returns:
        Dictionary with:
        - error_1 / error_2: The two error objects
        - similarities: Attributes with matching values
        - differences: Attributes that differ
        - likely_related: Heuristic verdict

    Example:
        compare_errors(trace_id_1="abc-123", trace_id_2="def-456")
    """
    error1_result = await get_error_context(trace_id_1, include_related=False)
    error2_result = await get_error_context(trace_id_2, include_related=False)

    if error1_result.get("error") is None or error2_result.get("error") is None:
        return {
            "error": "One or both errors not found",
            "error_1": error1_result.get("error"),
            "error_2": error2_result.get("error"),
        }

    error1 = error1_result["error"]
    error2 = error2_result["error"]

    similarities = {}
    differences = {}

    for key in ["service", "error_type", "level", "host"]:
        val1, val2 = error1.get(key), error2.get(key)
        if val1 == val2 and val1 is not None:
            similarities[key] = val1
        elif val1 != val2:
            differences[key] = {"error_1": val1, "error_2": val2}

    msg1 = error1.get("message", "")
    msg2 = error2.get("message", "")
    if msg1 == msg2:
        similarities["message_match"] = "exact"
    elif any(word in msg2 for word in msg1.split()[:3]):
        similarities["message_match"] = "partial"
    else:
        similarities["message_match"] = "none"

    return {
        "error_1": error1,
        "error_2": error2,
        "similarities": similarities,
        "differences": differences,
        "likely_related": len(similarities) > len(differences),
    }


async def health_check() -> dict:
    """
    Check Elasticsearch connection health.

    Returns:
        Dictionary with:
        - status: "healthy" or "unhealthy"
        - elasticsearch_url: Configured Elasticsearch URL
        - cluster_info: Cluster name/version (when healthy)
    """
    url = f"{ELASTICSEARCH_URL}/"

    async with _client(timeout=10.0) as client:
        try:
            response = await client.get(url)
            response.raise_for_status()
            cluster_info = response.json()
            return {
                "status": "healthy",
                "elasticsearch_url": ELASTICSEARCH_URL,
                "cluster_info": {
                    "name": cluster_info.get("name"),
                    "version": cluster_info.get("version", {}).get("number"),
                    "tagline": cluster_info.get("tagline"),
                },
            }
        except httpx.HTTPError as e:
            return {
                "status": "unhealthy",
                "elasticsearch_url": ELASTICSEARCH_URL,
                "error": str(e),
            }


# Register tools with the MCP server (kept as plain functions above so the
# test suite and demo can call them directly).
for _fn in (search_errors, get_error_patterns, get_error_context,
            analyze_error_trend, compare_errors, health_check):
    mcp.tool(_fn)


# ============================================================================
# Main
# ============================================================================

def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="es-error-lens MCP server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="Transport protocol (default: stdio; use streamable-http for HTTP clients)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Host for HTTP server")
    parser.add_argument("--port", type=int, default=8080, help="Port for HTTP server")
    args = parser.parse_args()

    print("Starting es-error-lens MCP server")
    print(f"Transport: {args.transport}")
    print(f"Elasticsearch: {ELASTICSEARCH_URL} (index pattern: {INDEX_PATTERN})")

    if args.transport == "streamable-http":
        print(f"HTTP server: http://{args.host}:{args.port}/mcp")
        if REQUIRE_AUTH:
            if MCP_AUTH_TOKEN:
                print("Authentication: ENABLED (Bearer token required)")
            else:
                print("WARNING: MCP_REQUIRE_AUTH=true but MCP_AUTH_TOKEN not set!")
        else:
            print("Authentication: DISABLED (development mode)")
        mcp.run(transport=args.transport, host=args.host, port=args.port)
    else:
        mcp.run(transport=args.transport)


if __name__ == "__main__":
    main()
