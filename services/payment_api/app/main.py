"""Independently runnable Synthetic Payment API with fault injection and telemetry."""

import asyncio
import os
import random
import time
import traceback
import uuid
from decimal import Decimal

from fastapi import FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from app.telemetry import TelemetryCollector

APP_ENV = os.getenv("APP_ENV", "development").lower()
ENABLE_ADMIN_ENDPOINTS = os.getenv("ENABLE_ADMIN_ENDPOINTS", "false").lower() == "true"
SERVICE_NAME = "payment-api"

app = FastAPI(title="Synthetic Payment API", version="0.1.0")
telemetry = TelemetryCollector(service_name=SERVICE_NAME)


class FaultConfig(BaseModel):
    """Fault injection configuration."""

    error_rate: float = Field(default=0.0, ge=0.0, le=1.0, description="Probability of HTTP 500 (0-1).")
    latency_ms: int = Field(default=0, ge=0, le=30000, description="Artificial delay in milliseconds.")
    timeout: bool = Field(default=False, description="Simulate request timeout (504).")
    duration_seconds: int = Field(default=60, ge=1, le=300, description="Auto-expiration duration in seconds.")
    fault_name: str | None = Field(
        default=None,
        description="Named code-path fault: null_customer_tier, slow_tax_lookup, bad_currency_threshold, division_by_zero_fee.",
    )


class PaymentCreate(BaseModel):
    """Request payload for creating a payment."""

    amount: Decimal = Field(..., gt=0)
    currency: str = Field(default="USD", min_length=3, max_length=3)
    customer_id: str = Field(..., min_length=1, max_length=64)


class PaymentResponse(BaseModel):
    """Payment resource response."""

    payment_id: str
    amount: Decimal
    currency: str
    customer_id: str
    status: str


_fault_state = FaultConfig()
_fault_expires_at: float | None = None
_payments: dict[str, PaymentResponse] = {}


def _require_admin_enabled() -> None:
    """Reject admin/fault endpoints in production or when disabled."""
    if os.getenv("APP_ENV", APP_ENV).lower() == "production":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Fault injection is disabled in production.",
        )
    if not ENABLE_ADMIN_ENDPOINTS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin endpoints are disabled.",
        )


def _clear_fault_state() -> None:
    """Clear active fault state and expiration."""
    global _fault_expires_at
    _fault_state.error_rate = 0.0
    _fault_state.latency_ms = 0
    _fault_state.timeout = False
    _fault_state.fault_name = None
    _fault_expires_at = None


def _expire_fault_if_needed() -> None:
    """Automatically expire active fault when its duration has elapsed."""
    if _fault_expires_at is not None and time.monotonic() >= _fault_expires_at:
        _clear_fault_state()


@app.middleware("http")
async def telemetry_middleware(request: Request, call_next) -> Response:
    """Record latency, status code, and trace ID for every request."""
    trace_id = request.headers.get("X-Trace-Id", str(uuid.uuid4()))
    start = time.perf_counter()
    response = await call_next(request)
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    if request.url.path != "/metrics" and not request.url.path.startswith("/admin"):
        telemetry.record(
            status_code=response.status_code,
            latency_ms=elapsed_ms,
            trace_id=trace_id,
            path=request.url.path,
        )
    response.headers["X-Trace-Id"] = trace_id
    return response


async def _apply_faults() -> None:
    """Apply configured latency, timeout, or HTTP 500 faults."""
    _expire_fault_if_needed()
    if _fault_state.latency_ms > 0:
        await asyncio.sleep(_fault_state.latency_ms / 1000.0)
    if _fault_state.timeout:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Simulated upstream payment gateway timeout.",
        )
    if _fault_state.error_rate > 0 and random.random() < _fault_state.error_rate:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Simulated payment processing failure.",
        )


@app.get("/")
async def root() -> dict[str, str]:
    """Root endpoint with links to docs, health, and metrics."""
    return {
        "service": SERVICE_NAME,
        "docs": "/docs",
        "health": "/health",
        "metrics": "/metrics",
    }


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> Response:
    """Return empty 204 for browser favicon requests."""
    return Response(status_code=204)


@app.get("/health")
async def health() -> dict[str, str]:
    """Liveness endpoint."""
    return {"status": "healthy", "service": SERVICE_NAME}


async def _execute_named_fault(fault_name: str | None, request_id: str, route: str) -> None:
    """Execute a named code-path fault and emit structured error logs on failure."""
    if not fault_name:
        return
    try:
        if fault_name == "null_customer_tier":
            customer_tier: str | None = None
            _ = customer_tier.upper()  # type: ignore[union-attr]
        elif fault_name == "slow_tax_lookup":
            await asyncio.sleep(0.15)
        elif fault_name == "bad_currency_threshold":
            raise ValueError("Currency threshold misconfigured: max_amount=0")
        elif fault_name == "division_by_zero_fee":
            _ = 100 / 0
    except Exception as exc:
        telemetry.record_log(
            level="ERROR",
            request_id=request_id,
            route=route,
            error_type=type(exc).__name__,
            stack_trace=traceback.format_exc(),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Fault '{fault_name}' triggered: {exc}",
        ) from exc


@app.post("/payments", response_model=PaymentResponse, status_code=status.HTTP_201_CREATED)
async def create_payment(payload: PaymentCreate, request: Request) -> PaymentResponse:
    """Create a synthetic payment."""
    await _apply_faults()
    await _execute_named_fault(
        _fault_state.fault_name,
        request.headers.get("X-Trace-Id", "req-unknown"),
        request.url.path,
    )
    payment_id = f"pay_{uuid.uuid4().hex[:12]}"
    payment = PaymentResponse(
        payment_id=payment_id,
        amount=payload.amount,
        currency=payload.currency.upper(),
        customer_id=payload.customer_id,
        status="succeeded",
    )
    _payments[payment_id] = payment
    return payment


@app.get("/payments/{payment_id}", response_model=PaymentResponse)
async def get_payment(payment_id: str) -> PaymentResponse:
    """Retrieve a synthetic payment by ID."""
    await _apply_faults()
    payment = _payments.get(payment_id)
    if payment is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")
    return payment


@app.get("/admin/status")
async def fault_status() -> dict[str, object]:
    """Return current fault injection status."""
    _require_admin_enabled()
    _expire_fault_if_needed()
    active = bool(
        _fault_state.error_rate > 0
        or _fault_state.latency_ms > 0
        or _fault_state.timeout
        or _fault_state.fault_name
    )
    remaining = (
        max(0, int(_fault_expires_at - time.monotonic()))
        if active and _fault_expires_at is not None
        else 0
    )
    return {
        "active": active,
        "expires_in_seconds": remaining,
        "config": _fault_state.model_dump(),
    }


@app.post("/admin/inject-fault")
async def inject_fault(config: FaultConfig) -> dict[str, object]:
    """Inject faults (requires ENABLE_ADMIN_ENDPOINTS=true and non-production)."""
    global _fault_expires_at
    _require_admin_enabled()
    _fault_state.error_rate = config.error_rate
    _fault_state.latency_ms = config.latency_ms
    _fault_state.timeout = config.timeout
    _fault_state.duration_seconds = config.duration_seconds
    _fault_state.fault_name = config.fault_name
    _fault_expires_at = time.monotonic() + config.duration_seconds
    return {
        "status": "fault_injected",
        "expires_in_seconds": config.duration_seconds,
        "config": _fault_state.model_dump(),
    }


@app.post("/admin/stop")
async def stop_faults() -> dict[str, str]:
    """Immediately stop active fault injection without clearing telemetry."""
    _require_admin_enabled()
    _clear_fault_state()
    return {"status": "stopped"}


@app.post("/admin/reset")
async def reset_faults() -> dict[str, str]:
    """Reset injected faults and telemetry."""
    _require_admin_enabled()
    _clear_fault_state()
    telemetry.reset()
    return {"status": "reset"}


@app.get("/admin/logs")
async def get_logs(limit: int = Query(default=50, ge=1, le=200)) -> dict[str, object]:
    """Return recent structured JSON logs."""
    if not ENABLE_ADMIN_ENDPOINTS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin endpoints are disabled.",
        )
    return {"service": SERVICE_NAME, "logs": telemetry.get_logs(limit=limit)}


@app.get("/metrics", response_class=PlainTextResponse)
async def metrics() -> str:
    """Expose Prometheus-compatible metrics."""
    return telemetry.to_prometheus()
