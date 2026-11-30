"""
Test that the local OTel collector is reachable and traces flow through to LangSmith.

Prerequisites:
  - scripts/run_otel_collector.sh is running
  - LANGSMITH_API_KEY is set (in secrets.env or env)

Run:
  python tests/app/test_otel.py
  # or
  pytest tests/app/test_otel.py -s

Traces land in the "test" LangSmith project.
"""

import os
import time

import pytest
import requests
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

COLLECTOR_ENDPOINT = (
    os.getenv("TEST_OTEL_COLLECTOR_ENDPOINT", "http://localhost:4318").rstrip("/")
    + "/v1/traces"
)

LANGSMITH_PROJECT = "test"
pytestmark = [pytest.mark.integration, pytest.mark.network]


def _make_provider() -> TracerProvider:
    provider = TracerProvider(
        resource=Resource.create(
            {
                "service.name": os.getenv("OTEL_SERVICE_NAME", "sciencehands-test"),
                "service.version": "0.0.0",
                "deployment.environment": "test",
            }
        )
    )
    exporter = OTLPSpanExporter(endpoint=COLLECTOR_ENDPOINT, timeout=10)
    provider.add_span_processor(BatchSpanProcessor(exporter))
    return provider


def test_collector_reachable():
    """Collector responds to an HTTP probe on the traces endpoint."""
    try:
        resp = requests.post(
            COLLECTOR_ENDPOINT,
            headers={"Content-Type": "application/x-protobuf"},
            data=b"",
            timeout=5,
        )
    except requests.exceptions.ConnectionError as e:
        pytest.skip(
            f"OTel collector unavailable at {COLLECTOR_ENDPOINT}; "
            f"start scripts/run_otel_collector.sh to run this test ({e})"
        )

    # Collector returns 400 for an empty/invalid body — that's fine, it means it's up.
    assert resp.status_code in (200, 400), (
        f"Unexpected status {resp.status_code} from collector. "
        f"Body: {resp.text[:300]}"
    )
    print(f"\nCollector reachable at {COLLECTOR_ENDPOINT} — status {resp.status_code}")


def test_export_trace_through_collector():
    """Export a parent+child span through the local collector to LangSmith project 'test'."""
    if not os.getenv("LANGSMITH_API_KEY"):
        pytest.skip("LANGSMITH_API_KEY is required for OTel export integration test")

    try:
        requests.post(
            COLLECTOR_ENDPOINT,
            headers={"Content-Type": "application/x-protobuf"},
            data=b"",
            timeout=5,
        )
    except requests.exceptions.ConnectionError as e:
        pytest.skip(
            f"OTel collector unavailable at {COLLECTOR_ENDPOINT}; "
            f"start scripts/run_otel_collector.sh to run this test ({e})"
        )

    provider = _make_provider()
    tracer = provider.get_tracer("sciencehands.test_otel")

    with tracer.start_as_current_span("test.otel.root") as root:
        root.set_attribute("langsmith.project", LANGSMITH_PROJECT)
        root.set_attribute("langsmith.trace.name", "sciencehands OTEL smoke test")
        root.set_attribute("langsmith.span.kind", "chain")
        root.set_attribute("langsmith.metadata.source", "test_otel.py")
        root.set_attribute("test.timestamp", int(time.time()))
        root.set_attribute("input", '{"message": "otel smoke test"}')

        with tracer.start_as_current_span("test.otel.child") as child:
            child.set_attribute("langsmith.project", LANGSMITH_PROJECT)
            child.set_attribute("langsmith.span.kind", "tool")
            child.set_attribute("child.step", "verify-pipeline")
            time.sleep(0.05)

        root.set_attribute("output", '{"status": "ok"}')

    ok = provider.force_flush(timeout_millis=15000)
    assert ok, "force_flush returned False — spans may not have been exported"
    print(
        f"\nTrace exported to {COLLECTOR_ENDPOINT} (LangSmith project: '{LANGSMITH_PROJECT}')"
    )
    print("Check: https://langsmith.stratus.nlr.gov/o/default/projects/p/test")

