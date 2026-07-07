## graize-middleware — OpenSAND entry-side ingest forwarder

FastAPI service that runs on the **Workstation Terminal (Entry)** node of the
AGRARIAN OpenSAND satellite-network testbed. It receives collar telemetry
pushed by Raspberry Pi field gateways over the VPN tunnel, forwards each
reading across the OpenSAND-emulated satellite link (delay/loss/bandwidth)
to `graize-app` on the Workstation Gateway (Exit) node, and measures the
round-trip latency of that link on every forward.

### Node Type
Entry / terminal — sits between the Field Segment (sensors, drones,
Raspberry Pis, laptops behind a VPN tunnel) and the OpenSAND Core. It does
not talk to the database directly; `graize-app` on the far side of the link
owns persistence and classification.

### Application Objective
Expose an HTTP ingest endpoint for Raspberry Pi collar gateways, forward
each validated reading to `graize-app`'s `/ingest`, and report the
satellite-channel round-trip latency for every forward (plus rolling
latency stats via `/metrics`), so the OpenSAND link's emulated delay/loss
behavior can be observed from the application layer.

### Use Case Description
Livestock collars send readings to a Raspberry Pi gateway, which POSTs them
to this service's `/ingest`. This service validates the payload (same
schema `graize-app` expects — no transformation), forwards it across the
OpenSAND-emulated link to `graize-app` at `192.168.1.2`, times the
round trip, and returns `graize-app`'s response augmented with
`link_latency_ms`.

### Use instructions

**Environment variables** (supply via a `.env` file — see `.env.example`):

| Variable | Description | Default |
|---|---|---|
| `UPSTREAM_URL` | `graize-app`'s ingest endpoint, across the OpenSAND link | `http://192.168.1.2/ingest` |
| `UPSTREAM_HEALTH_URL` | `graize-app`'s health endpoint, used for link probing | `http://192.168.1.2/health` |
| `UPSTREAM_TIMEOUT` | Forward timeout in seconds | `15` |
| `LATENCY_WINDOW` | Rolling window size for `/metrics` | `100` |
| `ICMP_TIMEOUT` | Timeout in seconds for the ICMP ping fallback (see below) | `3` |

**Run locally:**

```bash
pip install -r requirements.txt
uvicorn src.app:app --host 0.0.0.0 --port 80
```

**Run with Docker:**

```bash
docker compose up --build
```

or without compose:

```bash
docker build -t graize-middleware .
docker run --rm -p 8080:80 --env-file .env graize-middleware
```

If the container can't route to `graize-app`'s subnet (`192.168.1.X`) from
a bridge network, run with host networking instead (see the comment in
`docker-compose.yml`).

**Endpoints:**

| Method | Path | Description |
|---|---|---|
| `GET` | `/` | Service info |
| `GET` | `/health` | Middleware liveness |
| `GET` | `/health/upstream` | Probes `graize-app`'s `/health` across the satellite link; reports reachability + latency |
| `POST` | `/ingest` | Forwards a sensor payload to `graize-app`'s `/ingest`; response includes `link_latency_ms` |
| `GET` | `/metrics` | Rolling forward stats: count, success/failed, and latency (last/avg/min/max/p95) over the last `LATENCY_WINDOW` forwards |

**Ingest payload:** identical to `graize-app`'s `SensorPayload` schema
(`dev_eui`, `rssi`, `spreading_factor`, `status_flags`, scaled integer
`latitude`/`longitude`, `altitude`, `temperature`, hex-encoded
`feature_1`/`feature_2`, `crc`, `crc_ok`) — this service does not transform
the payload, only validates and forwards it.

**ICMP fallback on forward failure:** if the HTTP POST to `graize-app` fails
(timeout, connection refused, no route), `POST /ingest` pings the upstream
host directly before returning `504`. This tells you whether the OpenSAND
link itself is up (`icmp_reachable: true`, e.g. `graize-app` just isn't
deployed/listening yet) or whether the network path is actually down
(`icmp_reachable: false`):

```json
{
  "detail": "upstream unreachable",
  "latency_ms": 15003.2,
  "icmp_reachable": true,
  "icmp_latency_ms": 11.4
}
```

This relies on the system `ping` binary (installed via `iputils-ping` in the
Docker image) and the container's default `CAP_NET_RAW` capability — no
extra `docker run` flags are needed unless capabilities have been explicitly
dropped.

**Run tests:**

```bash
pytest src/
```
