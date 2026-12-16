import gzip
import json
import shutil
import struct
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from mitmproxy import http
from mitmproxy.test import tflow

from llm_proxy.addon import LLMProxyAddon
from llm_proxy.api_server import app as rules_api
from llm_proxy.community_android import (
    COMPANION_NOTE_ID, DETAIL, FEATURE, FEED, HOST, NOTE_ID, NOTE_IDS, ORIGIN, SCENARIOS,
    TEST_HOST, ZIP_PREFIX, CommunityAndroidAddon, CommunityAndroidMock, control_app,
    active_community_mock, note_release, orientation_assets, rewrite, route,
)
from llm_proxy.community_android_diagnostics import CommunityAndroidDiagnostics, safe_authority
from llm_proxy.community_ios_mock import SCENARIOS as IOS_SCENARIOS
from llm_proxy.manager.file_based import FileBasedManager
from llm_proxy.models import InterceptRule


MAC = "10.0.0.1"
PHONE = "10.0.0.2"
OFFICE = "10.0.0.3"
PORTRAIT = "community_android_minigame_zip_portrait"


class CommunityAndroidTest(unittest.TestCase):
    def test_probe_captures_only_scoped_metadata_and_bounded_json_shape(self):
        with TemporaryDirectory() as tmp:
            manager = FileBasedManager(tmp)
            probe = CommunityAndroidDiagnostics(tmp, manager, {PHONE})
            flow = tflow.tflow()
            flow.client_conn.peername = (PHONE, 1234)
            flow.request = http.Request.make(
                "GET", f"{ORIGIN}{DETAIL}?recommendId={NOTE_ID}&packetId=fixture-query-value",
            )
            flow.response = http.Response.make(200)
            flow.response.headers["Content-Encoding"] = "gzip"
            flow.response.raw_content = gzip.compress(b'{"data":{"gameInfo":{"title":"fixture-body-value"}}}')
            probe.request(flow)
            self.assertFalse(probe.output.exists())
            probe.marker.touch()
            probe.request(flow)
            probe.response(flow)
            contents = probe.output.read_text()
            for value in (NOTE_ID, "fixture-query-value", "fixture-body-value"):
                self.assertNotIn(value, contents)
            request, response = map(json.loads, contents.splitlines())
            self.assertTrue(request["query"]["target_note"])
            self.assertTrue(request["query"]["packet_id_present"])
            self.assertTrue(response["shape"]["game_object"])
            self.assertFalse(response["shape"]["package_present"])
            self.assertEqual(response["encoding"], "gzip")
            self.assertEqual(safe_authority("user@example.com/path"), "redacted")

            flow.client_conn.peername = (MAC, 1234)
            probe.request(flow)
            flow.client_conn.peername = (PHONE, 1234)
            flow.request.path = "/unrelated"
            probe.request(flow)
            self.assertEqual(probe.output.read_text(), contents)

    def test_routes_require_exact_origin_method_and_query(self):
        for url, method, expected in (
            (f"{ORIGIN}{DETAIL}?packetId=&recommendId={NOTE_ID}", "GET", "detail"),
            (f"{ORIGIN}{DETAIL}?recommendId={NOTE_ID}&recommendId=another", "GET", DETAIL),
            (f"{ORIGIN}{DETAIL}?recommendId=another", "GET", DETAIL),
            (f"{ORIGIN}{FEED}?offset=0&size=20", "GET", "feed"),
            (f"{ORIGIN}{FEED}?offset=01", "GET", None),
            (f"{ORIGIN}{FEED}", "GET", "feed"),
            (f"{ORIGIN}/nc/gl/worklife/ft", "POST", "halley"),
            (f"{ORIGIN}/nc/gl/other-app/ft?pf=android", "POST", "halley"),
            (f"{ORIGIN}/nc/gl/worklife/ft", "GET", "halley"),
            (f"https://{HOST}.example{ZIP_PREFIX}portrait.zip", "GET", None),
            (f"http://{HOST}{ZIP_PREFIX}portrait.zip", "GET", None),
            (f"https://{HOST}:8443{ZIP_PREFIX}portrait.zip", "GET", None),
            (f"{ORIGIN}{ZIP_PREFIX}portrait.zip", "HEAD", None),
        ):
            with self.subTest(url=url, method=method):
                self.assertEqual(route(http.Request.make(method, url)), expected)

    def test_business_routes_accept_only_exact_origins_and_keep_fixtures_on_https(self):
        for scheme in ("http", "https"):
            for hostname in (HOST, TEST_HOST):
                origin = f"{scheme}://{hostname}"
                for method, path, kind in (
                    ("GET", "/nc/gl/worklife/ft", "halley"),
                    ("POST", "/nc/gl/worklife/ft", "halley"),
                    ("GET", f"{DETAIL}?recommendId={NOTE_ID}&packetId=", "detail"),
                    ("GET", f"{FEED}?offset=0&size=20", "feed"),
                ):
                    with self.subTest(origin=origin, method=method, path=path):
                        self.assertEqual(route(http.Request.make(method, origin + path)), kind)

        for origin in ("http://203.0.113.1", "http://api-test.mifengs.com.example", "http://api-test.mifengs.com:8080"):
            self.assertIsNone(route(http.Request.make(
                "GET", origin + "/nc/gl/worklife/ft", headers={"X-XR-Original-Host": TEST_HOST},
            )))
        conflicting_host = http.Request.make("GET", f"http://{TEST_HOST}/nc/gl/worklife/ft")
        conflicting_host.headers["Host"] = "example.com"
        self.assertIsNone(route(conflicting_host))
        self.assertIsNone(route(http.Request.make("GET", f"https://{TEST_HOST}{ZIP_PREFIX}portrait.zip")))
        self.assertIsNone(route(http.Request.make("GET", f"http://{TEST_HOST}/__community_android_game__/index.html")))

    def test_halley_retains_other_flags_and_metadata_in_all_scenarios(self):
        self.assertEqual(len({(item.game_id, item.version) for item in SCENARIOS.values()}), 6)
        for scenario_id, scenario in SCENARIOS.items():
            payload = {"features": {"other": {"value": {"keep": True}}}, "marker": [42]}
            self.assertTrue(rewrite(payload, "halley", scenario))
            self.assertEqual(payload["marker"], [42])
            self.assertEqual(payload["features"]["other"], {"value": {"keep": True}})
            feature = payload["features"][FEATURE]
            self.assertEqual(feature["valueType"], 2)
            self.assertEqual(
                json.loads(feature["value"]),
                {
                    "rollout_percent": 100,
                    "enable_package_container": not scenario_id.endswith("_disabled"),
                    "fallback_to_h5_on_error": scenario_id.endswith("_corrupt_h5"),
                },
            )
        unsupported = {"features": ["unexpected"]}
        self.assertFalse(rewrite(unsupported, "halley", SCENARIOS[PORTRAIT]))
        self.assertEqual(unsupported, {"features": ["unexpected"]})

    def test_detail_keeps_upstream_h5_and_unrelated_data(self):
        payload = {"code": 0, "trace": "keep", "data": {
            "title": "online", "meta": {"comments": 3}, "skipUrl": "original",
            "gameInfo": {"gameUrl": "https://online.example/game?foo=bar", "keep": 4},
        }}
        self.assertTrue(rewrite(payload, "detail", SCENARIOS[PORTRAIT]))
        self.assertEqual(payload["trace"], "keep")
        self.assertEqual(payload["data"]["meta"], {"comments": 3})
        self.assertEqual(payload["data"]["title"], "小游戏联调 - 竖屏模式")
        self.assertEqual(payload["data"]["skipUrl"], f"ntescommunity://nc/recGame?id={NOTE_ID}")
        self.assertEqual(payload["data"]["gameInfo"]["coverInfo"]["ratio"], 288 / 512)
        self.assertEqual(payload["data"]["gameInfo"]["gameUrl"], "https://online.example/game?foo=bar")
        self.assertEqual(payload["data"]["gameInfo"]["keep"], 4)

    def test_feed_deduplicates_and_preserves_other_cards_and_cursor(self):
        cards = [
            {"recommendId": "untouched"},
            {"skipID": NOTE_ID, "keep": 1, "docid": "stale", "recTitle": "stale", "concateTitle": "stale"},
            {"docid": NOTE_ID}, {"value": "also untouched"},
            {"recommendID": COMPANION_NOTE_ID, "keep": 2},
            {"skipUrl": f"ntescommunity://nc/recGame?id={COMPANION_NOTE_ID}&other=1"},
        ]
        payload = {"code": 0, "data": {"dataList": cards, "offset": 21, "hasMore": True}}
        self.assertTrue(rewrite(payload, "feed", SCENARIOS[PORTRAIT]))
        first, second, *other = payload["data"]["dataList"]
        self.assertEqual([first["recommendId"], second["recommendId"]], list(NOTE_IDS))
        self.assertEqual([first["docid"], second["docid"]], list(NOTE_IDS))
        self.assertEqual(first["recTitle"], first["title"])
        self.assertNotIn("concateTitle", first)
        self.assertEqual([first["keep"], second["keep"]], [1, 2])
        self.assertEqual(other, [cards[0], cards[3]])
        self.assertEqual(payload["data"]["offset"], 21)
        self.assertIs(payload["data"]["hasMore"], True)
        error = {"code": 999, "data": {"dataList": cards}}
        self.assertFalse(rewrite(error, "feed", SCENARIOS[PORTRAIT]))
        self.assertIs(error["data"]["dataList"], cards)
        later = {"code": 0, "data": {"dataList": cards, "offset": 41, "hasMore": False}}
        self.assertTrue(rewrite(later, "feed_later", SCENARIOS[PORTRAIT]))
        self.assertEqual(later["data"], {"dataList": other, "offset": 41, "hasMore": False})
        self.assertFalse(rewrite(later, "feed_later", SCENARIOS[PORTRAIT]))

    def test_known_gateway_error_produces_matching_detail_and_feed_fixtures(self):
        detail = {"code": 1120901, "message": "invalid", "trace": "keep"}
        feed = dict(detail)
        self.assertTrue(rewrite(detail, "detail", SCENARIOS[PORTRAIT]))
        self.assertTrue(rewrite(feed, "feed", SCENARIOS[PORTRAIT]))
        self.assertEqual(detail["data"], feed["data"]["dataList"][0])
        self.assertEqual(detail["trace"], "keep")
        self.assertEqual(detail["code"], 0)
        self.assertTrue(detail["data"]["gameInfo"]["gameUrl"].endswith("/index.html"))
        self.assertTrue(detail["data"]["gameInfo"]["coverInfo"]["url"].endswith("/cover-portrait.png"))

    def test_release_identity_and_cover_follow_package_for_both_platforms(self):
        expected = {
            "portrait": ("portrait.zip", 1, "landscape", 102),
            "landscape": ("landscape.zip", 2, "portrait", 101),
            "capability": ("minigame-capability-test.zip", 3, "landscape", 102),
            "corrupt_cover": ("corrupt.zip", 4, "landscape", 102),
            "corrupt_h5": ("corrupt.zip", 5, "landscape", 102),
            "disabled": ("portrait.zip", 6, "landscape", 102),
        }
        covers = orientation_assets()
        releases = {}
        for platform, scenarios in (("android", SCENARIOS), ("ios", IOS_SCENARIOS)):
            for variant, (package, version, companion, companion_version) in expected.items():
                with self.subTest(platform=platform, variant=variant):
                    scene = scenarios[f"community_{platform}_minigame_zip_{variant}"]
                    feed = {"code": 1120901}
                    self.assertTrue(rewrite(feed, "feed", scene))
                    cards = feed["data"]["dataList"]
                    expected_releases = (
                        (platform + "zip" + variant.replace("_", ""), version, package),
                        (platform + "zipcompanion" + companion, companion_version, companion + ".zip"),
                    )
                    if variant == "landscape":
                        expected_releases = expected_releases[::-1]
                    for note, card, (game_id, release_version, filename) in zip(NOTE_IDS, cards, expected_releases):
                        self.assertEqual(card["skipID"], note)
                        self.assertEqual(card["skipUrl"], f"ntescommunity://nc/recGame?id={note}")
                        self.assertEqual(card["skipType"], "recGame")
                        detail = {"code": 1120901}
                        self.assertTrue(rewrite(detail, "detail", scene, note))
                        game = card["gameInfo"]
                        detail_game = detail["data"]["gameInfo"]
                        self.assertEqual(detail["data"]["skipID"], note)
                        self.assertEqual(detail_game["gamePackageUrl"], game["gamePackageUrl"])
                        release = (game["gameId"], game["version"])
                        self.assertEqual(release, (game_id, release_version))
                        self.assertEqual(game["gamePackageUrl"], ORIGIN + ZIP_PREFIX + filename)
                        self.assertEqual(releases.setdefault(release, (note, filename)), (note, filename))
                        cover = game["coverInfo"]
                        horizontal = filename == "landscape.zip"
                        self.assertEqual(card["title"], "小游戏联调 - 横屏模式" if horizontal else "小游戏联调 - 竖屏模式")
                        png = covers[cover["url"].removeprefix(ORIGIN)][1]
                        size = (512, 288) if horizontal else (288, 512)
                        self.assertEqual(struct.unpack(">II", png[16:24]), size)
                        self.assertEqual((cover["width"], cover["height"]), size)
                        self.assertEqual(cover["ratio"], size[0] / size[1])
                        if variant in ("portrait", "landscape") or note != NOTE_ID:
                            self.assertEqual(detail["data"], card)
                        else:
                            self.assertTrue(detail_game["coverInfo"]["url"].endswith("/cover.png"))
        self.assertEqual(len(releases), 16)

    def test_special_primary_detail_keeps_existing_h5_and_cover(self):
        for variant in ("capability", "corrupt_cover", "corrupt_h5", "disabled"):
            scene = SCENARIOS[f"community_android_minigame_zip_{variant}"]
            original = {
                "gameUrl": "https://example.com/game",
                "coverInfo": {"url": "https://example.com/cover", "ratio": 0.9},
            }
            payload = {"code": 0, "data": {"gameInfo": original.copy()}}
            self.assertTrue(rewrite(payload, "detail", scene))
            game = payload["data"]["gameInfo"]
            self.assertEqual({key: game[key] for key in original}, original)

    def test_packages_require_ip_activation_and_ignore_range(self):
        with TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            for filename in ("portrait.zip", "landscape.zip", "minigame-capability-test.zip",
                             "corrupt.zip", "index.html", "cover.png"):
                (runtime / filename).write_bytes(b"invalid-zip")
            addon = CommunityAndroidAddon(runtime, MAC, PHONE, OFFICE, 8767)
            addon.manager.activate(PORTRAIT, PHONE)
            for source, served in ((PHONE, True), (MAC, False)):
                flow = tflow.tflow()
                flow.client_conn.peername = (source, 1234)
                flow.request = http.Request.make(
                    "GET", ORIGIN + ZIP_PREFIX + "corrupt.zip",
                    headers={"Range": "bytes=0-1", "X-Scenario-ID": PORTRAIT},
                )
                addon.request(flow)
                if served:
                    self.assertEqual(flow.response.status_code, 200)
                    self.assertEqual(flow.response.headers["Content-Length"], "11")
                    self.assertEqual(flow.response.headers["Content-Type"], "application/zip")
                    self.assertEqual(flow.response.content, b"invalid-zip")
                else:
                    self.assertIsNone(flow.response)

    def test_shared_mock_needs_bound_rule_and_real_device_source(self):
        with TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            for filename in ("portrait.zip", "landscape.zip", "minigame-capability-test.zip",
                             "corrupt.zip", "index.html", "cover.png"):
                (runtime / filename).write_bytes(b"fixture")
            manager = FileBasedManager(str(runtime / "rules"))
            mock = CommunityAndroidMock(runtime, manager, {PHONE}, registered=True)
            primary = LLMProxyAddon(manager, {PHONE})
            manager.activate(PORTRAIT, PHONE)
            flow = tflow.tflow()
            flow.client_conn.peername = (f"::ffff:{PHONE}", 1234)
            flow.request = http.Request.make("GET", ORIGIN + ZIP_PREFIX + "portrait.zip")
            primary.request(flow)
            self.assertEqual(manager.get_recorded_requests(), [])
            mock.request(flow)
            self.assertIsNone(flow.response)

            scenario = runtime / "rules" / "scenarios" / f"{PORTRAIT}.yaml"
            scenario.parent.mkdir()
            scenario.write_text("community_android: portrait\n")
            mock.request(flow)
            self.assertIsNone(flow.response)
            repo_rules = Path(__file__).resolve().parents[1] / "rules"
            (runtime / "rules/definitions").mkdir()
            shutil.copyfile(repo_rules / "definitions" / f"{PORTRAIT}.yaml",
                            runtime / "rules/definitions" / f"{PORTRAIT}.yaml")
            self.assertTrue(manager.bind_rule(PORTRAIT, PORTRAIT))
            mock.request(flow)
            self.assertEqual(flow.response.content, b"fixture")
            self.assertTrue(manager.unbind_rule(PORTRAIT, PORTRAIT))
            flow.response = None
            mock.request(flow)
            self.assertIsNone(flow.response)
            self.assertTrue(manager.bind_rule(PORTRAIT, PORTRAIT))
            flow.response = None
            flow.client_conn.peername = (MAC, 1234)
            flow.request.headers["X-Scenario-ID"] = PORTRAIT
            mock.request(flow)
            self.assertIsNone(flow.response)

    def test_editor_rule_controls_android_routes_and_mock_payload(self):
        from fastapi.testclient import TestClient

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "definitions").mkdir()
            (root / "scenarios").mkdir()
            for filename in ("portrait.zip", "landscape.zip", "minigame-capability-test.zip",
                             "corrupt.zip", "index.html", "cover.png"):
                (root / filename).write_bytes(filename.encode())
            manager = FileBasedManager(tmp)
            manager.create_scenario("custom_case")
            manager.activate("custom_case", PHONE)
            mock = CommunityAndroidMock(root, manager, {PHONE}, registered=True)
            test_client = TestClient(rules_api)
            flow = tflow.tflow()
            flow.client_conn.peername = (PHONE, 1234)

            def send(method, path, payload):
                flow.response = None
                flow.request = http.Request.make(method, ORIGIN + path)
                mock.requestheaders(flow)
                mock.request(flow)
                flow.response = http.Response.make(200, json.dumps(payload))
                mock.response(flow)
                return json.loads(flow.response.content)

            action = {
                "game_id": "editor-test", "version": 12,
                "package": "landscape.zip", "enabled": True, "fallback": False,
            }
            halley = {"code": 0, "data": {"features": {}}}
            detail_path = f"{DETAIL}?recommendId={NOTE_ID}"
            detail = {"code": 0, "data": {"gameInfo": {"gameUrl": "https://example.org/game"}}}
            with patch("llm_proxy.api_server._get_manager", return_value=manager):
                response = test_client.post("/api/rules", json={
                    "id": "edited", "name": "可编辑", "scenario_id": "custom_case",
                    "url_pattern": "/", "community_mock": action,
                })
                self.assertEqual(response.status_code, 201)
                landscape_path = f"{DETAIL}?recommendId={COMPANION_NOTE_ID}"
                game = send("GET", landscape_path, detail)["data"]["gameInfo"]
                self.assertEqual(game["gameId"], "editor-test")
                self.assertEqual(game["version"], 12)
                self.assertTrue(game["gamePackageUrl"].endswith("/landscape.zip"))
                self.assertIn(FEATURE, send("POST", "/nc/gl/worklife/ft", halley)["data"]["features"])

                response = test_client.put("/api/rules/edited", json={
                    "url_pattern": DETAIL,
                    "community_mock": {**action, "version": 13, "package": "corrupt.zip", "fallback": True},
                })
                self.assertEqual(response.status_code, 200)
                updated = send("GET", detail_path, detail)["data"]["gameInfo"]
                self.assertEqual(updated["version"], 13)
                self.assertTrue(updated["gamePackageUrl"].endswith("/corrupt.zip"))
                self.assertEqual(send("POST", "/nc/gl/worklife/ft", halley), halley)
                self.assertEqual(send("GET", f"{DETAIL}?recommendId=foreign", detail), detail)
                self.assertEqual(test_client.put("/api/rules/edited", json={
                    "community_mock": {**action, "package": "../private.zip"},
                }).status_code, 422)
                self.assertEqual(test_client.delete("/api/rules/edited?scenario_id=custom_case").status_code, 200)
                self.assertEqual(send("GET", detail_path, detail), detail)
                self.assertEqual(test_client.get("/api/rules/edited").status_code, 200)

    def test_rule_platform_uses_bound_device_and_preserves_legacy_restrictions(self):
        from fastapi.testclient import TestClient

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "definitions").mkdir()
            (root / "scenarios").mkdir()
            manager = FileBasedManager(tmp)
            manager.create_scenario("portrait_case")
            manager.activate("portrait_case", PHONE)
            client = TestClient(rules_api)
            action = {"game_id": "shared-game", "version": 1, "package": "portrait.zip"}
            with patch("llm_proxy.api_server._get_manager", return_value=manager):
                self.assertEqual(client.post("/api/rules", json={
                    "id": "shared", "scenario_id": "portrait_case", "url_pattern": "/",
                    "community_mock": action,
                }).status_code, 201)
                for platform in ("android", "ios"):
                    selected = active_community_mock(manager, PHONE, platform, ORIGIN + DETAIL)
                    self.assertEqual(selected.platform, platform)
                    self.assertEqual(
                        note_release(selected, COMPANION_NOTE_ID).game_id,
                        f"{platform}zipcompanionlandscape",
                    )
                self.assertIsNone(active_community_mock(manager, OFFICE, "android", ORIGIN + DETAIL))
                self.assertEqual(client.put("/api/rules/shared", json={
                    "community_mock": {**action, "platform": "ios"},
                }).status_code, 200)
                self.assertIsNone(active_community_mock(manager, PHONE, "android", ORIGIN + DETAIL))
                self.assertIsNotNone(active_community_mock(manager, PHONE, "ios", ORIGIN + DETAIL))
                self.assertEqual(client.put("/api/rules/shared", json={
                    "name": "更新旧规则",
                }).status_code, 200)
                self.assertEqual(client.get("/api/rules/shared").json()["community_mock"]["platform"], "ios")
                self.assertEqual(client.put("/api/rules/shared", json={
                    "community_mock": {**action, "platform": "invalid"},
                }).status_code, 422)

    def test_discover_checks_original_httpdns_host_before_any_rewrite(self):
        with TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            for filename in ("portrait.zip", "landscape.zip", "minigame-capability-test.zip",
                             "corrupt.zip", "index.html", "cover.png"):
                (runtime / filename).write_bytes(b"fixture")
            manager = FileBasedManager(tmp)
            mock = CommunityAndroidMock(runtime, manager, {PHONE})
            manager.activate(PORTRAIT, PHONE)
            flow = tflow.tflow()
            flow.client_conn.peername = (PHONE, 1234)
            url = f"http://106.38.195.174{FEED}"
            for original_host, expected_cards in (("example.org", []), (HOST, list(NOTE_IDS))):
                flow.response = None
                flow.request = http.Request.make("GET", url)
                flow.request.headers["Host"] = original_host
                mock.requestheaders(flow)
                flow.request.headers["Host"] = HOST
                mock.request(flow)
                flow.response = http.Response.make(200, b'{"code":0,"data":{"dataList":[]}}')
                mock.response(flow)
                cards = json.loads(flow.response.content)["data"]["dataList"]
                self.assertEqual([card["recommendId"] for card in cards], expected_cards)

    def test_halley_rewrites_the_feature_in_the_existing_envelope(self):
        payload = {"code": 0, "data": {"features": {"other": 1}}}
        self.assertTrue(rewrite(payload, "halley", SCENARIOS[PORTRAIT]))
        self.assertNotIn("features", payload)
        self.assertEqual(payload["data"]["features"]["other"], 1)
        self.assertIn(FEATURE, payload["data"]["features"])


class ScopedControlTest(unittest.IsolatedAsyncioTestCase):
    async def test_editor_binding_round_trip_preserves_android_variant(self):
        with TemporaryDirectory() as tmp, patch.dict("os.environ", {"LLM_PROXY_RULES": tmp}):
            manager = FileBasedManager(tmp)
            scenario = Path(tmp) / "scenarios" / f"{PORTRAIT}.yaml"
            scenario.parent.mkdir()
            scenario.write_text("community_android: portrait\n")
            manager.add_rule(InterceptRule(id="test_rule", url_pattern="/test"))
            async with self.client(rules_api, "127.0.0.1") as api:
                rule = "/api/rules/test_rule/bind"
                self.assertEqual((await api.post(rule, json={"scenario_id": PORTRAIT})).status_code, 200)
                self.assertEqual(manager.get_community_android_variant(PORTRAIT), "portrait")
                self.assertEqual((await api.delete(f"{rule}/{PORTRAIT}")).status_code, 200)
                self.assertEqual(manager.get_community_android_variant(PORTRAIT), "portrait")

    async def test_shared_revoke_only_removes_expected_binding(self):
        with TemporaryDirectory() as tmp, patch.dict("os.environ", {"LLM_PROXY_RULES": tmp}):
            manager = FileBasedManager(tmp)
            app = control_app(manager, MAC, PHONE, OFFICE, shared=True)
            update = {
                "client_ip": PHONE, "scenario_id": "scenario_A",
                "network_condition": {"delay_ms": 25},
            }
            manager.activate(PORTRAIT, PHONE, rule_ids=["preserve_override"])
            manager.activate("community_game_zip", "10.0.0.10")
            real_client = httpx.AsyncClient
            async with self.client(rules_api, "127.0.0.1") as api, self.client(app, OFFICE) as office:
                async def switch_before_remove(request):
                    (await api.post("/api/activate", json=update)).raise_for_status()
                    return await api.send(request)

                def relay(handler):
                    return lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs)

                with patch("llm_proxy.community_android.httpx.AsyncClient", relay(switch_before_remove)):
                    self.assertEqual((await office.delete(f"/api/activate/ip/{PHONE}")).status_code, 409)
                self.assertEqual(manager.get_scenario_id_by_client_ip(PHONE), "scenario_A")
                self.assertEqual(manager.get_network_condition(PHONE).delay_ms, 25)

                manager.activate(PORTRAIT, PHONE, rule_ids=["preserve_override"])
                with patch("llm_proxy.community_android.httpx.AsyncClient", relay(api.send)):
                    self.assertEqual((await office.delete(f"/api/activate/ip/{PHONE}")).status_code, 200)
                acts = manager.list_activations()
                self.assertEqual(acts["ip_to_scenario"], {"10.0.0.10": "community_game_zip"})
                self.assertEqual(acts["scenario_rule_overrides"][PORTRAIT], ["preserve_override"])
                self.assertEqual(acts["network_conditions"][PHONE]["delay_ms"], 25)

    async def test_office_can_only_manage_phone_and_ignores_forwarding_header(self):
        with TemporaryDirectory() as tmp:
            manager = FileBasedManager(tmp)
            app = control_app(manager, MAC, PHONE, OFFICE)
            async with self.client(app, OFFICE) as office:
                good = {"scenario_id": PORTRAIT, "client_ip": PHONE}
                self.assertEqual((await office.post("/api/activate", json=good)).status_code, 200)
                self.assertEqual((await office.get(f"/api/activate/ip/{PHONE}")).json()["scenario_id"], PORTRAIT)
                for override, status in (
                    ({"client_ip": "127.0.0.1"}, 403),
                    ({"client_ip": "*"}, 403),
                    ({"scenario_id": "scenario_A"}, 422),
                    ({"rules": []}, 422),
                ):
                    response = await office.post("/api/activate", json={**good, **override})
                    self.assertEqual(response.status_code, status)
                for headers, status in (({}, 415), ({"Host": "unexpected.example"}, 415),
                                        ({"Host": "unexpected.example", "Content-Type": "application/json"}, 400)):
                    response = await office.post("/api/activate", content=json.dumps(good), headers=headers)
                    self.assertEqual(response.status_code, status)
                self.assertEqual((await office.get("/api/rules")).status_code, 404)
                self.assertEqual((await office.delete(f"/api/activate/ip/{PHONE}")).status_code, 200)
                self.assertIsNone(manager.get_scenario_id_by_client_ip(PHONE))
            async with self.client(app, "10.0.0.99") as other:
                response = await other.post("/api/activate", json=good, headers={"X-Forwarded-For": OFFICE})
                self.assertEqual(response.status_code, 403)

    def client(self, app, source):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=(source, 1234)),
            base_url=f"http://{MAC}",
        )
