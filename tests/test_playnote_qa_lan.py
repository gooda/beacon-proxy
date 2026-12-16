import hashlib
import importlib.util
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from mitmproxy import http
from mitmproxy.test import tflow

from llm_proxy.api_server import app
from llm_proxy.addon import LLMProxyAddon
from llm_proxy.manager.file_based import FileBasedManager
from llm_proxy.models import InterceptRule


MAC = "10.0.0.1"
PHONE = "10.0.0.2"
UNLISTED = "10.0.0.3"
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts" / "playnote-qa"


def load_addon(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    with patch.dict(os.environ, {
        "PLAYNOTE_BEACON_IP": MAC,
        "PLAYNOTE_ANDROID_IP": PHONE,
        "LLM_PROXY_RULES": str(SCRIPTS.parents[1] / "rules"),
    }):
        spec.loader.exec_module(module)
    return module


lan = load_addon("android_lan")
tunnel = load_addon("connect_tunnel").addons[0]


def request(method, path, *, peer=PHONE, headers=None, content=b""):
    flow = tflow.tflow()
    flow.client_conn.peername = (peer, 1234)
    flow.request = http.Request.make(method, lan.ORIGIN + path, content, headers or {})
    flow.request.host_header = lan.AUTHORITY
    return flow


class PlaynoteLanTest(unittest.TestCase):
    def setUp(self):
        lan.ISSUED.clear()
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.rules_path = Path(directory.name)
        source = SCRIPTS.parents[1] / "rules"
        for folder in ("definitions", "scenarios", "fixtures"):
            (self.rules_path / folder).mkdir()
        for folder in ("definitions", "scenarios"):
            for path in (source / folder).glob("playnote_native_zip_*.yaml"):
                shutil.copy(path, self.rules_path / folder / path.name)
        shutil.copy(source / "fixtures/playnote-corrupt.zip", self.rules_path / "fixtures")
        self.manager = FileBasedManager(str(self.rules_path))
        self.manager.activate("playnote_native_zip_happy", PHONE)
        rules = patch.object(lan, "RULES", self.manager)
        rules.start()
        self.addCleanup(rules.stop)

    def upstream_rule(self):
        return self.manager.get_definition("playnote_native_zip_upstream")

    def test_catalog_rejects_wrong_source_authority_method_and_query(self):
        wrong_origin = request("GET", lan.CATALOG)
        wrong_origin.request.host_header = "example.test:18742"
        with patch.object(lan, "forward") as forward:
            for flow in (
                request("GET", lan.CATALOG, peer=UNLISTED),
                request("GET", lan.CATALOG + "?other=1"),
                request("GET", lan.CATALOG, headers={"Cookie": "unexpected"}),
                request("HEAD", lan.CATALOG),
                wrong_origin,
            ):
                lan.request(flow)
                self.assertEqual(flow.response.status_code, 403)
            forward.assert_not_called()

    def test_session_accepts_guest_and_exact_synthetic_credentials(self):
        content = json.dumps({
            "gameId": lan.GAME, "releaseVersion": 1, "archiveSHA256": lan.SHA,
        }).encode()
        synthetic = {
            "User-id": "zip-fixture-a",
            "User-U": "zip-fixture-a",
            "User-tk": "fixture-login-zip-fixture-a",
        }
        with patch.object(lan, "forward") as forward:
            for headers, body in (
                ({"User-id": "real-account"}, content),
                ({**synthetic, "User-tk": "unexpected"}, content),
                ({**synthetic, "Authorization": "Bearer unexpected"}, content),
                (synthetic, b'{"releaseVersion":2}'),
                (synthetic, b"invalid json"),
            ):
                flow = request("POST", lan.SESSION, headers=headers, content=body)
                lan.request(flow)
                self.assertEqual(flow.response.status_code, 403)
            forward.assert_not_called()

            for headers in ({}, synthetic):
                flow = request("POST", lan.SESSION, headers=headers, content=content)
                lan.request(flow)
                forward.assert_called_with(
                    flow, lan.SESSION, {key.lower(): value for key, value in headers.items()},
                    upstream=self.upstream_rule(),
                )

    def test_operations_require_a_qa_session(self):
        path = "/game-runtime/native-zip/v1/operations/playerData.get"
        headers = {"Authorization": "Bearer synthetic-session"}
        flow = request("POST", path, headers=headers)
        with patch.object(lan, "forward") as forward:
            lan.request(flow)
            self.assertEqual(flow.response.status_code, 403)
            forward.assert_not_called()

            lan.ISSUED.append(headers["Authorization"])
            lan.request(flow)
            forward.assert_called_once_with(flow, path, headers, upstream=self.upstream_rule())

    def test_existing_scenario_activation_switches_listener(self):
        with patch("llm_proxy.api_server._get_manager", return_value=self.manager):
            client = TestClient(app)
            for scenario in ("happy", "catalog_missing", "zip_corrupt", "runtime_unavailable"):
                scenario_id = "playnote_native_zip_" + scenario
                response = client.post("/api/activate", json={
                    "scenario_id": scenario_id, "client_ip": PHONE,
                })
                self.assertEqual(response.status_code, 200)
                flow = request("GET", lan.CATALOG)
                with patch.object(lan, "forward") as forward:
                    lan.request(flow)
                    if scenario == "catalog_missing":
                        self.assertEqual(flow.response.status_code, 404)
                        self.assertEqual(json.loads(flow.response.content)["data"]["reason"], "release_unavailable")
                        forward.assert_not_called()
                    else:
                        forward.assert_called_once_with(flow, lan.CATALOG, None, upstream=self.upstream_rule())

        flow = request("POST", lan.SESSION, content=json.dumps({
            "gameId": lan.GAME, "releaseVersion": 1, "archiveSHA256": lan.SHA,
        }).encode())
        lan.ISSUED.append("Bearer existing-token")
        operation = request(
            "POST", "/game-runtime/native-zip/v1/operations/playerData.put",
            headers={"Authorization": "Bearer existing-token"},
            content=b'{"namespace":"progress","key":"slot","value":1}',
        )
        with patch.object(lan, "forward") as forward:
            for runtime_flow in (flow, operation):
                lan.request(runtime_flow)
                self.assertEqual(runtime_flow.response.status_code, 503)
            forward.assert_not_called()

    def test_corrupt_zip_uses_generic_binary_response_file(self):
        self.manager.activate("playnote_native_zip_zip_corrupt", PHONE)
        with patch.object(lan, "forward") as forward:
            flow = request("GET", lan.ZIP)
            lan.request(flow)
            self.assertEqual(flow.response.status_code, 200)
            self.assertEqual(len(flow.response.content), 18145)
            self.assertNotEqual(hashlib.sha256(flow.response.content).hexdigest(), lan.SHA)
            self.assertEqual(flow.response.headers["Content-Type"], "application/zip")
            forward.assert_not_called()

    def test_generic_addon_returns_before_forwarding_and_pins_rule(self):
        self.manager.activate("playnote_native_zip_runtime_unavailable", PHONE)
        addon = LLMProxyAddon(self.manager)
        flow = request("POST", lan.SESSION)
        addon.request(flow)
        self.assertEqual(flow.response.status_code, 503)
        self.assertEqual(flow.request.host, MAC)
        self.manager.activate("playnote_native_zip_happy", PHONE)
        addon.response(flow)
        self.assertEqual(flow.response.status_code, 503)

    def test_missing_mock_file_fails_explicitly(self):
        self.manager.update_rule("playnote_native_zip_zip_corrupt", {"body_file": "missing.zip"})
        self.manager.activate("playnote_native_zip_zip_corrupt", PHONE)
        flow = request("GET", lan.ZIP)
        with patch.object(lan, "forward") as forward:
            lan.request(flow)
            self.assertEqual(flow.response.status_code, 502)
            self.assertEqual(json.loads(flow.response.content)["reason"], "mock_body_unavailable")
            forward.assert_not_called()

    def test_existing_after_upstream_rules_preserve_response_behavior(self):
        self.manager.add_rule(InterceptRule(id="legacy", url_pattern="/legacy", status_code=409, body="old"))
        self.manager.create_scenario("legacy")
        self.manager.bind_rule("legacy", "legacy")
        self.manager.activate("legacy", PHONE)
        addon = LLMProxyAddon(self.manager)
        flow = request("GET", "/legacy")
        addon.request(flow)
        self.assertIsNone(flow.response)
        flow.response = http.Response.make(200, b"upstream")
        addon.response(flow)
        self.assertEqual((flow.response.status_code, flow.response.content), (409, b"old"))

    def test_rule_api_roundtrips_and_clears_optional_actions(self):
        with patch("llm_proxy.api_server._get_manager", return_value=self.manager):
            client = TestClient(app)
            created = client.post("/api/rules", json={
                "id": "editable", "url_pattern": "^https://example/zip$", "use_regex": True,
                "respond_without_upstream": True, "body_file": "fixtures/playnote-corrupt.zip",
                "status_code": 503, "delay_ms": 10,
            })
            self.assertEqual(created.status_code, 201)
            self.assertTrue(client.get("/api/rules/editable").json()["respond_without_upstream"])
            updated = client.put("/api/rules/editable", json={
                "respond_without_upstream": False, "body_file": None, "status_code": None,
                "delay_ms": None, "upstream_host": "127.0.0.1", "upstream_port": 18733,
            }).json()
            self.assertIsNone(updated["body_file"])
            self.assertIsNone(updated["status_code"])
            self.assertIsNone(updated["delay_ms"])
            self.assertFalse(updated["respond_without_upstream"])
            self.assertTrue(updated["use_regex"])
            self.assertEqual(updated["upstream_port"], 18733)

    def test_upstream_address_is_read_from_active_rule(self):
        self.manager.update_rule("playnote_native_zip_upstream", {
            "upstream_host": "127.0.0.2", "upstream_port": 19733,
        })
        flow = request("GET", lan.ZIP)
        with patch.object(lan, "HTTPConnection") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b"archive"
            response.getheader.return_value = "application/zip"
            lan.request(flow)
            connect.assert_called_once_with("127.0.0.2", 19733, timeout=5)
        self.assertEqual(flow.response.content, b"archive")

    def test_forward_rewrites_only_expected_catalog(self):
        envelope = {"data": {
            "gameId": lan.GAME, "releaseVersion": 1, "archiveSHA256": lan.SHA,
            "gamePackageUrl": "https://127.0.0.1:18734" + lan.ZIP,
        }}
        with patch.object(lan, "HTTPConnection") as connection:
            upstream = connection.return_value.getresponse.return_value
            upstream.status = 200
            upstream.read.return_value = json.dumps(envelope).encode()
            upstream.getheader.return_value = "application/json"
            flow = request("GET", lan.CATALOG)
            lan.request(flow)
            self.assertEqual(flow.response.status_code, 200)
            self.assertEqual(json.loads(flow.response.content)["data"]["gamePackageUrl"], lan.ORIGIN + lan.ZIP)

            envelope["data"]["gamePackageUrl"] = "https://example.test/archive.zip"
            upstream.read.return_value = json.dumps(envelope).encode()
            lan.request(flow)
            self.assertEqual(flow.response.status_code, 502)

    def test_beacon_blocks_unlisted_connect_and_http_requests(self):
        for hook in (tunnel.http_connect, tunnel.request):
            flow = request("CONNECT", "/", peer=UNLISTED)
            hook(flow)
            self.assertEqual(flow.response.status_code, 403)

            flow = request("CONNECT", "/")
            hook(flow)
            self.assertIsNone(flow.response)
