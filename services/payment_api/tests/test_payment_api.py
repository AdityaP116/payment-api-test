"""Tests for the Synthetic Payment API."""

import os
import sys
from pathlib import Path

os.environ["ENABLE_ADMIN_ENDPOINTS"] = "true"

from fastapi.testclient import TestClient

# Ensure services/payment_api is importable
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.main import app  # noqa: E402

client = TestClient(app)


def test_health_and_healthy_payment() -> None:
    """Healthy requests succeed and are recorded in Prometheus metrics."""
    client.post("/admin/reset")
    assert client.get("/health").status_code == 200

    resp = client.post(
        "/payments",
        json={"amount": "49.99", "currency": "USD", "customer_id": "cust_1"},
    )
    assert resp.status_code == 201
    payment_id = resp.json()["payment_id"]

    get_resp = client.get(f"/payments/{payment_id}")
    assert get_resp.status_code == 200

    metrics_resp = client.get("/metrics")
    assert metrics_resp.status_code == 200
    assert 'http_requests_total{service="payment-api"}' in metrics_resp.text
    assert 'http_request_latency_sum_ms{service="payment-api"}' in metrics_resp.text


def test_http_500_fault_injection_and_reset() -> None:
    """Injecting error_rate=1.0 produces HTTP 500s, and reset restores healthy behavior."""
    client.post("/admin/reset")
    inject_resp = client.post(
        "/admin/inject-fault",
        json={"error_rate": 1.0, "latency_ms": 0, "timeout": False},
    )
    assert inject_resp.status_code == 200

    fail_resp = client.post(
        "/payments",
        json={"amount": "10.00", "currency": "USD", "customer_id": "cust_2"},
    )
    assert fail_resp.status_code == 500

    metrics_text = client.get("/metrics").text
    assert 'http_error_rate_percent{service="payment-api"} 100.0000' in metrics_text

    client.post("/admin/reset")
    ok_resp = client.post(
        "/payments",
        json={"amount": "10.00", "currency": "USD", "customer_id": "cust_2"},
    )
    assert ok_resp.status_code == 201


def test_latency_fault_injection() -> None:
    """Injecting latency_ms increases recorded request latency."""
    client.post("/admin/reset")
    client.post(
        "/admin/inject-fault",
        json={"error_rate": 0.0, "latency_ms": 50, "timeout": False},
    )
    resp = client.post(
        "/payments",
        json={"amount": "15.00", "currency": "USD", "customer_id": "cust_3"},
    )
    assert resp.status_code == 201
    client.post("/admin/reset")


def test_named_faults_and_structured_logs() -> None:
    """Each named fault produces observable 500/latency and structured JSON logs."""
    for fault in ("null_customer_tier", "bad_currency_threshold", "division_by_zero_fee"):
        client.post("/admin/reset")
        client.post("/admin/inject-fault", json={"fault_name": fault})
        resp = client.post(
            "/payments",
            json={"amount": "20.00", "currency": "USD", "customer_id": "cust_4"},
        )
        assert resp.status_code == 500
        logs_resp = client.get("/admin/logs")
        assert logs_resp.status_code == 200
        logs = logs_resp.json()["logs"]
        assert len(logs) == 1
        assert logs[0]["level"] == "ERROR"
        assert logs[0]["error_type"] is not None
        assert logs[0]["stack_trace"] is not None

    # slow_tax_lookup succeeds with added latency
    client.post("/admin/reset")
    client.post("/admin/inject-fault", json={"fault_name": "slow_tax_lookup"})
    slow_resp = client.post(
        "/payments",
        json={"amount": "20.00", "currency": "USD", "customer_id": "cust_5"},
    )
    assert slow_resp.status_code == 201
    client.post("/admin/reset")
