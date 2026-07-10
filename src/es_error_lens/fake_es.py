"""
FakeElasticsearch — a tiny in-memory Elasticsearch stand-in for offline tests.

Implements just enough of the _search API surface for es-error-lens:
bool queries (must / filter / must_not) with term and range clauses,
@timestamp sorting, terms aggregations with top_hits sub-aggregations,
and date_histogram aggregations with fixed intervals.

Usage:
    fake = FakeElasticsearch(docs)
    set_transport(fake.transport())   # from es_error_lens.server
    # ... every tool now queries the in-memory corpus over "HTTP"
"""

import json
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx

_INTERVALS = {
    "1m": timedelta(minutes=1),
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "1h": timedelta(hours=1),
    "1d": timedelta(days=1),
}


def _parse_ts(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _fmt_ts(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _get_field(doc: dict, path: str):
    """Resolve an ECS dotted field path; a trailing '.keyword' is ignored."""
    if path.endswith(".keyword"):
        path = path[: -len(".keyword")]
    current = doc
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            # '@timestamp' and 'message' live at top level with dots intact
            if path in doc:
                return doc[path]
            return None
        current = current[part]
    return current


class FakeElasticsearch:
    """In-memory ES: pass it a list of ECS documents, mount its transport."""

    def __init__(self, docs: list[dict], cluster_name: str = "fake-es", version: str = "8.99.0"):
        self.docs = docs
        self.cluster_name = cluster_name
        self.version = version

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    # ------------------------------------------------------------------
    # request handling
    # ------------------------------------------------------------------

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/":
            return httpx.Response(
                200,
                json={
                    "name": self.cluster_name,
                    "version": {"number": self.version},
                    "tagline": "You Know, for Search (in memory)",
                },
            )
        if request.method == "POST" and path.endswith("/_search"):
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(200, json=self._search(body))
        return httpx.Response(404, json={"error": f"unhandled route {request.method} {path}"})

    # ------------------------------------------------------------------
    # query engine
    # ------------------------------------------------------------------

    def _search(self, body: dict) -> dict:
        matched = [d for d in self.docs if self._matches(d, body.get("query", {}))]

        # sorting
        for sort_clause in reversed(body.get("sort", [])):
            for field, spec in sort_clause.items():
                reverse = spec.get("order", "asc") == "desc"
                matched.sort(key=lambda d: _get_field(d, field) or "", reverse=reverse)

        size = body.get("size", 10)
        hits = [
            {"_index": "logs-fake", "_score": None, "_source": d}
            for d in matched[:size]
        ]

        response = {
            "took": 1,
            "hits": {"total": {"value": len(matched)}, "hits": hits},
        }

        aggs = body.get("aggs")
        if aggs:
            response["aggregations"] = {
                name: self._aggregate(spec, matched) for name, spec in aggs.items()
            }
        return response

    def _matches(self, doc: dict, query: dict) -> bool:
        if not query:
            return True
        if "bool" in query:
            b = query["bool"]
            return (
                all(self._matches(doc, c) for c in b.get("must", []))
                and all(self._matches(doc, c) for c in b.get("filter", []))
                and not any(self._matches(doc, c) for c in b.get("must_not", []))
            )
        if "term" in query:
            ((field, value),) = query["term"].items()
            return _get_field(doc, field) == value
        if "range" in query:
            ((field, bounds),) = query["range"].items()
            actual = _get_field(doc, field)
            if actual is None:
                return False
            actual_dt = _parse_ts(actual)
            if "gte" in bounds and actual_dt < _parse_ts(bounds["gte"]):
                return False
            if "lte" in bounds and actual_dt > _parse_ts(bounds["lte"]):
                return False
            return True
        raise NotImplementedError(f"FakeElasticsearch: unsupported clause {list(query)}")

    def _aggregate(self, spec: dict, docs: list[dict]) -> dict:
        if "terms" in spec:
            return self._terms_agg(spec, docs)
        if "date_histogram" in spec:
            return self._date_histogram_agg(spec["date_histogram"], docs)
        raise NotImplementedError(f"FakeElasticsearch: unsupported aggregation {list(spec)}")

    def _terms_agg(self, spec: dict, docs: list[dict]) -> dict:
        terms = spec["terms"]
        field = terms["field"]
        min_doc_count = terms.get("min_doc_count", 1)
        size = terms.get("size", 10)

        groups: dict[str, list[dict]] = {}
        for doc in docs:
            value = _get_field(doc, field)
            if value is not None:
                groups.setdefault(value, []).append(doc)

        eligible = [(v, g) for v, g in groups.items() if len(g) >= min_doc_count]
        buckets = []
        for value, group in sorted(eligible, key=lambda kv: -len(kv[1]))[:size]:
            bucket = {"key": value, "doc_count": len(group)}
            for sub_name, sub_spec in spec.get("aggs", {}).items():
                if "top_hits" in sub_spec:
                    top = sub_spec["top_hits"]
                    fields: Optional[list[str]] = top.get("_source")
                    sample = group[0]
                    source = (
                        {f: _nest(f, _get_field(sample, f)) for f in fields if _get_field(sample, f) is not None}
                        if fields
                        else sample
                    )
                    merged: dict = {}
                    for part in source.values() if fields else []:
                        _deep_merge(merged, part)
                    bucket[sub_name] = {
                        "hits": {"hits": [{"_source": merged if fields else sample}]}
                    }
            buckets.append(bucket)
        return {"buckets": buckets}

    def _date_histogram_agg(self, spec: dict, docs: list[dict]) -> dict:
        field = spec["field"]
        interval = _INTERVALS[spec["fixed_interval"]]
        timestamps = sorted(_parse_ts(_get_field(d, field)) for d in docs if _get_field(d, field))
        if not timestamps:
            return {"buckets": []}

        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)

        def floor(dt: datetime) -> datetime:
            return epoch + ((dt - epoch) // interval) * interval

        start, end = floor(timestamps[0]), floor(timestamps[-1])
        counts: dict[datetime, int] = {}
        for ts in timestamps:
            counts[floor(ts)] = counts.get(floor(ts), 0) + 1

        buckets = []
        current = start
        while current <= end:
            buckets.append(
                {
                    "key": int(current.timestamp() * 1000),
                    "key_as_string": _fmt_ts(current),
                    "doc_count": counts.get(current, 0),
                }
            )
            current += interval
        return {"buckets": buckets}


def _nest(path: str, value):
    """Rebuild {'service': {'name': x}} from ('service.name', x)."""
    if path.endswith(".keyword"):
        path = path[: -len(".keyword")]
    if path in ("@timestamp", "message"):
        return {path: value}
    parts = path.split(".")
    result = value
    for part in reversed(parts):
        result = {part: result}
    return result


def _deep_merge(target: dict, incoming: dict) -> None:
    for key, value in incoming.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _deep_merge(target[key], value)
        else:
            target[key] = value
