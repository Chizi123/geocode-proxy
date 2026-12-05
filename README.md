# geocode-proxy

A lightweight, zero-dependency Python caching reverse-geocoding proxy for [Dawarich](https://dawarich.app/).

Dawarich points at this service as its Photon server (`PHOTON_API_HOST`). The proxy snaps nearby coordinates onto a configurable grid, caches responses in SQLite, and routes lookups across multiple priority-ordered upstreams (**Photon**, **Geoapify**, and **Nominatim**) with automatic failover and per-upstream rate/quota management.

## Features

- **Photon API interface**: exposes `/reverse` (cached) and `/api` (forward pass-through) in Photon GeoJSON `FeatureCollection` format.
- **Coordinate grid caching**: snaps `lat`/`lon` (and `lng` alias) to `CACHE_PRECISION` decimal places (default `4`, ~11m) in SQLite (`CACHE_DB`).
- **Priority failover**: tries upstreams in priority order (`0` = highest) and automatically fails over on cooldowns, daily quota exhaustion, HTTP errors (`401`/`402`/`403`/`429`/`5xx`), invalid JSON, or timeouts/network errors.
- **Multi-provider translation**: translates requests and responses for `photon`, `geoapify`, and `nominatim` into Photon GeoJSON `FeatureCollection` before caching.
- **Dawarich-friendly cooldowns**: returns `HTTP 429` with `Retry-After` when all upstreams are cooling down or out of daily quota.
- **Zero external dependencies**: uses only the Python standard library.

## Endpoints

| Endpoint | Description |
| --- | --- |
| `GET /reverse?lat=..&lon=..[&lang=..&limit=..]` | Cached reverse geocoding (`X-Cache: HIT\|MISS`, `X-Upstream`) |
| `GET /api?q=..[&lang=..&limit=..]` | Forward geocoding pass-through with failover |
| `GET /status` or `GET /health` | Overall status (`ok`, `degraded`, `blocked`), cache count, and per-upstream quota/counters |

## Configuration

### Multi-Upstream JSON (`UPSTREAMS_FILE` / `UPSTREAMS`)

Copy [upstreams.example.json](upstreams.example.json) to `upstreams.json` and set `UPSTREAMS_FILE=/path/to/upstreams.json` (or pass the JSON array directly in `UPSTREAMS`).

```json
[
  {
    "name": "chibigeo",
    "url": "https://app.chibigeo.com/v1/photon",
    "type": "photon",
    "priority": 0,
    "api_key_file": "/run/secrets/chibigeo_api_key",
    "daily_limit": 2400,
    "rps": 5
  },
  {
    "name": "geoapify",
    "url": "https://api.geoapify.com/v1/geocode",
    "type": "geoapify",
    "priority": 1,
    "api_key_file": "/run/secrets/geoapify_api_key",
    "daily_limit": 3000,
    "rps": 5
  },
  {
    "name": "komoot-photon",
    "url": "https://photon.komoot.io",
    "type": "photon",
    "priority": 2,
    "daily_limit": 0,
    "rps": 1
  },
  {
    "name": "nominatim",
    "url": "https://nominatim.openstreetmap.org",
    "type": "nominatim",
    "priority": 3,
    "daily_limit": 0,
    "rps": 1,
    "user_agent": "dawarich-geocoder-proxy/2 (contact@example.com)"
  }
]
```

#### Upstream Fields

| Field | Default | Description |
| --- | --- | --- |
| `url` | *(required)* | Base URL of the upstream service |
| `name` | hostname | Unique identifier shown in `/status` and `X-Upstream` |
| `type` | `"photon"` | `"photon"`, `"geoapify"`, or `"nominatim"` |
| `priority` | list index | Lower number = higher priority |
| `enabled` | `true` | Set `false` to disable without removing |
| `api_key` | `""` | Literal API key |
| `api_key_env` | `""` | Environment variable name containing the API key |
| `api_key_file` | `""` | File path containing the API key (recommended for containers/NixOS) |
| `api_key_header` | `"X-Api-Key"` | Header name when sending key as a header |
| `api_key_param` | `""` (`"apiKey"` for Geoapify) | Query parameter name when sending key in URL |
| `daily_limit` | `DAILY_LIMIT` (`2400`) | Max calls per UTC day (`0` = unlimited) |
| `rps` | `UPSTREAM_RPS` (`5`) | Max requests per second to this upstream |
| `timeout` | `UPSTREAM_TIMEOUT` (`4`) | Request timeout in seconds |
| `block_seconds` | `BLOCK_SECONDS` (`900`) | Cooldown duration on `401`/`402`/`403`/`429` |
| `user_agent` | `dawarich-geocoder-proxy/2` | Custom `User-Agent` (recommended for Nominatim) |

### Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `PORT` | `2322` | Listen port |
| `CACHE_DB` | `/data/cache.sqlite3` | SQLite database path |
| `CACHE_PRECISION` | `4` | Decimal places for coordinate grid snapping |
| `CACHE_TTL_SECONDS` | `0` | Cache TTL in seconds (`0` = never expire) |
| `UPSTREAMS_FILE` / `CONFIG_FILE` | `""` | Path to JSON upstreams config file |
| `UPSTREAMS` | `""` | JSON upstreams array or comma-separated Photon URLs |
| `UPSTREAM_URL` | `https://app.chibigeo.com/v1/photon` | Single-upstream fallback URL |
| `PHOTON_API_KEY` | `""` | Single-upstream fallback API key |

## Running

### Local

```bash
UPSTREAMS_FILE=./upstreams.json CACHE_DB=./cache.sqlite3 python3 geocoder-proxy.py
```

### Docker / Podman

```bash
cp upstreams.example.json upstreams.json
# edit upstreams.json with your API keys
docker compose up -d --build
# or: podman compose up -d --build
```

## Tests

```bash
python3 -m unittest -v test_geocoder_proxy.py
```
