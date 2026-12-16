from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from llm_proxy.api_server import app
from llm_proxy.manager.file_based import FileBasedManager


class ScenarioEditorMetadataTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.rules_dir = Path(directory.name)
        (self.rules_dir / "definitions").mkdir()
        (self.rules_dir / "scenarios").mkdir()
        self.manager = FileBasedManager(directory.name)
        manager_patch = patch("llm_proxy.api_server._get_manager", return_value=self.manager)
        manager_patch.start()
        self.addCleanup(manager_patch.stop)
        self.client = TestClient(app)

    def test_legacy_list_stays_compatible_and_metadata_is_optional(self):
        (self.rules_dir / "scenarios/legacy.yaml").write_text("rule_ids: []\n", encoding="utf-8")
        (self.rules_dir / "scenarios/invalid.yaml").write_text("rule_ids: [\n", encoding="utf-8")
        self.assertEqual(self.client.get("/api/scenarios").json(), ["invalid", "legacy"])
        self.assertEqual(self.client.get("/api/scenarios/details").json(), [
            {"id": "invalid", "name": None, "description": None},
            {"id": "legacy", "name": None, "description": None},
        ])

    def test_metadata_edits_preserve_rule_order_overrides_and_activation(self):
        path = self.rules_dir / "scenarios/fixture.yaml"
        path.write_text(
            "community_android: portrait\nrule_ids: [one]\noverrides: {one: {status_code: 404}}\n",
            encoding="utf-8",
        )
        self.manager.activate("fixture", "10.0.0.2")
        self.assertEqual(self.client.put("/api/scenarios/fixture", json={
            "name": "竖屏场景", "description": "打开游戏", "rule_ids": [],
        }).status_code, 200)
        for rule_id in ("one", "two"):
            self.assertEqual(self.client.post("/api/rules", json={
                "id": rule_id, "name": f"规则 {rule_id}", "url_pattern": "/test",
                "scenario_id": "fixture", "status_code": 200,
            }).status_code, 201)
        self.assertEqual(self.client.put("/api/rules/one", json={"name": "调整后的规则"}).status_code, 200)
        rules = self.manager.get_intercept_rules_for_client("10.0.0.2")
        self.assertEqual([(r.id, r.name, r.status_code) for r in rules], [
            ("one", "调整后的规则", 404), ("two", "规则 two", 200),
        ])
        self.assertEqual(self.manager.get_community_android_variant("fixture"), "portrait")
        self.assertEqual(self.client.put("/api/scenarios/fixture", json={"description": None}).status_code, 200)
        self.assertEqual(self.client.get("/api/scenarios/details").json(), [
            {"id": "fixture", "name": "竖屏场景", "description": None},
        ])
        self.assertEqual(self.client.put("/api/scenarios/absent", json={"name": "未知"}).status_code, 404)

    def test_create_scenario_stores_display_text(self):
        response = self.client.post("/api/scenarios", json={
            "scenario_id": "test", "name": "小游戏", "description": "测试下载",
        })
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.client.get("/api/scenarios/details").json(), [
            {"id": "test", "name": "小游戏", "description": "测试下载"},
        ])
