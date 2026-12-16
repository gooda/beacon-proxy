import json
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from mitmproxy import http
from mitmproxy.test import tflow

from llm_proxy.community_android import (
    DETAIL, FEATURE, FEED, HOST, NOTE_ID, NOTE_IDS, TEST_HOST, WORKLIFE_FT, ZIP_PREFIX, note_release,
    route as android_route,
)
from llm_proxy.community_ios import PHONE, CommunityIOSProbe
from llm_proxy.community_ios_mock import ASSETS, HTTPDNS_IPS, SCENARIOS, CommunityIOSMock, route
from llm_proxy.manager.file_based import FileBasedManager


def proxy_request(method, url, host=HOST):
    request = http.Request.make(method, url)
    request.headers["Host"] = host
    return request


class CommunityIOSTest(unittest.TestCase):
    def test_httpdns_is_endpoint_specific_and_requires_the_business_host(self):
        detail = f"{DETAIL}?recommendId={NOTE_ID}"
        for route_matcher in (route, android_route):
            for ip in HTTPDNS_IPS:
                for scheme, port in (("http", 80), ("https", 443)):
                    for host in (HOST, TEST_HOST):
                        for note_id in NOTE_IDS:
                            request = proxy_request("GET", f"{scheme}://{ip}{DETAIL}?recommendId={note_id}",
                                                    f"{host}:{port}")
                            sni = host if scheme == "https" else None
                            self.assertEqual(route_matcher(request, (ip, port), sni), "detail")
                            self.assertNotEqual(route_matcher(request, (ip, port), "example.org"), "detail")
                            request.headers.add("Host", host)
                            self.assertIsNone(route_matcher(request, (ip, port), sni))
            for host in (HOST, TEST_HOST):
                request = proxy_request("GET", f"https://{host}{detail}", host)
                self.assertEqual(route_matcher(request, (host, 443), host), "detail")
                self.assertNotEqual(route_matcher(request, ("203.0.113.5", 443), host), "detail")
                self.assertNotEqual(route_matcher(request, (host, 443), "example.com"), "detail")
                request.authority = TEST_HOST if host == HOST else HOST
                self.assertNotEqual(route_matcher(request, (host, 443), host), "detail")
        for ip in HTTPDNS_IPS:
            request = proxy_request("POST", f"http://{ip}{WORKLIFE_FT}")
            self.assertEqual(route(request), "halley")

        for method, url, host in (
            ("POST", f"http://106.38.195.164{WORKLIFE_FT}", HOST),
            ("GET", f"http://203.0.113.5{detail}", HOST),
            ("GET", f"http://106.38.195.174:8080{detail}", HOST),
            ("GET", f"http://106.38.195.174{detail}", "example.org"),
            ("GET", f"http://106.38.195.174{detail}", "106.38.195.174"),
            ("GET", f"http://{HOST}{detail}", "api-test.mifengs.com"),
            ("GET", f"http://{HOST}{WORKLIFE_FT}", HOST),
            ("POST", f"http://{HOST}/nc/gl/blandrnios/ft", HOST),
            ("GET", f"http://{HOST}{FEED}?offset=0&offset=0", HOST),
            ("GET", f"http://{HOST}{FEED}?offset=01", HOST),
            ("GET", f"http://{HOST}{ZIP_PREFIX}portrait.zip", HOST),
        ):
            with self.subTest(method=method, url=url, host=host):
                self.assertIsNone(route(proxy_request(method, url, host)))

        request = proxy_request("GET", f"https://{HOST}{FEED}?offset=0")
        request.http_version = "HTTP/2.0"
        request.authority = HOST
        self.assertEqual(route(request), "feed")
        request.authority = "example.org"
        self.assertIsNone(route(request))

    def test_discover_httpdns_route_and_pagination_on_both_platforms(self):
        for match in (route, android_route):
            for ip in HTTPDNS_IPS:
                for scheme, port in (("http", 80), ("https", 443)):
                    for suffix, kind in (("", "feed"), ("?size=20", "feed"), ("?offset=0", "feed"),
                                         ("?offset=20", "feed_later")):
                        with self.subTest(match=match, ip=ip, scheme=scheme, suffix=suffix):
                            request = proxy_request("GET", f"{scheme}://{ip}{FEED}{suffix}")
                            self.assertEqual(match(request, (ip, port) if scheme == "https" else None), kind)
                            request.headers.add("Host", HOST)
                            self.assertIsNone(match(request))
            for method, target, path, host in (
                ("GET", "106.38.195.164", FEED, HOST),
                ("GET", "106.38.195.174", FEED, TEST_HOST),
                ("GET", "106.38.195.174", FEED, "example.org"),
                ("GET", "106.38.195.174", FEED, "106.38.195.174"),
                ("GET", "106.38.195.174", FEED + "/", HOST),
                ("GET", "106.38.195.174:8080", FEED, HOST),
                ("POST", "106.38.195.174", FEED, HOST),
                ("GET", "106.38.195.174", FEED + "?offset=", HOST),
                ("GET", "106.38.195.174", FEED + "?offset=0&offset=1", HOST),
                ("GET", "106.38.195.174", FEED + "?" + "&".join(["a=b"] * 129), HOST),
            ):
                with self.subTest(match=match, method=method, target=target, path=path, host=host):
                    self.assertIsNone(match(proxy_request(method, f"http://{target}{path}", host)))
            missing_host = proxy_request("GET", f"http://106.38.195.174{FEED}")
            del missing_host.headers["Host"]
            self.assertIsNone(match(missing_host))
            request = proxy_request("GET", f"https://106.38.195.174{FEED}")
            self.assertIsNone(match(request, ("106.38.195.174", 443), TEST_HOST))

    def test_probe_records_only_allowlisted_metadata(self):
        with TemporaryDirectory() as tmp:
            probe = CommunityIOSProbe(tmp)
            flow = tflow.tflow()
            flow.client_conn.peername = (PHONE, 1234)
            flow.request = proxy_request("GET", f"http://{HOST}{FEED}?offset=0&token=secret")
            flow.request.headers["Authorization"] = "fixture-credential"
            probe.request(flow)
            self.assertFalse(probe.output.exists())
            probe.marker.touch()
            probe.request(flow)
            data = json.loads(probe.output.read_text())
            del data["utc"]
            self.assertEqual(data, {
                "scheme": "http", "target": HOST, "port": 80, "host": HOST, "authority": None,
                "method": "GET", "path": FEED, "offset_zero": True,
            })
            flow.client_conn.peername = ("10.236.179.61", 1234)
            probe.request(flow)
            flow.client_conn.peername = (PHONE, 1234)
            flow.request.path = "/other?offset=0"
            probe.request(flow)
            self.assertEqual(len(probe.output.read_text().splitlines()), 1)

    def test_six_scenarios_and_device_isolation(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "community_android.yaml").write_text(f"assets: {tmp}\n")
            for _, filename in ASSETS.values():
                (root / filename).write_bytes(filename.encode())
            repo_rules = Path(__file__).resolve().parents[1] / "rules"
            for folder in ("definitions", "scenarios"):
                (root / folder).mkdir()
                for scenario_id in SCENARIOS:
                    shutil.copyfile(repo_rules / folder / f"{scenario_id}.yaml", root / folder / f"{scenario_id}.yaml")
            manager = FileBasedManager(tmp)
            mock = CommunityIOSMock(tmp, manager)
            flow = tflow.tflow()
            flow.client_conn.peername = (PHONE, 1234)

            def exchange(method, url, payload=None):
                flow.response = None
                flow.request = proxy_request(method, url)
                mock.requestheaders(flow)
                mock.request(flow)
                if flow.response is None and payload is not None:
                    flow.response = http.Response.make(200, json.dumps(payload))
                    mock.response(flow)
                    return json.loads(flow.response.content)
                return flow.response

            self.assertEqual(len(SCENARIOS), 6)
            for scenario_id, scenario in SCENARIOS.items():
                manager.activate(scenario_id, PHONE)
                halley = exchange("POST", f"http://106.38.195.174{WORKLIFE_FT}", {
                    "data": {"features": {"keep": {"value": "untouched"}}},
                })["data"]["features"]
                self.assertEqual(halley["keep"], {"value": "untouched"})
                self.assertEqual(halley[FEATURE]["valueType"], 2)
                self.assertEqual(json.loads(halley[FEATURE]["value"]), {
                    "enable_package_container": scenario.enabled,
                    "fallback_to_h5_on_error": scenario.fallback,
                    "rollout_percent": 100,
                })
                detail = exchange("GET", f"http://106.38.195.174{DETAIL}?recommendId={NOTE_ID}", {
                    "code": 0, "data": {"gameInfo": {"gameUrl": "https://example.org/game"}},
                })["data"]["gameInfo"]
                release = note_release(scenario, NOTE_ID)
                self.assertEqual({key: value for key, value in detail.items() if key != "coverInfo"}, {
                    "gameUrl": "https://example.org/game", "gameId": release.game_id,
                    "version": release.version, "gamePackageUrl": release.package_url,
                })
                cards = exchange("GET", f"http://106.38.195.174{FEED}", {
                    "code": 0, "data": {"dataList": [{"recommendId": "original"}]},
                })["data"]["dataList"]
                self.assertEqual([card["recommendId"] for card in cards], [*NOTE_IDS, "original"])
                for path, (content_type, filename) in ASSETS.items():
                    response = exchange("GET", f"https://{HOST}{path}")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers["Content-Type"], content_type)
                    self.assertEqual(response.headers["Content-Length"], str(len(filename)))
                    self.assertEqual(response.content, filename.encode())

            rule_id = "community_ios_minigame_zip_portrait"
            manager.activate("custom_ios", PHONE, rule_ids=[rule_id])
            self.assertEqual(exchange("GET", f"https://{HOST}{ZIP_PREFIX}portrait.zip").status_code, 200)
            manager.update_rule(rule_id, {"community_mock": None})
            self.assertIsNone(exchange("GET", f"https://{HOST}{ZIP_PREFIX}portrait.zip"))

            flow.client_conn.peername = ("10.236.137.13", 1234)
            manager.activate(next(iter(SCENARIOS)), flow.client_conn.peername[0])
            self.assertIsNone(exchange("GET", f"https://{HOST}{ZIP_PREFIX}portrait.zip"))
            flow.client_conn.peername = (PHONE, 1234)
            manager.activate("community_game_zip", PHONE)
            self.assertIsNone(exchange("GET", f"https://{HOST}{ZIP_PREFIX}portrait.zip"))
