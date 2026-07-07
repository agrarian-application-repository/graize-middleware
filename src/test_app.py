import httpx
import pytest
from fastapi.testclient import TestClient

import app as app_module
from app import app, settings

SAMPLE_PAYLOAD = {
    "recv_time_utc": "2026-06-25T09:15:00Z",
    "dev_eui": "AA:BB:CC:DD:EE:FF",
    "rssi": -80,
    "spreading_factor": 7,
    "status_flags": 0,
    "latitude": 445200000,
    "longitude": 891000000,
    "altitude": 120,
    "temperature": 386,
    "feature_1": "010203040506",
    "feature_2": "060504030201",
    "crc": 1234,
    "crc_ok": True,
}


@pytest.fixture(autouse=True)
def reset_latency_samples():
    app_module._latency_samples.clear()
    yield
    app_module._latency_samples.clear()


@pytest.fixture
def client_with_upstream():
    """TestClient whose outbound httpx client is mocked, so tests never hit the network."""
    def _make(handler):
        transport = httpx.MockTransport(handler)
        with TestClient(app) as client:
            # lifespan already created app.state.client on startup; swap it for a mocked one
            app.state.client = httpx.AsyncClient(transport=transport, timeout=settings.upstream_timeout)
            yield client

    return _make


def test_health():
    with TestClient(app) as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "healthy"}


def test_ingest_forwards_and_reports_latency(client_with_upstream):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == settings.upstream_url
        return httpx.Response(202, json={"status": "accepted", "dev_eui": "AA:BB:CC:DD:EE:FF"})

    for client in client_with_upstream(handler):
        resp = client.post("/ingest", json=SAMPLE_PAYLOAD)

    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "accepted"
    assert "link_latency_ms" in body
    assert body["link_latency_ms"] >= 0


def test_ingest_propagates_upstream_error(client_with_upstream):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"detail": "db error"})

    for client in client_with_upstream(handler):
        resp = client.post("/ingest", json=SAMPLE_PAYLOAD)

    assert resp.status_code == 500
    assert resp.json() == {"detail": "db error"}


def test_ingest_timeout_returns_504_with_icmp_reachable(client_with_upstream, monkeypatch):
    async def fake_ping(host, timeout):
        return True, 12.3

    monkeypatch.setattr(app_module, "ping_host", fake_ping)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("connection timed out")

    for client in client_with_upstream(handler):
        resp = client.post("/ingest", json=SAMPLE_PAYLOAD)

    assert resp.status_code == 504
    body = resp.json()
    assert body["detail"] == "upstream unreachable"
    assert "latency_ms" in body
    assert body["icmp_reachable"] is True
    assert body["icmp_latency_ms"] == 12.3


def test_ingest_timeout_returns_504_with_icmp_unreachable(client_with_upstream, monkeypatch):
    async def fake_ping(host, timeout):
        return False, None

    monkeypatch.setattr(app_module, "ping_host", fake_ping)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("connection timed out")

    for client in client_with_upstream(handler):
        resp = client.post("/ingest", json=SAMPLE_PAYLOAD)

    assert resp.status_code == 504
    body = resp.json()
    assert body["icmp_reachable"] is False
    assert body["icmp_latency_ms"] is None


def test_metrics_reflect_recorded_samples(client_with_upstream):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(202, json={"status": "accepted"})

    for client in client_with_upstream(handler):
        client.post("/ingest", json=SAMPLE_PAYLOAD)
        client.post("/ingest", json=SAMPLE_PAYLOAD)
        metrics_resp = client.get("/metrics")

    body = metrics_resp.json()
    assert body["count"] == 2
    assert body["success"] == 2
    assert body["failed"] == 0
    assert body["latency_ms"]["last"] >= 0


def test_health_upstream_reachable(client_with_upstream):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == settings.upstream_health_url
        return httpx.Response(200, json={"status": "healthy"})

    for client in client_with_upstream(handler):
        resp = client.get("/health/upstream")

    body = resp.json()
    assert body["reachable"] is True
    assert body["upstream_status"] == 200
    assert "latency_ms" in body


def test_health_upstream_unreachable(client_with_upstream):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host")

    for client in client_with_upstream(handler):
        resp = client.get("/health/upstream")

    assert resp.status_code == 503
    body = resp.json()
    assert body["reachable"] is False
