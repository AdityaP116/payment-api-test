"""Telemetry collection, structured logging, and Prometheus metrics for Payment API."""

import json
import logging
import time
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime, timezone

logger = logging.getLogger("payment_api")


@dataclass
class RequestRecord:
    """Single HTTP request telemetry record."""

    timestamp: float
    status_code: int
    latency_ms: float
    trace_id: str
    path: str


class TelemetryCollector:
    """Thread-safe-enough in-process telemetry collector with Prometheus export."""

    def __init__(self, service_name: str = "payment-api", max_records: int = 1000) -> None:
        self.service_name = service_name
        self.records: deque[RequestRecord] = deque(maxlen=max_records)
        self.logs: deque[dict[str, object]] = deque(maxlen=200)
        self.status_counts: Counter[int] = Counter()
        self.total_requests: int = 0
        self.total_errors: int = 0
        self.total_latency_ms: float = 0.0

    def record_log(
        self,
        *,
        level: str,
        request_id: str,
        route: str,
        error_type: str | None = None,
        stack_trace: str | None = None,
    ) -> None:
        """Append a structured JSON log entry to the bounded ring buffer."""
        entry: dict[str, object] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": level,
            "service_name": self.service_name,
            "request_id": request_id,
            "route": route,
            "error_type": error_type,
            "stack_trace": stack_trace[:1000] if stack_trace else None,
        }
        self.logs.append(entry)
        logger.info(json.dumps(entry))

    def get_logs(self, limit: int = 50) -> list[dict[str, object]]:
        """Return up to `limit` most recent structured log entries."""
        items = list(self.logs)
        return items[-limit:]

    def record(self, status_code: int, latency_ms: float, trace_id: str, path: str) -> None:
        """Record a completed request and emit a structured JSON log."""
        now = time.time()
        self.records.append(
            RequestRecord(
                timestamp=now,
                status_code=status_code,
                latency_ms=latency_ms,
                trace_id=trace_id,
                path=path,
            )
        )
        self.total_requests += 1
        self.status_counts[status_code] += 1
        self.total_latency_ms += latency_ms
        if status_code >= 500:
            self.total_errors += 1

        log_entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "service_name": self.service_name,
            "trace_id": trace_id,
            "path": path,
            "status_code": status_code,
            "latency_ms": round(latency_ms, 2),
        }
        logger.info(json.dumps(log_entry))

    def error_rate(self) -> float:
        """Return overall error rate as a percentage (0.0 - 100.0)."""
        if self.total_requests == 0:
            return 0.0
        return (self.total_errors / self.total_requests) * 100.0

    def avg_latency_ms(self) -> float:
        """Return average request latency in milliseconds."""
        if self.total_requests == 0:
            return 0.0
        return self.total_latency_ms / self.total_requests

    def reset(self) -> None:
        """Reset all collected metrics and logs."""
        self.records.clear()
        self.logs.clear()
        self.status_counts.clear()
        self.total_requests = 0
        self.total_errors = 0
        self.total_latency_ms = 0.0

    def to_prometheus(self) -> str:
        """Render metrics in Prometheus text exposition format."""
        lines = [
            "# HELP http_requests_total Total HTTP requests processed",
            "# TYPE http_requests_total counter",
            f'http_requests_total{{service="{self.service_name}"}} {self.total_requests}',
            "# HELP http_requests_by_status_total HTTP requests by status code",
            "# TYPE http_requests_by_status_total counter",
        ]
        for code, count in sorted(self.status_counts.items()):
            lines.append(
                f'http_requests_by_status_total{{service="{self.service_name}",status="{code}"}} {count}'
            )
        lines.extend(
            [
                "# HELP http_error_rate_percent Current HTTP 5xx error rate percentage",
                "# TYPE http_error_rate_percent gauge",
                f'http_error_rate_percent{{service="{self.service_name}"}} {self.error_rate():.4f}',
                "# HELP http_request_latency_avg_ms Average HTTP request latency in ms",
                "# TYPE http_request_latency_avg_ms gauge",
                f'http_request_latency_avg_ms{{service="{self.service_name}"}} {self.avg_latency_ms():.2f}',
                "# HELP http_request_latency_sum_ms Cumulative sum of HTTP request latencies in ms",
                "# TYPE http_request_latency_sum_ms counter",
                f'http_request_latency_sum_ms{{service="{self.service_name}"}} {self.total_latency_ms:.2f}',
            ]
        )
        return "\n".join(lines) + "\n"
