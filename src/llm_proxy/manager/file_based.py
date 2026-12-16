"""File-based manager - supports single-file, multi-scenario, and rule reuse (definitions + scenarios)."""

import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Dict, List, Optional, Type, TypeVar

if os.name == "nt":
    import msvcrt
else:
    import fcntl

import yaml
from pydantic import BaseModel, ValidationError

from llm_proxy.models import CommunityMockAction, InterceptRule, NetworkCondition, ProxyConfig, ProxyState, RemoteApiCall, ScenarioMetadata

T = TypeVar("T", bound=BaseModel)


def _pydantic_validate(model: Type[T], data: Any) -> T:
    """Pydantic v1/v2 compatible validation."""
    if hasattr(model, "model_validate"):
        return model.model_validate(data)
    return model.parse_obj(data)


def _pydantic_dump(obj: BaseModel) -> Dict[str, Any]:
    """Pydantic v1/v2 compatible dump to dict."""
    return obj.model_dump() if hasattr(obj, "model_dump") else obj.dict()


class RulesFileSchema(BaseModel):
    """Schema for single-file or legacy scenario rules."""

    rules: List[InterceptRule] = []


class ScenarioConfigSchema(ScenarioMetadata):
    """Schema for scenario config - references rule_ids, optional overrides."""

    rule_ids: List[str] = []
    overrides: Dict[str, Dict[str, Any]] = {}
    community_android: Optional[str] = None


class ActivationsSchema(BaseModel):
    """Schema for activations - IP to scenario mapping, optional rule overrides."""

    ip_to_scenario: Dict[str, str] = {}  # client_ip -> scenario_id
    scenario_rule_overrides: Dict[str, List[str]] = {}  # scenario_id -> rule_ids (override scenarios/*.yaml)
    network_conditions: Dict[str, Dict[str, Any]] = {}  # client_ip -> NetworkCondition dict


def _safe_filename(name: str) -> str:
    """Sanitize rule_id for use as filename."""
    return re.sub(r'[^\w\-.]', '_', name).strip("_") or "rule"


def _write_yaml_atomically(path: Path, data: dict) -> None:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    contents = yaml.dump(data, allow_unicode=True, default_flow_style=False)
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(contents)
            stream.close()
            if path.exists():
                temporary.chmod(stat.S_IMODE(path.stat().st_mode))
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


class FileBasedManager:
    """Manager supporting: single-file, multi-scenario, and rule reuse (definitions + scenarios)."""

    def __init__(self, rules_path: str, config: Optional[ProxyConfig] = None):
        self._rules_base = Path(str(rules_path).rstrip("/"))
        self._config = config or ProxyConfig()
        self._state = ProxyState()
        self._single_file = self._rules_base.suffix in (".yaml", ".yml")
        self._reuse_mode = not self._single_file  # directory => definitions + scenarios
        # Inline rules from APPAUTO activate API (scenario_id -> rules), ephemeral, not persisted
        self._scenario_inline_rules: Dict[str, List[InterceptRule]] = {}

    def resolve_body_file_path(self, body_file: str) -> Path:
        """Relative paths are resolved from the directory containing rules.yaml, or rules/ in reuse mode."""
        p = Path(body_file).expanduser()
        if p.is_absolute():
            return p
        base = self._rules_base.parent if self._single_file else self._rules_base
        return (base / p).resolve()

    def _definitions_dir(self) -> Path:
        return self._rules_base / "definitions"

    def _scenarios_dir(self) -> Path:
        return self._rules_base / "scenarios"

    def _remote_calls_dir(self) -> Path:
        """Remote calls live next to rules.yaml (single-file mode) or under rules/ (reuse mode)."""
        if self._single_file:
            return self._rules_base.parent / "remote_calls"
        return self._rules_base / "remote_calls"

    def _remote_call_path(self, call_id: str) -> Path:
        return self._remote_calls_dir() / f"{_safe_filename(call_id)}.yaml"

    def _activations_path(self) -> Path:
        """Activations file: same dir as rules.yaml, or rules/activations.yaml."""
        if self._single_file:
            return self._rules_base.parent / "activations.yaml"
        return self._rules_base / "activations.yaml"

    def _load_activations(self) -> ActivationsSchema:
        path = self._activations_path()
        if path.exists():
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            return _pydantic_validate(ActivationsSchema, data)
        return ActivationsSchema()

    def _save_activations(self, schema: ActivationsSchema) -> None:
        _write_yaml_atomically(self._activations_path(), _pydantic_dump(schema))

    @contextmanager
    def _activation_lock(self):
        # Keep the lock on a separate inode while readers see whole YAML snapshots.
        path = self._activations_path().resolve().with_name(".activations.lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+b") as lock:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _definition_path(self, rule_id: str) -> Path:
        return self._definitions_dir() / f"{_safe_filename(rule_id)}.yaml"

    def _scenario_path(self, scenario_id: str) -> Path:
        return self._scenarios_dir() / f"{_safe_filename(scenario_id)}.yaml"

    def _get_rules_path(self, scenario_id: Optional[str] = None) -> Path:
        """Legacy: path for single-file or old multi-scenario format."""
        if self._single_file:
            return self._rules_base
        filename = f"{scenario_id or 'default'}.yaml"
        return self._rules_base / filename

    def _load_scenario_config(self, scenario_id: str) -> ScenarioConfigSchema:
        path = self._scenario_path(scenario_id)
        if path.exists():
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            return _pydantic_validate(ScenarioConfigSchema, data)
        if scenario_id and scenario_id != "default":
            return self._load_scenario_config("default")
        return ScenarioConfigSchema()

    def get_community_android_variant(self, scenario_id: str) -> Optional[str]:
        if not self._reuse_mode:
            return None
        path = self._scenario_path(scenario_id)
        if not path.is_file():
            return None
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return _pydantic_validate(ScenarioConfigSchema, data).community_android

    def _save_scenario_config(self, scenario_id: str, config: ScenarioConfigSchema) -> None:
        path = self._scenario_path(scenario_id)
        _write_yaml_atomically(
            path, {key: value for key, value in _pydantic_dump(config).items() if value is not None},
        )

    def _load_definition(self, rule_id: str) -> Optional[InterceptRule]:
        path = self._definition_path(rule_id)
        if path.exists():
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            return _pydantic_validate(InterceptRule, data)
        return None

    def get_definition(self, rule_id: str) -> Optional[InterceptRule]:
        """Load rule definition by id."""
        return self._load_definition(rule_id)

    def _save_definition(self, rule: InterceptRule) -> None:
        _write_yaml_atomically(self._definition_path(rule.id), _pydantic_dump(rule))

    def _delete_definition(self, rule_id: str) -> bool:
        path = self._definition_path(rule_id)
        if path.exists():
            path.unlink()
            return True
        return False

    def get_intercept_rules(
        self,
        scenario_id: Optional[str] = None,
        rule_ids_override: Optional[List[str]] = None,
    ) -> List[InterceptRule]:
        """Get rules for scenario. rule_ids_override: use these instead of scenario config (reuse mode)."""
        if self._single_file:
            path = self._get_rules_path()
            if path.exists():
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                schema = _pydantic_validate(RulesFileSchema, data)
                return schema.rules.copy()
            return []

        sid = scenario_id or "default"
        rule_ids = rule_ids_override
        if rule_ids is None:
            config = self._load_scenario_config(sid)
            rule_ids = config.rule_ids
        else:
            config = self._load_scenario_config(sid)

        result: List[InterceptRule] = []
        for rid in rule_ids:
            rule = self._load_definition(rid)
            if rule:
                over = config.overrides.get(rid, {})
                if over:
                    over = over.copy()
                    if over.get("community_mock") is not None:
                        try:
                            over["community_mock"] = _pydantic_validate(CommunityMockAction, over["community_mock"])
                        except ValidationError:
                            continue
                    rule = rule.model_copy(update=over)
                result.append(rule)
        inline = self._scenario_inline_rules.get(sid, [])
        return result + inline

    def get_scenario_id_by_client_ip(self, client_ip: str) -> Optional[str]:
        """Get scenario_id for client IP from activations."""
        acts = self._load_activations()
        return acts.ip_to_scenario.get(client_ip)

    def get_intercept_rules_for_client(self, client_ip: str) -> List[InterceptRule]:
        """Get rules for client by IP (activation). Returns [] if not activated."""
        acts = self._load_activations()
        scenario_id = acts.ip_to_scenario.get(client_ip)
        if not scenario_id:
            return []
        file_rules: List[InterceptRule]
        if self._single_file:
            file_rules = self.get_intercept_rules()
        else:
            rule_ids = acts.scenario_rule_overrides.get(scenario_id)
            file_rules = self.get_intercept_rules(scenario_id, rule_ids)
        inline = self._scenario_inline_rules.get(scenario_id, [])
        return file_rules + inline

    def activate(
        self,
        scenario_id: str,
        client_ip: str,
        rule_ids: Optional[List[str]] = None,
        inline_rules: Optional[List[InterceptRule]] = None,
    ) -> None:
        """Activate scenario for client IP. rule_ids overrides scenario config (reuse mode).
        inline_rules: ephemeral rules from APPAUTO (networkMock, networkDomainRewrite)."""
        with self._activation_lock():
            acts = self._load_activations()
            acts.ip_to_scenario[client_ip] = scenario_id
            if rule_ids is not None and self._reuse_mode:
                acts.scenario_rule_overrides[scenario_id] = rule_ids
            elif scenario_id in acts.scenario_rule_overrides:
                del acts.scenario_rule_overrides[scenario_id]
            if inline_rules:
                self._scenario_inline_rules[scenario_id] = inline_rules.copy()
            else:
                self._scenario_inline_rules.pop(scenario_id, None)
            self._save_activations(acts)

    def deactivate(self, scenario_id: Optional[str] = None, client_ip: Optional[str] = None) -> bool:
        """Deactivate. By scenario_id or client_ip."""
        with self._activation_lock():
            acts = self._load_activations()
            changed = False
            if client_ip and client_ip in acts.ip_to_scenario:
                scenario_from_ip = acts.ip_to_scenario[client_ip]
                del acts.ip_to_scenario[client_ip]
                changed = True
                if scenario_from_ip in self._scenario_inline_rules:
                    del self._scenario_inline_rules[scenario_from_ip]
            if client_ip and client_ip in acts.network_conditions:
                del acts.network_conditions[client_ip]
                changed = True
            if scenario_id:
                to_remove = [ip for ip, sid in acts.ip_to_scenario.items() if sid == scenario_id]
                for ip in to_remove:
                    del acts.ip_to_scenario[ip]
                    changed = True
                if scenario_id in acts.scenario_rule_overrides:
                    del acts.scenario_rule_overrides[scenario_id]
                    changed = True
                if scenario_id in self._scenario_inline_rules:
                    del self._scenario_inline_rules[scenario_id]
                    changed = True
            if changed:
                self._save_activations(acts)
            return changed

    def remove_expected_binding(self, client_ip: str, expected_scenario_id: str) -> bool:
        """Remove only the requested IP binding if the expected scenario still matches."""
        with self._activation_lock():
            acts = self._load_activations()
            if acts.ip_to_scenario.get(client_ip) != expected_scenario_id:
                return False
            del acts.ip_to_scenario[client_ip]
            self._save_activations(acts)
            return True

    def deactivate_all(self) -> int:
        """Deactivate all activations. Returns count of cleared IP bindings."""
        with self._activation_lock():
            acts = self._load_activations()
            count = len(acts.ip_to_scenario)
            has_conditions = bool(acts.network_conditions)
            if count == 0 and not acts.scenario_rule_overrides and not self._scenario_inline_rules and not has_conditions:
                return 0
            acts.ip_to_scenario.clear()
            acts.scenario_rule_overrides.clear()
            acts.network_conditions.clear()
            self._scenario_inline_rules.clear()
            self._save_activations(acts)
            return count

    def list_activations(self) -> Dict[str, Any]:
        """List all activations."""
        acts = self._load_activations()
        return _pydantic_dump(acts)

    def get_config(self) -> ProxyConfig:
        return self._config

    def get_state(self) -> ProxyState:
        return self._state.model_copy(deep=True)

    def add_rule(self, rule: InterceptRule, scenario_id: Optional[str] = None) -> None:
        """Add rule. In reuse mode: save to definitions, optionally bind to scenario."""
        if self._single_file:
            path = self._get_rules_path()
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {} if path.exists() else {}
            schema = _pydantic_validate(RulesFileSchema, data)
            schema.rules = [r for r in schema.rules if r.id != rule.id]
            schema.rules.append(rule)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                yaml.dump(_pydantic_dump(schema), allow_unicode=True, default_flow_style=False),
                encoding="utf-8",
            )
            return

        self._save_definition(rule)
        if scenario_id:
            self.bind_rule(rule.id, scenario_id)

    def remove_rule(self, rule_id: str, scenario_id: Optional[str] = None) -> bool:
        """Remove rule. If scenario_id: unbind from scenario. Else: delete definition and unbind from all."""
        if self._single_file:
            path = self._get_rules_path()
            if not path.exists():
                return False
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            schema = _pydantic_validate(RulesFileSchema, data)
            before = len(schema.rules)
            schema.rules = [r for r in schema.rules if r.id != rule_id]
            if len(schema.rules) < before:
                path.write_text(
                    yaml.dump(_pydantic_dump(schema), allow_unicode=True, default_flow_style=False),
                    encoding="utf-8",
                )
                return True
            return False

        if scenario_id:
            return self.unbind_rule(rule_id, scenario_id)

        with self._activation_lock():
            self._delete_definition(rule_id)
            for p in self._scenarios_dir().glob("*.yaml"):
                sid = p.stem
                config = self._load_scenario_config(sid)
                if rule_id in config.rule_ids:
                    config.rule_ids = [x for x in config.rule_ids if x != rule_id]
                    config.overrides.pop(rule_id, None)
                    self._save_scenario_config(sid, config)
        return True

    def bind_rule(self, rule_id: str, scenario_id: str) -> bool:
        """Bind rule to scenario (reuse mode only)."""
        if not self._reuse_mode:
            return False
        with self._activation_lock():
            if not self._load_definition(rule_id):
                return False
            config = self._load_scenario_config(scenario_id)
            if not self._scenario_path(scenario_id).is_file():
                config.name = None
                config.description = None
            if rule_id not in config.rule_ids:
                config.rule_ids.append(rule_id)
                self._save_scenario_config(scenario_id, config)
        return True

    def unbind_rule(self, rule_id: str, scenario_id: str) -> bool:
        """Unbind rule from scenario (reuse mode only)."""
        if not self._reuse_mode:
            return False
        with self._activation_lock():
            config = self._load_scenario_config(scenario_id)
            if rule_id in config.rule_ids:
                config.rule_ids = [x for x in config.rule_ids if x != rule_id]
                config.overrides.pop(rule_id, None)
                self._save_scenario_config(scenario_id, config)
                return True
        return False

    def list_definitions(self) -> List[InterceptRule]:
        """List all rule definitions (reuse mode only)."""
        if not self._reuse_mode:
            return []
        result: List[InterceptRule] = []
        def_dir = self._definitions_dir()
        if def_dir.exists():
            for p in def_dir.glob("*.yaml"):
                data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
                try:
                    result.append(_pydantic_validate(InterceptRule, data))
                except Exception:
                    pass
        return result

    def list_scenarios(self) -> List[str]:
        """List scenario ids from scenarios directory (reuse mode only)."""
        if not self._reuse_mode:
            return []
        scenarios_dir = self._scenarios_dir()
        if not scenarios_dir.exists():
            return []
        return sorted(p.stem for p in scenarios_dir.glob("*.yaml"))

    def list_scenario_details(self) -> List[dict]:
        """Return display metadata, keeping ID-only listing available to automation."""
        details = []
        for scenario_id in self.list_scenarios():
            try:
                data = yaml.safe_load(self._scenario_path(scenario_id).read_text(encoding="utf-8")) or {}
                metadata = _pydantic_validate(ScenarioMetadata, data)
            except (OSError, yaml.YAMLError, ValidationError):
                metadata = ScenarioMetadata()
            details.append({"id": scenario_id, **_pydantic_dump(metadata)})
        return details

    def create_scenario(self, scenario_id: str, metadata: Optional[ScenarioMetadata] = None) -> Optional[str]:
        """Create empty scenario config. Returns None if created, else error reason."""
        if not self._reuse_mode:
            return "not_reuse_mode"
        with self._activation_lock():
            if self._scenario_path(scenario_id).exists():
                return "exists"
            config = ScenarioConfigSchema(**_pydantic_dump(metadata)) if metadata else ScenarioConfigSchema()
            self._save_scenario_config(scenario_id, config)
        return None

    def update_scenario_metadata(self, scenario_id: str, updates: Dict[str, Any]) -> bool:
        if not self._reuse_mode:
            return False
        path = self._scenario_path(scenario_id)
        with self._activation_lock():
            if not path.is_file():
                return False
            config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            for key in ("name", "description"):
                if key in updates:
                    if updates[key] is None:
                        config.pop(key, None)
                    else:
                        config[key] = updates[key]
            _write_yaml_atomically(path, config)
        return True

    def update_rule(self, rule_id: str, updates: Dict[str, Any]) -> Optional[InterceptRule]:
        """Update a rule definition. Returns updated rule or None if not found. id cannot be changed."""
        existing = self._load_definition(rule_id)
        if not existing:
            return None
        allowed = {"url_pattern", "name", "description", "community_mock", "status_code", "respond_without_upstream", "body", "body_file", "use_regex", "upstream_host", "upstream_port", "delay_ms", "throttle_kbps", "packet_loss_rate"}
        d = _pydantic_dump(existing)
        d.update({k: v for k, v in updates.items() if k in allowed})
        updated = _pydantic_validate(InterceptRule, d)
        self._save_definition(updated)
        return updated

    def set_network_condition(self, client_ip: str, condition: NetworkCondition) -> None:
        """Set network condition for a client IP. Persisted to activations.yaml."""
        with self._activation_lock():
            acts = self._load_activations()
            acts.network_conditions[client_ip] = _pydantic_dump(condition)
            self._save_activations(acts)

    def get_network_condition(self, client_ip: str) -> Optional[NetworkCondition]:
        """Get network condition for a client IP. Returns None if not set."""
        acts = self._load_activations()
        data = acts.network_conditions.get(client_ip)
        if data:
            return _pydantic_validate(NetworkCondition, data)
        return None

    def clear_network_condition(self, client_ip: str) -> bool:
        """Clear network condition for a client IP. Returns True if existed."""
        with self._activation_lock():
            acts = self._load_activations()
            if client_ip in acts.network_conditions:
                del acts.network_conditions[client_ip]
                self._save_activations(acts)
                return True
            return False

    def list_network_conditions(self) -> Dict[str, NetworkCondition]:
        """List all active network conditions, keyed by client IP."""
        acts = self._load_activations()
        result: Dict[str, NetworkCondition] = {}
        for ip, data in acts.network_conditions.items():
            result[ip] = _pydantic_validate(NetworkCondition, data)
        return result

    def record_request(self, request: dict) -> None:
        self._state.recorded_requests.append(request)

    def get_recorded_requests(
        self, url_pattern: Optional[str] = None, limit: int = 100
    ) -> List[dict]:
        requests = self._state.recorded_requests[-limit:]
        if url_pattern:
            requests = [r for r in requests if url_pattern in r.get("url", "")]
        return list(reversed(requests))

    def get_last_request_for_ip(self, client_ip: str) -> Optional[dict]:
        """Most recent recorded request for client IP, or None."""
        for req in reversed(self._state.recorded_requests):
            if req.get("client_ip") == client_ip:
                return req
        return None

    # --- Remote API calls ---

    def list_remote_calls(self) -> List[RemoteApiCall]:
        result: List[RemoteApiCall] = []
        d = self._remote_calls_dir()
        if not d.exists():
            return result
        for p in sorted(d.glob("*.yaml")):
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            try:
                result.append(_pydantic_validate(RemoteApiCall, data))
            except Exception:
                pass
        return result

    def get_remote_call(self, call_id: str) -> Optional[RemoteApiCall]:
        path = self._remote_call_path(call_id)
        if not path.exists():
            return None
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        try:
            return _pydantic_validate(RemoteApiCall, data)
        except Exception:
            return None

    def save_remote_call(self, call: RemoteApiCall) -> None:
        path = self._remote_call_path(call.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            yaml.dump(_pydantic_dump(call), allow_unicode=True, default_flow_style=False, sort_keys=False),
            encoding="utf-8",
        )

    def delete_remote_call(self, call_id: str) -> bool:
        path = self._remote_call_path(call_id)
        if path.exists():
            path.unlink()
            return True
        return False
