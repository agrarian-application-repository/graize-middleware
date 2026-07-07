#!/usr/bin/env python3
import asyncio
import logging
import re
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from pydantic_settings import BaseSettings

# ---------------------------------------------------------------------------
# Configuration (set these as environment variables in your .env file)
# ---------------------------------------------------------------------------

class Settings(BaseSettings):
    model_config = {"env_file": ".env"}

    upstream_url: str = "http://192.168.1.2/ingest"
    upstream_health_url: str = "http://192.168.1.2/health"
    upstream_timeout: float = 15.0
    latency_window: int = 100
    icmp_timeout: float = 3.0

settings = Settings()
UPSTREAM_HOST = urlparse(settings.upstream_url).hostname

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("graize-middleware")

# ---------------------------------------------------------------------------
# Latency tracking (satellite channel round-trip time to graize-app)
# ---------------------------------------------------------------------------

_latency_samples: deque[tuple[float, float, bool]] = deque(maxlen=settings.latency_window)


def record_latency(latency_ms: float, success: bool) -> None:
    _latency_samples.append((time.time(), latency_ms, success))


def latency_stats() -> dict:
    total = len(_latency_samples)
    if total == 0:
        return {"count": 0, "success": 0, "failed": 0, "latency_ms": None}

    successes = [s for s in _latency_samples if s[2]]
    failures_count = total - len(successes)
    values = sorted(s[1] for s in successes)

    latency_summary = None
    if values:
        p95_index = min(len(values) - 1, int(round(0.95 * (len(values) - 1))))
        latency_summary = {
            "last": _latency_samples[-1][1],
            "avg": sum(values) / len(values),
            "min": values[0],
            "max": values[-1],
            "p95": values[p95_index],
        }

    return {
        "count": total,
        "success": len(successes),
        "failed": failures_count,
        "latency_ms": latency_summary,
    }


# ---------------------------------------------------------------------------
# ICMP fallback (network-layer reachability check via the system `ping`
# binary, used when the HTTP forward to graize-app fails — distinguishes
# "OpenSAND link down" from "link up but graize-app not deployed/listening")
# ---------------------------------------------------------------------------

_PING_RTT_RE = re.compile(r"time[=<]\s*([\d.]+)\s*ms")


async def ping_host(host: str, timeout: float) -> tuple[bool, float | None]:
    wait_seconds = max(1, int(round(timeout)))
    try:
        proc = await asyncio.create_subprocess_exec(
            "ping", "-c", "1", "-W", str(wait_seconds), host,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=wait_seconds + 1)
    except (FileNotFoundError, OSError, asyncio.TimeoutError) as e:
        logger.warning("ICMP ping to %s could not be run: %s", host, e)
        return False, None

    if proc.returncode != 0:
        return False, None

    match = _PING_RTT_RE.search(stdout.decode(errors="ignore"))
    return True, (float(match.group(1)) if match else None)


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.client = httpx.AsyncClient(timeout=settings.upstream_timeout)
    try:
        yield
    finally:
        await app.state.client.aclose()


app = FastAPI(lifespan=lifespan)

# ---------------------------------------------------------------------------
# Pydantic models (mirrors graize-app's SensorPayload — kept in sync manually
# since the two services live in separate repos with no shared package)
# ---------------------------------------------------------------------------

class SensorPayload(BaseModel):
    recv_time_utc: datetime
    dev_eui: str                                 # EUI string from the collar
    rssi: int | None = None
    spreading_factor: int | None = None
    status_flags: int
    latitude: int                                # already scaled per Location_history schema
    longitude: int                               # already scaled per Location_history schema
    altitude: int | None = None
    temperature: int | None = None
    feature_1: str                               # hex-encoded bytes
    feature_2: str                               # hex-encoded bytes
    crc: int | None = None
    crc_ok: bool | None = None                    # informational only, not persisted


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/")
async def home():
    return {
        "name": "graize-middleware",
        "version": "1.0.0",
        "status": "running",
        "description": "Entry-side forwarder that relays collar telemetry across the "
                        "OpenSAND-emulated satellite link to graize-app, monitoring link latency.",
    }


@app.get("/health")
async def health():
    return {"status": "healthy"}


@app.get("/health/upstream")
async def health_upstream():
    client: httpx.AsyncClient = app.state.client
    t0 = time.perf_counter()
    try:
        resp = await client.get(settings.upstream_health_url)
        latency_ms = (time.perf_counter() - t0) * 1000
        reachable = resp.status_code < 400
        return {
            "reachable": reachable,
            "upstream_status": resp.status_code,
            "latency_ms": latency_ms,
        }
    except httpx.HTTPError as e:
        latency_ms = (time.perf_counter() - t0) * 1000
        logger.error("Upstream health check failed: %s", e)
        return JSONResponse(
            status_code=503,
            content={"reachable": False, "error": str(e), "latency_ms": latency_ms},
        )


@app.get("/metrics")
async def metrics():
    return latency_stats()


@app.post("/ingest")
async def ingest(payload: SensorPayload):
    client: httpx.AsyncClient = app.state.client
    body = payload.model_dump(mode="json")

    t0 = time.perf_counter()
    try:
        resp = await client.post(settings.upstream_url, json=body)
        latency_ms = (time.perf_counter() - t0) * 1000
    except httpx.HTTPError as e:
        latency_ms = (time.perf_counter() - t0) * 1000
        record_latency(latency_ms, success=False)
        icmp_reachable, icmp_latency_ms = await ping_host(UPSTREAM_HOST, settings.icmp_timeout)
        logger.error(
            "FORWARD FAIL | dev_eui=%s latency_ms=%.1f error=%s icmp_reachable=%s icmp_latency_ms=%s",
            payload.dev_eui, latency_ms, e, icmp_reachable, icmp_latency_ms,
        )
        return JSONResponse(
            status_code=504,
            content={
                "detail": "upstream unreachable",
                "latency_ms": latency_ms,
                "icmp_reachable": icmp_reachable,
                "icmp_latency_ms": icmp_latency_ms,
            },
        )

    success = resp.status_code < 400
    record_latency(latency_ms, success=success)
    logger.info(
        "FORWARD | dev_eui=%s upstream_status=%s latency_ms=%.1f",
        payload.dev_eui, resp.status_code, latency_ms,
    )

    try:
        upstream_body = resp.json()
    except ValueError:
        upstream_body = {"raw": resp.text}

    if not success:
        return JSONResponse(status_code=resp.status_code, content=upstream_body)

    upstream_body["link_latency_ms"] = latency_ms
    return JSONResponse(status_code=resp.status_code, content=upstream_body)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=80)
