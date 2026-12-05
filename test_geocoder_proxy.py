#!/usr/bin/env python3
"""Unit and integration tests for geocoder-proxy.py."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MODULE_PATH = Path(__file__).with_name("geocoder-proxy.py")
SPEC = importlib.util.spec_from_file_location("geocoder_proxy", MODULE_PATH)
proxy = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = proxy
SPEC.loader.exec_module(proxy)


class MockUpstreamServer:
    def __init__(self, handler_fn):
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self._handler_fn = handler_fn
        parent = self

        class MockHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                headers = {k.lower(): v for k, v in self.headers.items()}
                parent.requests.append((parsed.path, parsed.query, headers))
                status, body, resp_headers = parent._handler_fn(parsed.path, parsed.query, headers)
                payload = body if isinstance(body, bytes) else body.encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                for k, v in (resp_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self.server.server_address
        return f"http://{host}:{port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.server.shutdown()
        self.server.server_close()


class UnitTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self._saved_env = dict(os.environ)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved_env)
        self.tmpdir.cleanup()

    def test_canonical_params_grid_snapping_and_lng_alias(self):
        params = proxy.canonical_params("lat=45.50174&lng=-73.56734&lang=en")
        self.assertEqual(params["lat"], "45.5017")
        self.assertEqual(params["lon"], "-73.5673")
        self.assertNotIn("lng", params)
        self.assertEqual(params["lang"], "en")

    def test_cache_key_deterministic_order(self):
        k1 = proxy.cache_key("/reverse", {"lon": "-73.5673", "lat": "45.5017"})
        k2 = proxy.cache_key("/reverse", {"lat": "45.5017", "lon": "-73.5673"})
        self.assertEqual(k1, k2)
        self.assertEqual(k1, "/reverse?lat=45.5017&lon=-73.5673")

    def test_nominatim_to_photon_translation(self):
        nom_json = json.dumps({
            "osm_type": "way",
            "osm_id": 12345,
            "category": "highway",
            "type": "residential",
            "addresstype": "road",
            "name": "Main St",
            "lat": "45.5017",
            "lon": "-73.5673",
            "address": {
                "house_number": "100",
                "road": "Main St",
                "city": "Montreal",
                "state": "Quebec",
                "postcode": "H2Z 1A1",
                "country": "Canada",
                "country_code": "ca",
            },
        })
        out = json.loads(proxy.nominatim_to_photon(nom_json))
        self.assertEqual(out["type"], "FeatureCollection")
        feat = out["features"][0]
        self.assertEqual(feat["geometry"]["coordinates"], [-73.5673, 45.5017])
        self.assertEqual(feat["properties"]["city"], "Montreal")
        self.assertEqual(feat["properties"]["countrycode"], "CA")
        self.assertEqual(feat["properties"]["osm_type"], "W")

    def test_geoapify_to_photon_geojson_and_results_translation(self):
        geojson_payload = json.dumps({
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [-73.5673, 45.5017]},
                    "properties": {
                        "name": "Place Ville Marie",
                        "housenumber": "1",
                        "street": "Place Ville Marie",
                        "city": "Montreal",
                        "state": "Quebec",
                        "postcode": "H3B 2B6",
                        "country": "Canada",
                        "country_code": "ca",
                        "result_type": "building",
                        "datasource": {"raw": {"osm_id": 999, "osm_type": "way"}},
                    },
                }
            ],
        })
        out = json.loads(proxy.geoapify_to_photon(geojson_payload))
        self.assertEqual(out["type"], "FeatureCollection")
        feat = out["features"][0]
        self.assertEqual(feat["geometry"]["coordinates"], [-73.5673, 45.5017])
        self.assertEqual(feat["properties"]["countrycode"], "CA")
        self.assertEqual(feat["properties"]["osm_id"], 999)
        self.assertEqual(feat["properties"]["osm_type"], "W")
        self.assertEqual(feat["properties"]["type"], "building")

        results_payload = json.dumps({
            "results": [
                {
                    "lat": 48.8566,
                    "lon": 2.3522,
                    "city": "Paris",
                    "country": "France",
                    "country_code": "fr",
                    "result_type": "city",
                }
            ]
        })
        out2 = json.loads(proxy.geoapify_to_photon(results_payload))
        self.assertEqual(out2["features"][0]["geometry"]["coordinates"], [2.3522, 48.8566])
        self.assertEqual(out2["features"][0]["properties"]["countrycode"], "FR")

    def test_upstream_build_request_photon_nominatim_geoapify(self):
        u_photon = proxy.Upstream(name="ph", url="https://ph.example/v1", api_key="k1")
        req_ph = u_photon.build_request("/reverse", {"lat": "1.0", "lon": "2.0"})
        self.assertIn("https://ph.example/v1/reverse?", req_ph.full_url)
        self.assertEqual(req_ph.get_header("X-api-key"), "k1")

        u_nom = proxy.Upstream(name="nom", url="https://nom.example", kind="nominatim")
        req_nom = u_nom.build_request("/api", {"q": "Montreal", "lang": "fr", "limit": "3"})
        self.assertIn("https://nom.example/search?", req_nom.full_url)
        qs_nom = urllib.parse.parse_qs(urllib.parse.urlsplit(req_nom.full_url).query)
        self.assertEqual(qs_nom["q"], ["Montreal"])
        self.assertEqual(qs_nom["accept-language"], ["fr"])
        self.assertEqual(qs_nom["format"], ["jsonv2"])

        u_geo = proxy.Upstream(name="geo", url="https://api.geoapify.com/v1/geocode", kind="geoapify", api_key="gk")
        req_geo = u_geo.build_request("/reverse", {"lat": "45.5", "lon": "-73.5", "lang": "en"})
        self.assertIn("https://api.geoapify.com/v1/geocode/reverse?", req_geo.full_url)
        qs_geo = urllib.parse.parse_qs(urllib.parse.urlsplit(req_geo.full_url).query)
        self.assertEqual(qs_geo["apiKey"], ["gk"])
        self.assertEqual(qs_geo["lat"], ["45.5"])
        self.assertEqual(qs_geo["lon"], ["-73.5"])
        self.assertEqual(qs_geo["lang"], ["en"])

    def test_load_upstreams_priority_and_file(self):
        cfg = [
            {"name": "low", "url": "https://low.example", "priority": 10},
            {"name": "high", "url": "https://high.example", "type": "geoapify", "priority": 1, "api_key": "secret"},
            {"name": "disabled", "url": "https://off.example", "enabled": False},
        ]
        cfg_path = os.path.join(self.tmpdir.name, "upstreams.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)

        os.environ["UPSTREAMS_FILE"] = cfg_path
        loaded = proxy.load_upstreams()
        self.assertEqual([u.name for u in loaded], ["high", "low"])
        self.assertEqual(loaded[0].kind, "geoapify")
        self.assertEqual(loaded[0].api_key_param, "apiKey")

    def test_load_upstreams_json_env_and_comma_separated(self):
        os.environ.pop("UPSTREAMS_FILE", None)
        os.environ["UPSTREAMS"] = "https://one.example/photon, https://two.example/photon"
        loaded = proxy.load_upstreams()
        self.assertEqual([u.url for u in loaded], ["https://one.example/photon", "https://two.example/photon"])

        os.environ["UPSTREAMS"] = json.dumps({"upstreams": [{"name": "a", "url": "https://a.example"}]})
        loaded2 = proxy.load_upstreams()
        self.assertEqual([u.name for u in loaded2], ["a"])

    def test_load_upstreams_validation_errors(self):
        os.environ.pop("UPSTREAMS_FILE", None)
        os.environ["UPSTREAMS"] = json.dumps([{"name": "bad", "url": "https://x.example", "type": "unknown"}])
        with self.assertRaises(ValueError):
            proxy.load_upstreams()

    def test_load_upstreams_api_key_env_and_file(self):
        key_file = os.path.join(self.tmpdir.name, "geoapify.key")
        with open(key_file, "w", encoding="utf-8") as fh:
            fh.write("file-secret-key\n")
        os.environ["CHIBIGEO_KEY"] = "env-secret-key"
        os.environ.pop("UPSTREAMS_FILE", None)
        os.environ["UPSTREAMS"] = json.dumps([
            {"name": "chibigeo", "url": "https://chibi.example", "api_key_env": "CHIBIGEO_KEY"},
            {"name": "geoapify", "url": "https://geo.example", "type": "geoapify", "api_key_file": key_file},
        ])
        loaded = proxy.load_upstreams()
        self.assertEqual(loaded[0].api_key, "env-secret-key")
        self.assertEqual(loaded[1].api_key, "file-secret-key")
        self.assertEqual(loaded[1].api_key_param, "apiKey")


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        proxy.DB_PATH = os.path.join(self.tmpdir.name, "cache.sqlite3")
        proxy.init_db()
        with proxy._stats_lock:
            for k in proxy._stats:
                proxy._stats[k] = 0
        self._saved_env = dict(os.environ)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved_env)
        proxy._upstreams = []
        self.tmpdir.cleanup()

    def _start_proxy(self, upstreams: list[proxy.Upstream]):
        proxy._upstreams = upstreams
        server = ThreadingHTTPServer(("127.0.0.1", 0), proxy.Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host, port = server.server_address
        return server, f"http://{host}:{port}"

    def _get(self, url: str) -> tuple[int, dict[str, str], dict]:
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, {k.lower(): v for k, v in err.headers.items()}, json.loads(err.read())

    def test_reverse_cache_hit_and_grid_snapping(self):
        photon_body = json.dumps({"type": "FeatureCollection", "features": [{"type": "Feature"}]})
        with MockUpstreamServer(lambda p, q, h: (200, photon_body, {})) as primary:
            server, base = self._start_proxy([
                proxy.Upstream(name="primary", url=primary.url, rps=0),
            ])
            try:
                status, headers, data = self._get(f"{base}/reverse?lat=45.50171&lon=-73.56731")
                self.assertEqual(status, 200)
                self.assertEqual(headers["x-cache"], "MISS")
                self.assertEqual(headers["x-upstream"], "primary")
                self.assertEqual(data["type"], "FeatureCollection")

                status2, headers2, _ = self._get(f"{base}/reverse?lat=45.50174&lon=-73.56734")
                self.assertEqual(status2, 200)
                self.assertEqual(headers2["x-cache"], "HIT")
                self.assertEqual(len(primary.requests), 1)
            finally:
                server.shutdown()
                server.server_close()

    def test_forward_api_passthrough_and_failover(self):
        geo_search = json.dumps({
            "type": "FeatureCollection",
            "features": [{
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [-73.5673, 45.5017]},
                "properties": {"city": "Montreal", "country_code": "ca"},
            }],
        })
        with (
            MockUpstreamServer(lambda p, q, h: (503, '{"error":"unavailable"}', {})) as p1,
            MockUpstreamServer(lambda p, q, h: (200, geo_search, {})) as p2,
        ):
            server, base = self._start_proxy([
                proxy.Upstream(name="photon-1", url=p1.url, priority=0, rps=0),
                proxy.Upstream(name="geoapify-2", url=p2.url, kind="geoapify", api_key="gk", priority=1, rps=0),
            ])
            try:
                status, headers, data = self._get(f"{base}/api?q=Montreal")
                self.assertEqual(status, 200)
                self.assertEqual(headers["x-upstream"], "geoapify-2")
                self.assertEqual(data["features"][0]["properties"]["city"], "Montreal")
                self.assertEqual(data["features"][0]["properties"]["countrycode"], "CA")
                self.assertEqual(p2.requests[0][0], "/search")
                self.assertIn("text=Montreal", p2.requests[0][1])
                self.assertIn("apiKey=gk", p2.requests[0][1])
            finally:
                server.shutdown()
                server.server_close()

    def test_failover_photon_to_geoapify_to_nominatim(self):
        geo_body = json.dumps({
            "type": "FeatureCollection",
            "features": [{
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [2.3522, 48.8566]},
                "properties": {"city": "Paris", "country_code": "fr"},
            }],
        })
        nom_body = json.dumps({
            "osm_type": "node",
            "osm_id": 42,
            "lat": "51.5074",
            "lon": "-0.1278",
            "address": {"city": "London", "country_code": "gb"},
        })
        with (
            MockUpstreamServer(lambda p, q, h: (429, '{"error":"rate limit"}', {"Retry-After": "120"})) as u1,
            MockUpstreamServer(lambda p, q, h: (200, geo_body, {})) as u2,
            MockUpstreamServer(lambda p, q, h: (200, nom_body, {})) as u3,
        ):
            server, base = self._start_proxy([
                proxy.Upstream(name="photon", url=u1.url, priority=0, rps=0),
                proxy.Upstream(name="geoapify", url=u2.url, kind="geoapify", api_key="gk", priority=1, rps=0),
                proxy.Upstream(name="nominatim", url=u3.url, kind="nominatim", priority=2, rps=0),
            ])
            try:
                # photon returns 429 -> fails over to geoapify
                s1, h1, d1 = self._get(f"{base}/reverse?lat=48.8566&lon=2.3522")
                self.assertEqual(s1, 200)
                self.assertEqual(h1["x-upstream"], "geoapify")
                self.assertEqual(d1["features"][0]["properties"]["city"], "Paris")

                # photon is now in cooldown, geoapify hits daily limit or fails -> fails over to nominatim
                u2._handler_fn = lambda p, q, h: (403, '{"error":"forbidden"}', {})
                s2, h2, d2 = self._get(f"{base}/reverse?lat=51.5074&lon=-0.1278")
                self.assertEqual(s2, 200)
                self.assertEqual(h2["x-upstream"], "nominatim")
                self.assertEqual(d2["features"][0]["properties"]["city"], "London")
                self.assertEqual(len(u1.requests), 1)
            finally:
                server.shutdown()
                server.server_close()

    def test_failover_on_invalid_json_and_unreachable_upstream(self):
        ok_body = json.dumps({"type": "FeatureCollection", "features": [{"id": "ok"}]})
        with MockUpstreamServer(lambda p, q, h: (200, "not-json{{{", {})) as bad_json, \
             MockUpstreamServer(lambda p, q, h: (200, ok_body, {})) as good:
            # Find a closed port for unreachable upstream
            dead_upstream = proxy.Upstream(name="dead", url="http://127.0.0.1:1", priority=0, timeout=0.5, rps=0)
            server, base = self._start_proxy([
                dead_upstream,
                proxy.Upstream(name="bad-json", url=bad_json.url, priority=1, rps=0),
                proxy.Upstream(name="good", url=good.url, priority=2, rps=0),
            ])
            try:
                status, headers, data = self._get(f"{base}/reverse?lat=10.0&lon=20.0")
                self.assertEqual(status, 200)
                self.assertEqual(headers["x-upstream"], "good")
                self.assertEqual(data["features"][0]["id"], "ok")
            finally:
                server.shutdown()
                server.server_close()

    def test_daily_quota_failover_and_all_exhausted_429(self):
        body1 = json.dumps({"type": "FeatureCollection", "features": [{"src": "u1"}]})
        body2 = json.dumps({"type": "FeatureCollection", "features": [{"src": "u2"}]})
        with (
            MockUpstreamServer(lambda p, q, h: (200, body1, {})) as u1,
            MockUpstreamServer(lambda p, q, h: (200, body2, {})) as u2,
        ):
            server, base = self._start_proxy([
                proxy.Upstream(name="u1", url=u1.url, priority=0, daily_limit=1, rps=0),
                proxy.Upstream(name="u2", url=u2.url, priority=1, daily_limit=1, rps=0),
            ])
            try:
                s1, h1, _ = self._get(f"{base}/reverse?lat=1.0&lon=1.0")
                self.assertEqual(s1, 200)
                self.assertEqual(h1["x-upstream"], "u1")

                s2, h2, _ = self._get(f"{base}/reverse?lat=2.0&lon=2.0")
                self.assertEqual(s2, 200)
                self.assertEqual(h2["x-upstream"], "u2")

                s3, h3, _ = self._get(f"{base}/reverse?lat=3.0&lon=3.0")
                self.assertEqual(s3, 429)
                self.assertIn("retry-after", h3)

                _, _, st_data = self._get(f"{base}/status")
                self.assertEqual(st_data["status"], "blocked")
            finally:
                server.shutdown()
                server.server_close()

    def test_error_responses_400_404_and_health_endpoint(self):
        server, base = self._start_proxy([
            proxy.Upstream(name="u1", url="http://127.0.0.1:1", rps=0),
        ])
        try:
            s_rev, _, _ = self._get(f"{base}/reverse?lat=1.0")
            self.assertEqual(s_rev, 400)

            s_api, _, _ = self._get(f"{base}/api")
            self.assertEqual(s_api, 400)

            s_404, _, _ = self._get(f"{base}/unknown")
            self.assertEqual(s_404, 404)

            s_health, _, health_data = self._get(f"{base}/health")
            self.assertEqual(s_health, 200)
            self.assertEqual(health_data["status"], "ok")
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
