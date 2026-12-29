"""Structured JSON logging and lightweight Prometheus metrics registry."""

from __future__ import annotations

import json
import logging
from collections import Counter
from datetime import datetime, timezone
from typing import Any


class JsonLogFormatter(logging.Formatter):
    """Formats logs as single-line JSON for log aggregation (ELK/Loki/SLS)."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(json_format: bool = False) -> None:
    """Configure root logging: human-readable in dev, structured JSON in non-dev."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    handler = logging.StreamHandler()
    if json_format:
        handler.setFormatter(JsonLogFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s")
        )
    root.handlers.clear()
    root.addHandler(handler)


class MetricsRegistry:
    """In-process Prometheus exposition metrics (zero external dependency)."""

    def __init__(self) -> None:
        self.http_requests: Counter[tuple[str, str, int]] = Counter()
        self.http_latency_ms_sum: float = 0.0
        self.http_latency_ms_count: int = 0
        self.rate_limit_rejected: int = 0
        self.agent_tasks_completed: Counter[str] = Counter()

    def record_http_request(
        self, method: str, path: str, status_code: int, latency_ms: float
    ) -> None:
        self.http_requests[(method, path, status_code)] += 1
        self.http_latency_ms_sum += latency_ms
        self.http_latency_ms_count += 1

    def inc_rate_limit_rejected(self) -> None:
        self.rate_limit_rejected += 1

    def inc_agent_task(self, status: str) -> None:
        self.agent_tasks_completed[status] += 1

    def render_prometheus(self, sandbox_stats: Any | None = None) -> str:
        """Render metrics in standard Prometheus text exposition format (v0.0.4)."""
        lines = [
            "# HELP tracefix_http_requests_total Total HTTP requests handled.",
            "# TYPE tracefix_http_requests_total counter",
        ]
        for (method, path, status), count in sorted(self.http_requests.items()):
            lines.append(
                f'tracefix_http_requests_total{{method="{method}",path="{path}",status="{status}"}} {count}'
            )

        lines.extend(
            [
                "# HELP tracefix_http_request_duration_ms_sum Cumulative HTTP request duration in ms.",
                "# TYPE tracefix_http_request_duration_ms_sum counter",
                f"tracefix_http_request_duration_ms_sum {round(self.http_latency_ms_sum, 2)}",
                "# HELP tracefix_http_request_duration_ms_count Total measured HTTP requests.",
                "# TYPE tracefix_http_request_duration_ms_count counter",
                f"tracefix_http_request_duration_ms_count {self.http_latency_ms_count}",
                "# HELP tracefix_rate_limit_rejected_total Requests rejected with HTTP 429.",
                "# TYPE tracefix_rate_limit_rejected_total counter",
                f"tracefix_rate_limit_rejected_total {self.rate_limit_rejected}",
            ]
        )

        lines.extend(
            [
                "# HELP tracefix_agent_tasks_total Agent/sandbox task outcomes by terminal status.",
                "# TYPE tracefix_agent_tasks_total counter",
            ]
        )
        for status, count in sorted(self.agent_tasks_completed.items()):
            lines.append(f'tracefix_agent_tasks_total{{status="{status}"}} {count}')

        if sandbox_stats is not None:
            for name in ("reset_ok", "reset_failed", "tainted_replacements"):
                metric = f"tracefix_sandbox_{name}_total"
                lines.extend([f"# TYPE {metric} counter", f"{metric} {getattr(sandbox_stats, name)}"])
            lines.extend(
                [
                    "# HELP tracefix_sandbox_idle_containers Idle containers currently in pool.",
                    "# TYPE tracefix_sandbox_idle_containers gauge",
                    f"tracefix_sandbox_idle_containers {sandbox_stats.current_idle}",
                    "# HELP tracefix_sandbox_busy_containers Busy containers currently executing.",
                    "# TYPE tracefix_sandbox_busy_containers gauge",
                    f"tracefix_sandbox_busy_containers {sandbox_stats.current_busy}",
                ]
            )

        return "\n".join(lines) + "\n"
