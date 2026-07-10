"""es-error-lens: an MCP server that gives LLM agents eyes on your Elasticsearch logs."""

from .fake_es import FakeElasticsearch
from .server import (
    analyze_error_trend,
    compare_errors,
    get_error_context,
    get_error_patterns,
    health_check,
    mcp,
    search_errors,
    set_transport,
)

__version__ = "0.1.0"

__all__ = [
    "FakeElasticsearch",
    "analyze_error_trend",
    "compare_errors",
    "get_error_context",
    "get_error_patterns",
    "health_check",
    "mcp",
    "search_errors",
    "set_transport",
]
