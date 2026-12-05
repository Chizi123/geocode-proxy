#!/usr/bin/env python3
"""Photon-compatible caching proxy for reverse geocoding with priority failover.

Dawarich points at this service instead of an upstream Photon server. The proxy
collapses nearby coordinates onto a grid before it talks upstream, so a backlog
of hundreds of thousands of points becomes a few thousand upstream lookups. It
supports multiple priority-ordered reverse geocoding upstreams (Photon,
Geoapify, or Nominatim) and automatically fails over to lower-priority services
when a higher-priority upstream hits its daily quota, rate-limits, errors, or
times out.

When all upstreams are cooling down or out of daily quota, the proxy returns
HTTP 429 with Retry-After, which Dawarich understands as "cool down" rather than
"retry this point forever".

Endpoints:
  GET /reverse?lat=..&lon=..[&lang=..&limit=..]  cached reverse geocoding
  GET /api?q=..                                   forward pass-through
  GET /status | /health                           health, quota, and counters

Only the Python standard library is used, so the container needs nothing
beyond a Python interpreter and a CA bundle.
"""

from __future__ import annotations

import gzip
import json
import os
import signal
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "2"

DB_PATH = os.environ.get("CACHE_DB", "/data/cache.sqlite3")
PRECISION = int(os.environ.get("CACHE_PRECISION", "4"))
DEFAULT_UPSTREAM_URL = os.environ.get("UPSTREAM_URL", "https://app.chibigeo.com/v1/photon").rstrip("/")
DEFAULT_API_KEY = os.environ.get("PHOTON_API_KEY", "")
DEFAULT_DAILY_LIMIT = int(os.environ.get("DAILY_LIMIT", "2400"))
DEFAULT_RPS = float(os.environ.get("UPSTREAM_RPS", "5"))
DEFAULT_TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "4"))
DEFAULT_BLOCK_SECONDS = int(os.environ.get("BLOCK_SECONDS", "900"))
CACHE_TTL_SECONDS = int(os.environ.get("CACHE_TTL_SECONDS", "0"))
PORT = int(os.environ.get("PORT", "2322"))

_stats_lock = threading.Lock()
_stats = {
    "hits": 0,
    "misses": 0,
    "upstream_calls": 0,
    "upstream_errors": 0,
    "failovers": 0,
    "rejected_quota": 0,
}

_upstreams: list[Upstream] = []


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{stamp} {message}", flush=True)


def bump(name: str, amount: int = 1) -> None:
    with _stats_lock:
        _stats[name] = _stats.get(name, 0) + amount


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db() -> None:
    parent = os.path.dirname(DB_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with connect() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS cache ("
            " key TEXT PRIMARY KEY,"
            " body TEXT NOT NULL,"
            " created_at INTEGER NOT NULL"
            ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS upstream_quota ("
            " day TEXT NOT NULL,"
            " upstream TEXT NOT NULL,"
            " used INTEGER NOT NULL,"
            " PRIMARY KEY (day, upstream)"
            ")"
        )
        conn.commit()


def utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def seconds_until_utc_midnight() -> int:
    now = datetime.now(timezone.utc)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((tomorrow - now).total_seconds()))


def cache_get(key: str) -> str | None:
    with connect() as conn:
        row = conn.execute("SELECT body, created_at FROM cache WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    if CACHE_TTL_SECONDS > 0 and time.time() - int(row[1]) > CACHE_TTL_SECONDS:
        return None
    return row[0]


def cache_put(key: str, body: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO cache(key, body, created_at) VALUES(?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET body = excluded.body, created_at = excluded.created_at",
            (key, body, int(time.time())),
        )
        conn.commit()


def cache_count() -> int:
    with connect() as conn:
        row = conn.execute("SELECT COUNT(*) FROM cache").fetchone()
    return int(row[0]) if row else 0


def canonical_params(query: str) -> dict[str, str]:
    """Return the request parameters with coordinates snapped to the cache grid."""
    parsed = urllib.parse.parse_qs(query, keep_blank_values=True)
    flat = {key: values[-1] for key, values in parsed.items()}
    if "lng" in flat and "lon" not in flat:
        flat["lon"] = flat.pop("lng")
    for key in ("lat", "lon"):
        if key in flat:
            try:
                flat[key] = f"{round(float(flat[key]), PRECISION):.{PRECISION}f}"
            except (TypeError, ValueError):
                pass
    return flat


def cache_key(path: str, params: dict[str, str]) -> str:
    ordered = urllib.parse.urlencode(sorted(params.items()))
    return f"{path}?{ordered}"


def _nominatim_item_to_feature(item: dict) -> dict:
    """Convert a single Nominatim jsonv2 object into a Photon GeoJSON Feature."""
    address = item.get("address") or {}
    osm_type_map = {"node": "N", "way": "W", "relation": "R"}
    raw_osm_type = str(item.get("osm_type", "")).lower()

    city = (
        address.get("city")
        or address.get("town")
        or address.get("village")
        or address.get("municipality")
        or address.get("hamlet")
    )
    street = address.get("road") or address.get("pedestrian") or address.get("footway")
    name = item.get("name") or address.get("amenity") or address.get("building") or street or city

    props = {
        "osm_id": item.get("osm_id"),
        "osm_type": osm_type_map.get(raw_osm_type, raw_osm_type[:1].upper()),
        "osm_key": item.get("category"),
        "osm_value": item.get("type"),
        "type": item.get("addresstype") or item.get("type"),
        "name": name,
        "housenumber": address.get("house_number"),
        "street": street,
        "postcode": address.get("postcode"),
        "city": city,
        "county": address.get("county"),
        "state": address.get("state"),
        "country": address.get("country"),
        "countrycode": (address.get("country_code") or "").upper() or None,
    }
    props = {k: v for k, v in props.items() if v is not None and v != ""}

    lon = float(item.get("lon", 0.0))
    lat = float(item.get("lat", 0.0))
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [lon, lat]},
        "properties": props,
    }


def nominatim_to_photon(text: str) -> str:
    """Translate Nominatim jsonv2 response JSON into Photon FeatureCollection JSON."""
    data = json.loads(text)
    if isinstance(data, dict) and data.get("type") == "FeatureCollection":
        return text
    if isinstance(data, dict) and "error" in data and "lat" not in data:
        return json.dumps({"type": "FeatureCollection", "features": []}, separators=(",", ":"))
    items = data if isinstance(data, list) else [data]
    features = [_nominatim_item_to_feature(item) for item in items if isinstance(item, dict) and "lat" in item and "lon" in item]
    return json.dumps({"type": "FeatureCollection", "features": features}, separators=(",", ":"))


def _geoapify_props_to_photon(raw: dict) -> dict:
    """Normalize Geoapify feature properties into Photon-compatible properties."""
    datasource = raw.get("datasource") or {}
    osm_raw = datasource.get("raw") or {}
    osm_type_map = {"node": "N", "way": "W", "relation": "R", "N": "N", "W": "W", "R": "R"}
    raw_osm_type = str(osm_raw.get("osm_type", "")).strip()
    city = raw.get("city") or raw.get("town") or raw.get("village") or raw.get("municipality")
    props = {
        "osm_id": osm_raw.get("osm_id"),
        "osm_type": osm_type_map.get(raw_osm_type, osm_type_map.get(raw_osm_type.lower())),
        "type": raw.get("result_type"),
        "name": raw.get("name") or raw.get("address_line1") or raw.get("street") or city,
        "housenumber": raw.get("housenumber"),
        "street": raw.get("street"),
        "postcode": raw.get("postcode"),
        "city": city,
        "county": raw.get("county"),
        "state": raw.get("state"),
        "country": raw.get("country"),
        "countrycode": (raw.get("country_code") or "").upper() or None,
    }
    return {k: v for k, v in props.items() if v is not None and v != ""}


def geoapify_to_photon(text: str) -> str:
    """Translate Geoapify GeoJSON or JSON response into Photon FeatureCollection JSON."""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("unexpected Geoapify payload")

    features: list[dict] = []
    if data.get("type") == "FeatureCollection":
        for feat in data.get("features") or []:
            if not isinstance(feat, dict):
                continue
            geom = feat.get("geometry") or {}
            coords = geom.get("coordinates")
            props = _geoapify_props_to_photon(feat.get("properties") or {})
            if isinstance(coords, list) and len(coords) >= 2:
                features.append({
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [float(coords[0]), float(coords[1])]},
                    "properties": props,
                })
    elif isinstance(data.get("results"), list):
        for item in data["results"]:
            if not isinstance(item, dict) or "lat" not in item or "lon" not in item:
                continue
            features.append({
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [float(item["lon"]), float(item["lat"])]},
                "properties": _geoapify_props_to_photon(item),
            })
    else:
        raise ValueError("unexpected Geoapify response structure")

    return json.dumps({"type": "FeatureCollection", "features": features}, separators=(",", ":"))


@dataclass
class Upstream:
    name: str
    url: str
    priority: int = 0
    kind: str = "photon"  # "photon" or "nominatim"
    api_key: str = ""
    api_key_header: str = "X-Api-Key"
    api_key_param: str = ""
    daily_limit: int = DEFAULT_DAILY_LIMIT
    rps: float = DEFAULT_RPS
    timeout: float = DEFAULT_TIMEOUT
    block_seconds: int = DEFAULT_BLOCK_SECONDS
    user_agent: str = ""

    _rate_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _quota_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _state_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _next_slot: float = field(default=0.0, repr=False)
    _blocked_until: float = field(default=0.0, repr=False)
    _last_error: str = field(default="", repr=False)
    calls: int = field(default=0, repr=False)
    successes: int = field(default=0, repr=False)
    errors: int = field(default=0, repr=False)

    def __post_init__(self) -> None:
        self.url = self.url.rstrip("/")
        self.kind = self.kind.lower().strip() or "photon"
        if self.kind not in ("photon", "nominatim", "geoapify"):
            raise ValueError(f"unsupported upstream type {self.kind!r} for {self.name!r}")
        if self.kind == "geoapify" and self.api_key and not self.api_key_param:
            self.api_key_param = "apiKey"

    def quota_used(self) -> int:
        with connect() as conn:
            row = conn.execute(
                "SELECT used FROM upstream_quota WHERE day = ? AND upstream = ?",
                (utc_day(), self.name),
            ).fetchone()
        return int(row[0]) if row else 0

    def take_quota_slot(self) -> bool:
        """Reserve one upstream slot for today. daily_limit <= 0 means unlimited."""
        if self.daily_limit <= 0:
            return True
        with self._quota_lock:
            used = self.quota_used()
            if used >= self.daily_limit:
                return False
            with connect() as conn:
                conn.execute(
                    "INSERT INTO upstream_quota(day, upstream, used) VALUES(?, ?, 1)"
                    " ON CONFLICT(day, upstream) DO UPDATE SET used = used + 1",
                    (utc_day(), self.name),
                )
                conn.commit()
        return True

    def reserve_slot(self) -> None:
        """Pace calls to this upstream without holding a lock while sleeping."""
        if self.rps <= 0:
            return
        interval = 1.0 / max(self.rps, 0.1)
        with self._rate_lock:
            now = time.monotonic()
            slot = max(self._next_slot, now)
            self._next_slot = slot + interval
        delay = slot - time.monotonic()
        if delay > 0:
            time.sleep(delay)

    def blocked_for(self) -> int:
        with self._state_lock:
            remaining = self._blocked_until - time.time()
        return int(remaining) + 1 if remaining > 0 else 0

    def block(self, seconds: int) -> None:
        with self._state_lock:
            self._blocked_until = max(self._blocked_until, time.time() + max(seconds, 1))

    def mark_error(self, message: str) -> None:
        with self._state_lock:
            self._last_error = message
            self.errors += 1
        bump("upstream_errors")

    def mark_success(self) -> None:
        with self._state_lock:
            self.successes += 1

    def record_call(self) -> None:
        with self._state_lock:
            self.calls += 1
        bump("upstream_calls")

    def build_request(self, path: str, params: dict[str, str]) -> urllib.request.Request:
        query_params = dict(params)
        if self.kind == "nominatim":
            endpoint = "/reverse" if path == "/reverse" else "/search"
            nom_params: dict[str, str] = {"format": "jsonv2", "addressdetails": "1"}
            if path == "/reverse":
                nom_params["lat"] = query_params["lat"]
                nom_params["lon"] = query_params["lon"]
            else:
                nom_params["q"] = query_params["q"]
                if "limit" in query_params:
                    nom_params["limit"] = query_params["limit"]
            if "lang" in query_params:
                nom_params["accept-language"] = query_params["lang"]
            query_params = nom_params
        elif self.kind == "geoapify":
            endpoint = "/reverse" if path == "/reverse" else "/search"
            geo_params: dict[str, str] = {}
            if path == "/reverse":
                geo_params["lat"] = query_params["lat"]
                geo_params["lon"] = query_params["lon"]
            else:
                geo_params["text"] = query_params["q"]
            if "lang" in query_params:
                geo_params["lang"] = query_params["lang"]
            if "limit" in query_params:
                geo_params["limit"] = query_params["limit"]
            query_params = geo_params
        else:
            endpoint = path

        if self.api_key and self.api_key_param:
            query_params[self.api_key_param] = self.api_key

        url = f"{self.url}{endpoint}?{urllib.parse.urlencode(query_params)}"
        headers = {
            "User-Agent": self.user_agent or f"dawarich-geocoder-proxy/{VERSION}",
            "Accept": "application/json",
        }
        if self.api_key and not self.api_key_param:
            headers[self.api_key_header] = self.api_key

        return urllib.request.Request(url, headers=headers)

    def fetch(self, path: str, params: dict[str, str]) -> tuple[int, bytes, dict[str, str]]:
        request = self.build_request(path, params)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read()
                response_headers = dict(response.headers)
                if response.headers.get("Content-Encoding", "").lower() == "gzip":
                    body = gzip.decompress(body)
                return response.status, body, response_headers
        except urllib.error.HTTPError as error:
            body = error.read()
            if error.headers.get("Content-Encoding", "").lower() == "gzip":
                body = gzip.decompress(body)
            return error.code, body, dict(error.headers)
        except Exception as error:  # network, TLS, timeout
            self.mark_error(str(error))
            return 0, str(error).encode(), {}

    def status_dict(self) -> dict:
        retry_after = self.blocked_for()
        with self._state_lock:
            return {
                "name": self.name,
                "url": self.url,
                "type": self.kind,
                "priority": self.priority,
                "status": "ok" if retry_after == 0 else "blocked",
                "daily_limit": self.daily_limit,
                "used_today": self.quota_used(),
                "blocked_for_seconds": retry_after,
                "calls": self.calls,
                "successes": self.successes,
                "errors": self.errors,
                "last_error": self._last_error,
            }


def _default_name(url: str, index: int, seen: set[str]) -> str:
    host = urllib.parse.urlsplit(url).hostname or f"upstream-{index + 1}"
    candidate = host
    suffix = 2
    while candidate in seen:
        candidate = f"{host}-{suffix}"
        suffix += 1
    seen.add(candidate)
    return candidate


def _parse_upstream_entries(raw: object) -> list[dict]:
    if isinstance(raw, dict) and "upstreams" in raw:
        raw = raw["upstreams"]
    if not isinstance(raw, list):
        raise ValueError("upstreams configuration must be a JSON list or an object with 'upstreams'")
    return [item for item in raw if isinstance(item, dict)]


def _resolve_api_key(item: dict, name: str) -> str:
    direct = str(item.get("api_key", "")).strip()
    if direct:
        return direct
    env_name = str(item.get("api_key_env", "")).strip()
    if env_name:
        return os.environ.get(env_name, "").strip()
    file_path = str(item.get("api_key_file", "")).strip()
    if file_path:
        try:
            with open(file_path, "r", encoding="utf-8") as fh:
                return fh.read().strip()
        except OSError as err:
            log(f"warning: upstream={name} could not read api_key_file={file_path}: {err}")
    return ""


def load_upstreams() -> list[Upstream]:
    """Load priority-ordered upstreams from UPSTREAMS_FILE, UPSTREAMS, or legacy env vars."""
    entries: list[dict] = []
    upstreams_file = os.environ.get("UPSTREAMS_FILE", "").strip() or os.environ.get("CONFIG_FILE", "").strip()
    upstreams_env = os.environ.get("UPSTREAMS", "").strip()

    if upstreams_file:
        with open(upstreams_file, "r", encoding="utf-8") as fh:
            entries = _parse_upstream_entries(json.load(fh))
    elif upstreams_env:
        if upstreams_env.startswith("[") or upstreams_env.startswith("{"):
            entries = _parse_upstream_entries(json.loads(upstreams_env))
        else:
            urls = [u.strip() for u in upstreams_env.split(",") if u.strip()]
            entries = [{"url": u, "priority": idx} for idx, u in enumerate(urls)]
    else:
        entries = [
            {
                "name": os.environ.get("UPSTREAM_NAME", "").strip() or None,
                "url": DEFAULT_UPSTREAM_URL,
                "api_key": DEFAULT_API_KEY,
                "daily_limit": DEFAULT_DAILY_LIMIT,
                "rps": DEFAULT_RPS,
                "timeout": DEFAULT_TIMEOUT,
                "block_seconds": DEFAULT_BLOCK_SECONDS,
                "priority": 0,
            }
        ]

    seen_names: set[str] = set()
    parsed: list[tuple[int, int, Upstream]] = []
    for idx, item in enumerate(entries):
        if item.get("enabled", True) is False:
            continue
        url = str(item.get("url", "")).strip()
        if not url:
            raise ValueError(f"upstream entry at index {idx} is missing 'url'")
        raw_name = item.get("name")
        if raw_name:
            name = str(raw_name).strip()
            if name in seen_names:
                raise ValueError(f"duplicate upstream name: {name!r}")
            seen_names.add(name)
        else:
            name = _default_name(url, idx, seen_names)

        priority = int(item.get("priority", idx))
        upstream = Upstream(
            name=name,
            url=url,
            priority=priority,
            kind=str(item.get("type", "photon")),
            api_key=_resolve_api_key(item, name),
            api_key_header=str(item.get("api_key_header", "X-Api-Key")),
            api_key_param=str(item.get("api_key_param", "")),
            daily_limit=int(item.get("daily_limit", DEFAULT_DAILY_LIMIT)),
            rps=float(item.get("rps", DEFAULT_RPS)),
            timeout=float(item.get("timeout", DEFAULT_TIMEOUT)),
            block_seconds=int(item.get("block_seconds", DEFAULT_BLOCK_SECONDS)),
            user_agent=str(item.get("user_agent", "")),
        )
        parsed.append((priority, idx, upstream))

    if not parsed:
        raise ValueError("no enabled upstreams configured")

    parsed.sort(key=lambda entry: (entry[0], entry[1]))
    return [entry[2] for entry in parsed]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"dawarich-geocoder-proxy/{VERSION}"

    def log_message(self, fmt: str, *args) -> None:
        log(f"{self.address_string()} {fmt % args}")

    def send_body(
        self,
        status: int,
        body: bytes,
        content_type: str = "application/json",
        extra: dict[str, str] | None = None,
    ) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_json(self, status: int, payload: dict, extra: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode()
        self.send_body(status, body, "application/json", extra)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path in ("/status", "/health"):
            self.handle_status()
        elif parsed.path in ("/reverse", "/api"):
            self.handle_geocode(parsed)
        else:
            self.send_json(404, {"error": "not found"})

    def handle_status(self) -> None:
        upstream_statuses = [u.status_dict() for u in _upstreams]
        available = [u for u in upstream_statuses if u["status"] == "ok"]
        if not available:
            overall = "blocked"
        elif len(available) < len(upstream_statuses):
            overall = "degraded"
        else:
            overall = "ok"

        primary = upstream_statuses[0] if upstream_statuses else {}
        payload = {
            "status": overall,
            "version": VERSION,
            "cache_entries": cache_count(),
            "cache_precision": PRECISION,
            "upstreams": upstream_statuses,
            "stats": dict(_stats),
            "last_error": primary.get("last_error", ""),
        }
        self.send_json(200, payload)

    def handle_geocode(self, parsed: urllib.parse.SplitResult) -> None:
        params = canonical_params(parsed.query)
        path = parsed.path
        is_reverse = path == "/reverse"

        if is_reverse and ("lat" not in params or "lon" not in params):
            self.send_json(400, {"error": "lat and lon are required"})
            return
        if path == "/api" and not params.get("q"):
            self.send_json(400, {"error": "q is required"})
            return

        key = cache_key(path, params)
        cached = cache_get(key)
        if cached is not None:
            bump("hits")
            self.send_body(200, cached.encode(), extra={"X-Cache": "HIT"})
            return

        bump("misses")
        min_retry_after: int | None = None
        any_server_error = False

        for idx, upstream in enumerate(_upstreams):
            if idx > 0:
                bump("failovers")

            retry_after = upstream.blocked_for()
            if retry_after > 0:
                min_retry_after = retry_after if min_retry_after is None else min(min_retry_after, retry_after)
                continue

            if not upstream.take_quota_slot():
                wait = seconds_until_utc_midnight()
                upstream.block(wait)
                upstream.mark_error("daily upstream quota reached")
                log(f"upstream={upstream.name} daily quota reached; failing over")
                min_retry_after = wait if min_retry_after is None else min(min_retry_after, wait)
                continue

            upstream.reserve_slot()
            upstream.record_call()
            status, body, headers = upstream.fetch(path, params)

            if status == 200:
                text = body.decode("utf-8", "replace")
                try:
                    if upstream.kind == "nominatim":
                        text = nominatim_to_photon(text)
                    elif upstream.kind == "geoapify":
                        text = geoapify_to_photon(text)
                    else:
                        json.loads(text)
                except (ValueError, TypeError):
                    upstream.mark_error("upstream returned invalid JSON")
                    log(f"upstream={upstream.name} returned invalid JSON; failing over")
                    any_server_error = True
                    continue

                if is_reverse:
                    cache_put(key, text)
                upstream.mark_success()
                self.send_body(
                    200,
                    text.encode(),
                    "application/json",
                    {"X-Cache": "MISS", "X-Upstream": upstream.name},
                )
                return

            if status in (401, 402, 403, 429):
                wait = upstream.block_seconds
                retry_header = headers.get("Retry-After", "")
                if retry_header.isdigit():
                    wait = max(int(retry_header), 60)
                upstream.block(wait)
                upstream.mark_error(f"upstream refused lookup with HTTP {status}")
                log(f"upstream={upstream.name} HTTP {status}; cooling down {wait}s and failing over")
                min_retry_after = wait if min_retry_after is None else min(min_retry_after, wait)
                continue

            if status == 0:
                log(f"upstream={upstream.name} unreachable; failing over")
            else:
                upstream.mark_error(f"upstream returned HTTP {status}")
                log(f"upstream={upstream.name} HTTP {status}; failing over")
            any_server_error = True

        if min_retry_after is not None and not any_server_error:
            bump("rejected_quota")
            self.send_json(
                429,
                {"error": "all upstream geocoders are cooling down", "retry_after": min_retry_after},
                {"Retry-After": str(min_retry_after)},
            )
            return

        self.send_json(502, {"error": "all upstream geocoders failed"})


def main() -> int:
    global _upstreams
    _upstreams = load_upstreams()
    init_db()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    server.allow_reuse_address = True

    def stop(signum, _frame):
        log(f"received signal {signum}; shutting down")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    upstream_summary = ", ".join(f"{u.name}({u.kind}:p{u.priority})" for u in _upstreams)
    log(f"listening on :{PORT} precision={PRECISION} upstreams=[{upstream_summary}]")
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
