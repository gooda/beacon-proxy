"""REST API for activation - UI automation calls to activate scenario rules."""

import os
from pathlib import Path

_STATIC_DIR = Path(__file__).parent / "static"
_EDITOR_HTML_PATH = _STATIC_DIR / "editor.html"
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from llm_proxy.generator import generate_network_condition, generate_rules_from_requirement
from llm_proxy.manager.file_based import FileBasedManager
from llm_proxy.models import CommunityMockAction, InterceptRule, NetworkCondition, ProxyConfig, RemoteApiCall, ScenarioMetadata
from llm_proxy.remote_call import (
    execute_sync as _remote_call_execute_sync,
    submit_async as _remote_call_submit_async,
    get_call as _remote_call_get,
    list_calls as _remote_call_list,
)

app = FastAPI(title="Beacon Proxy API", version="0.1.0")
app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")


def _inline_rule_to_intercept_rule(r: Dict[str, Any]) -> InterceptRule:
    """Convert APPAUTO inline rule dict to InterceptRule."""
    rid = r.get("id") or f"inline_{hash(str(r)) % 10**8}"
    url = r.get("url") or r.get("url_pattern") or ""
    return InterceptRule(
        id=str(rid),
        url_pattern=url,
        name=r.get("name"),
        description=r.get("description"),
        status_code=r.get("status_code"),
        respond_without_upstream=r.get("respond_without_upstream", False),
        body=r.get("body") or r.get("response"),
        body_file=r.get("body_file"),
        use_regex=r.get("use_regex", False),
        upstream_host=r.get("upstream_host"),
        upstream_port=r.get("upstream_port"),
        delay_ms=r.get("delay_ms"),
        throttle_kbps=r.get("throttle_kbps"),
        packet_loss_rate=r.get("packet_loss_rate"),
    )


def _get_cert_dir() -> Path:
    """mitmproxy 证书目录，默认 ~/.mitmproxy"""
    return Path(os.environ.get("BEACON_PROXY_CONFDIR", os.path.expanduser("~/.mitmproxy")))


_MANAGER_CACHE: Dict[str, FileBasedManager] = {}


def _get_manager() -> FileBasedManager:
    """Cached per-rules-path manager so in-memory state (recorded_requests) survives across requests."""
    path = os.environ.get("LLM_PROXY_RULES", "rules.yaml")
    mgr = _MANAGER_CACHE.get(path)
    if mgr is None:
        mgr = FileBasedManager(path, ProxyConfig())
        _MANAGER_CACHE[path] = mgr
    return mgr


class NetworkConditionInline(BaseModel):
    """Inline network condition for activate request."""

    airplane_mode: bool = False
    delay_ms: Optional[int] = Field(default=None, ge=0, le=60000)
    throttle_kbps: Optional[int] = Field(default=None, ge=0, le=102400)
    packet_loss_rate: Optional[float] = Field(default=None, ge=0.0, le=1.0)


class ActivateRequest(BaseModel):
    scenario_id: str
    client_ip: str
    rule_ids: Optional[List[str]] = None
    rules: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description="Inline rules (APPAUTO). url/url_pattern, status_code, response/body, upstream_host, upstream_port",
    )
    network_condition: Optional[NetworkConditionInline] = Field(
        default=None,
        description="Network condition for this IP (weak network, airplane mode). Optional.",
    )


class ActivateResponse(BaseModel):
    ok: bool
    message: str


class GenerateRequest(BaseModel):
    """根据代理需求生成规则并生效。"""

    requirement: str = Field(..., description="自然语言需求，如：登录失败、购物车空、/api/xxx 返回 500")
    scenario_id: str = Field(default="default", description="场景 ID")
    client_ip: str = Field(..., description="客户端 IP（被测设备），用于激活")


class GenerateResponse(BaseModel):
    ok: bool
    message: str
    rule_ids: List[str] = Field(default_factory=list, description="生成的规则 ID 列表")


@app.post("/api/generate", response_model=GenerateResponse)
def generate_and_activate(req: GenerateRequest) -> GenerateResponse:
    """
    根据代理需求自动生成规则或网络条件、写入服务并激活。

    支持需求格式：
    - 网络条件：飞行模式、断网、弱网、弱网3G、弱网4G、高延迟、慢网
    - 预设：登录失败、购物车空
    - X 返回 Y：如「登录 返回 500」
    - X 空：如「购物车 空」
    - 直接 URL：/api/login
    """
    manager = _get_manager()

    # 优先尝试网络条件
    condition = generate_network_condition(req.requirement)
    if condition:
        manager.set_network_condition(req.client_ip, condition)
        desc = req.requirement.strip()
        return GenerateResponse(
            ok=True,
            message=f"已设置网络条件「{desc}」-> {req.client_ip}",
            rule_ids=[],
        )

    rules = generate_rules_from_requirement(req.requirement)
    if not rules:
        raise HTTPException(status_code=400, detail="无法解析需求，请使用：飞行模式、弱网、登录失败、购物车空、X 返回 Y、X 空 或 /api/xxx")

    rule_ids: List[str] = []
    for rule in rules:
        manager.add_rule(rule, req.scenario_id)
        rule_ids.append(rule.id)

    manager.activate(req.scenario_id, req.client_ip, rule_ids)
    return GenerateResponse(
        ok=True,
        message=f"已生成 {len(rule_ids)} 条规则并激活：{req.scenario_id} -> {req.client_ip}",
        rule_ids=rule_ids,
    )


@app.post("/api/activate", response_model=ActivateResponse)
def activate(req: ActivateRequest) -> ActivateResponse:
    """Activate scenario rules for client IP. UI automation calls this before running tests.
    Supports rule_ids (from definitions), rules (inline from APPAUTO), and network_condition (weak network / airplane mode).
    """
    manager = _get_manager()
    inline_rules: Optional[List[InterceptRule]] = None
    if req.rules:
        inline_rules = [_inline_rule_to_intercept_rule(r) for r in req.rules]
    manager.activate(req.scenario_id, req.client_ip, req.rule_ids, inline_rules)

    # Set network condition if provided
    if req.network_condition:
        condition = NetworkCondition(
            airplane_mode=req.network_condition.airplane_mode,
            delay_ms=req.network_condition.delay_ms,
            throttle_kbps=req.network_condition.throttle_kbps,
            packet_loss_rate=req.network_condition.packet_loss_rate,
        )
        manager.set_network_condition(req.client_ip, condition)

    rules_desc = f" rule_ids={req.rule_ids}" if req.rule_ids else ""
    if inline_rules:
        rules_desc += f" inline={len(inline_rules)}" if rules_desc else f"inline={len(inline_rules)}"
    if req.network_condition:
        nc = req.network_condition
        if nc.airplane_mode:
            rules_desc += " network=airplane_mode"
        else:
            parts = []
            if nc.delay_ms: parts.append(f"{nc.delay_ms}ms")
            if nc.throttle_kbps: parts.append(f"{nc.throttle_kbps}KB/s")
            if nc.packet_loss_rate: parts.append(f"loss={nc.packet_loss_rate}")
            if parts:
                rules_desc += f" network={'+'.join(parts)}"
    return ActivateResponse(
        ok=True,
        message=f"Activated scenario {req.scenario_id} for IP {req.client_ip}" + (f" {rules_desc}" if rules_desc else ""),
    )


@app.delete("/api/activate/{scenario_id}", response_model=ActivateResponse)
def deactivate_by_scenario(scenario_id: str) -> ActivateResponse:
    """Deactivate all activations for scenario."""
    manager = _get_manager()
    if manager.deactivate(scenario_id=scenario_id):
        return ActivateResponse(ok=True, message=f"Deactivated scenario {scenario_id}")
    raise HTTPException(status_code=404, detail=f"Scenario {scenario_id} not found in activations")


@app.delete("/api/activate/ip/{client_ip}", response_model=ActivateResponse)
def deactivate_by_ip(client_ip: str) -> ActivateResponse:
    """Deactivate activation for client IP."""
    manager = _get_manager()
    if manager.deactivate(client_ip=client_ip):
        return ActivateResponse(ok=True, message=f"Deactivated IP {client_ip}")
    raise HTTPException(status_code=404, detail=f"IP {client_ip} not found in activations")


@app.delete("/api/activate/ip/{client_ip}/binding", response_model=ActivateResponse)
def remove_expected_binding(client_ip: str, expected_scenario_id: str) -> ActivateResponse:
    if _get_manager().remove_expected_binding(client_ip, expected_scenario_id):
        return ActivateResponse(ok=True, message=f"Removed binding for IP {client_ip}")
    raise HTTPException(status_code=409, detail="Activation changed")


@app.delete("/api/activate", response_model=ActivateResponse)
def deactivate_all() -> ActivateResponse:
    """Deactivate all activations. Clears all IP-scenario bindings and rule overrides."""
    manager = _get_manager()
    count = manager.deactivate_all()
    if count > 0:
        return ActivateResponse(ok=True, message=f"Deactivated all activations ({count} IPs cleared)")
    return ActivateResponse(ok=True, message="No activations to clear")


@app.get("/api/activate")
def list_activations() -> dict:
    """List all activations (ip_to_scenario, scenario_rule_overrides)."""
    manager = _get_manager()
    return manager.list_activations()


@app.get("/api/activate/ip/{client_ip}")
def get_activation_for_ip(client_ip: str) -> dict:
    """Get scenario_id and rules for client IP."""
    manager = _get_manager()
    scenario_id = manager.get_scenario_id_by_client_ip(client_ip)
    if not scenario_id:
        raise HTTPException(status_code=404, detail=f"No activation for IP {client_ip}")
    rules = manager.get_intercept_rules_for_client(client_ip)
    return {
        "client_ip": client_ip,
        "scenario_id": scenario_id,
        "rule_count": len(rules),
        "rules": [{"id": r.id, "url_pattern": r.url_pattern} for r in rules],
    }


# --- 网络条件 API（弱网模拟、飞行模式）---


class NetworkConditionRequest(BaseModel):
    """Set network condition for a client IP."""

    client_ip: str
    airplane_mode: bool = False
    delay_ms: Optional[int] = Field(default=None, ge=0, le=60000, description="延迟(ms)")
    throttle_kbps: Optional[int] = Field(default=None, ge=0, le=102400, description="限速(KB/s)")
    packet_loss_rate: Optional[float] = Field(default=None, ge=0.0, le=1.0, description="丢包率")


class NetworkConditionResponse(BaseModel):
    ok: bool
    message: str
    condition: Optional[Dict[str, Any]] = None


@app.post("/api/network-condition", response_model=NetworkConditionResponse)
def set_network_condition(req: NetworkConditionRequest) -> NetworkConditionResponse:
    """设置客户端 IP 的网络条件（弱网模拟、飞行模式）。"""
    manager = _get_manager()
    condition = NetworkCondition(
        airplane_mode=req.airplane_mode,
        delay_ms=req.delay_ms,
        throttle_kbps=req.throttle_kbps,
        packet_loss_rate=req.packet_loss_rate,
    )
    manager.set_network_condition(req.client_ip, condition)
    cond_dict = condition.model_dump() if hasattr(condition, "model_dump") else condition.dict()
    return NetworkConditionResponse(ok=True, message=f"Network condition set for {req.client_ip}", condition=cond_dict)


@app.get("/api/network-condition")
def list_network_conditions() -> Dict[str, Any]:
    """列出所有客户端的网络条件。"""
    manager = _get_manager()
    conditions = manager.list_network_conditions()
    return {ip: (c.model_dump() if hasattr(c, "model_dump") else c.dict()) for ip, c in conditions.items()}


@app.get("/api/network-condition/{client_ip}")
def get_network_condition(client_ip: str) -> Dict[str, Any]:
    """查询某 IP 的网络条件。"""
    manager = _get_manager()
    condition = manager.get_network_condition(client_ip)
    if not condition:
        raise HTTPException(status_code=404, detail=f"No network condition for {client_ip}")
    cond_dict = condition.model_dump() if hasattr(condition, "model_dump") else condition.dict()
    return {"client_ip": client_ip, **cond_dict}


@app.delete("/api/network-condition/{client_ip}", response_model=NetworkConditionResponse)
def clear_network_condition(client_ip: str) -> NetworkConditionResponse:
    """清除某 IP 的网络条件。"""
    manager = _get_manager()
    if manager.clear_network_condition(client_ip):
        return NetworkConditionResponse(ok=True, message=f"Cleared network condition for {client_ip}")
    raise HTTPException(status_code=404, detail=f"No network condition for {client_ip}")


@app.delete("/api/network-condition", response_model=NetworkConditionResponse)
def clear_all_network_conditions() -> NetworkConditionResponse:
    """清除所有网络条件。"""
    manager = _get_manager()
    conditions = manager.list_network_conditions()
    for ip in list(conditions.keys()):
        manager.clear_network_condition(ip)
    return NetworkConditionResponse(ok=True, message=f"Cleared {len(conditions)} network conditions")


# --- 规则 CRUD API（编辑器用）---

def _rule_to_dict(r: InterceptRule) -> dict:
    d = r.model_dump() if hasattr(r, "model_dump") else r.dict()
    return d


class RuleCreate(BaseModel):
    """Create rule request."""

    id: Optional[str] = None
    url_pattern: str
    name: Optional[str] = None
    description: Optional[str] = None
    status_code: Optional[int] = None
    community_mock: Optional[CommunityMockAction] = None
    respond_without_upstream: bool = False
    body: Optional[str] = None
    body_file: Optional[str] = None
    use_regex: bool = False
    upstream_host: Optional[str] = None
    upstream_port: Optional[int] = None
    scenario_id: Optional[str] = None
    delay_ms: Optional[int] = None
    throttle_kbps: Optional[int] = None
    packet_loss_rate: Optional[float] = None


class RuleUpdate(BaseModel):
    """Update rule request - partial."""

    url_pattern: Optional[str] = None
    name: Optional[str] = None
    description: Optional[str] = None
    status_code: Optional[int] = None
    community_mock: Optional[CommunityMockAction] = None
    respond_without_upstream: Optional[bool] = None
    body: Optional[str] = None
    body_file: Optional[str] = None
    use_regex: Optional[bool] = None
    upstream_host: Optional[str] = None
    upstream_port: Optional[int] = None
    delay_ms: Optional[int] = None
    throttle_kbps: Optional[int] = None
    packet_loss_rate: Optional[float] = None


class BindRequest(BaseModel):
    scenario_id: str


@app.get("/api/rules/definitions")
def list_rule_definitions() -> List[dict]:
    """List all rule definitions (reuse mode)."""
    manager = _get_manager()
    rules = manager.list_definitions()
    return [_rule_to_dict(r) for r in rules]


@app.get("/api/rules")
def list_rules(scenario_id: Optional[str] = None) -> List[dict]:
    """List rules for scenario (or default)."""
    manager = _get_manager()
    rules = manager.get_intercept_rules(scenario_id)
    return [_rule_to_dict(r) for r in rules]


@app.get("/api/scenarios")
def list_scenarios() -> List[str]:
    """List scenario ids (reuse mode)."""
    manager = _get_manager()
    return manager.list_scenarios()


@app.get("/api/scenarios/details")
def list_scenario_details() -> List[dict]:
    return _get_manager().list_scenario_details()


class ScenarioCreate(ScenarioMetadata):
    scenario_id: str


@app.post("/api/scenarios", status_code=201)
def create_scenario_api(req: ScenarioCreate) -> dict:
    """Create new scenario (reuse mode)."""
    manager = _get_manager()
    metadata = ScenarioMetadata(name=req.name, description=req.description)
    err = manager.create_scenario(req.scenario_id, metadata)
    if err is None:
        return {"ok": True, "scenario_id": req.scenario_id}
    if err == "exists":
        raise HTTPException(status_code=400, detail=f"场景 {req.scenario_id} 已存在")
    raise HTTPException(
        status_code=400,
        detail="需要目录模式：请将 LLM_PROXY_RULES 或 --rules 指向 rules 目录（含 definitions/ 和 scenarios/），而非单文件",
    )


@app.put("/api/scenarios/{scenario_id}")
def update_scenario_metadata(scenario_id: str, req: ScenarioMetadata) -> dict:
    if not _get_manager().update_scenario_metadata(scenario_id, req.model_dump(exclude_unset=True)):
        raise HTTPException(status_code=404, detail=f"场景 {scenario_id} 不存在")
    return {"ok": True, "scenario_id": scenario_id}


@app.post("/api/rules", status_code=201)
def create_rule(req: RuleCreate) -> dict:
    """Create rule, optionally bind to scenario."""
    manager = _get_manager()
    rid = req.id or f"rule_{len(manager.list_definitions()) + 1}"
    rule = InterceptRule(
        id=rid,
        url_pattern=req.url_pattern,
        name=req.name,
        description=req.description,
        community_mock=req.community_mock,
        status_code=req.status_code,
        respond_without_upstream=req.respond_without_upstream,
        body=req.body,
        body_file=req.body_file,
        use_regex=req.use_regex,
        upstream_host=req.upstream_host,
        upstream_port=req.upstream_port,
        delay_ms=req.delay_ms,
        throttle_kbps=req.throttle_kbps,
        packet_loss_rate=req.packet_loss_rate,
    )
    manager.add_rule(rule, req.scenario_id)
    return _rule_to_dict(rule)


@app.get("/api/rules/{rule_id}")
def get_rule(rule_id: str) -> dict:
    """Get single rule by id (from definitions)."""
    manager = _get_manager()
    rule = manager.get_definition(rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail=f"Rule {rule_id} not found")
    return _rule_to_dict(rule)


@app.put("/api/rules/{rule_id}")
def update_rule(rule_id: str, req: RuleUpdate) -> dict:
    """Update rule definition."""
    manager = _get_manager()
    updates = req.model_dump(exclude_unset=True)
    # Explicit null clears optional actions. Required matching flags keep their defaults.
    updates = {
        key: value for key, value in updates.items()
        if value is not None or key not in {"url_pattern", "use_regex", "respond_without_upstream"}
    }
    rule = manager.update_rule(rule_id, updates)
    if not rule:
        raise HTTPException(status_code=404, detail=f"Rule {rule_id} not found")
    return _rule_to_dict(rule)


@app.delete("/api/rules/{rule_id}")
def delete_rule(rule_id: str, scenario_id: Optional[str] = None) -> dict:
    """Delete rule. scenario_id: unbind only. Omit: delete definition."""
    manager = _get_manager()
    if scenario_id:
        if manager.unbind_rule(rule_id, scenario_id):
            return {"ok": True, "message": f"Unbound {rule_id} from {scenario_id}"}
        raise HTTPException(status_code=404, detail=f"Rule {rule_id} not bound to {scenario_id}")
    if manager.remove_rule(rule_id):
        return {"ok": True, "message": f"Deleted rule {rule_id}"}
    raise HTTPException(status_code=404, detail=f"Rule {rule_id} not found")


@app.post("/api/rules/{rule_id}/bind")
def bind_rule_to_scenario(rule_id: str, req: BindRequest) -> dict:
    """Bind rule to scenario."""
    manager = _get_manager()
    if manager.bind_rule(rule_id, req.scenario_id):
        return {"ok": True, "message": f"Bound {rule_id} to {req.scenario_id}"}
    raise HTTPException(status_code=404, detail=f"Rule {rule_id} not found or not in reuse mode")


@app.delete("/api/rules/{rule_id}/bind/{scenario_id}")
def unbind_rule_from_scenario(rule_id: str, scenario_id: str) -> dict:
    """Unbind rule from scenario."""
    manager = _get_manager()
    if manager.unbind_rule(rule_id, scenario_id):
        return {"ok": True, "message": f"Unbound {rule_id} from {scenario_id}"}
    raise HTTPException(status_code=404, detail=f"Rule {rule_id} not bound to {scenario_id}")


# --- 远端 API 调用（出站调用配置，不走 mitmproxy 拦截链路）---


class RemoteCallCreate(BaseModel):
    """Create/update remote API call definition."""

    id: str
    description: Optional[str] = None
    method: str = "GET"
    url: str
    headers: Optional[Dict[str, str]] = None
    query_params: Optional[Dict[str, str]] = None
    body: Optional[Any] = None
    body_type: str = "json"
    timeout_ms: int = 10000


class RemoteCallUpdate(BaseModel):
    """Partial update for remote API call."""

    description: Optional[str] = None
    method: Optional[str] = None
    url: Optional[str] = None
    headers: Optional[Dict[str, str]] = None
    query_params: Optional[Dict[str, str]] = None
    body: Optional[Any] = None
    body_type: Optional[str] = None
    timeout_ms: Optional[int] = None


class RemoteCallInvokeRequest(BaseModel):
    """Invoke request body. variables 注入模板（P1+），timeout_ms 可覆盖。"""

    variables: Optional[Dict[str, Any]] = None
    client_ip: Optional[str] = None
    timeout_ms: Optional[int] = None


class RemoteCallInvokeInline(RemoteCallCreate):
    """一次性调用：body 内含完整定义，不落库。id 字段仍必填用于追踪。"""

    variables: Optional[Dict[str, Any]] = None
    client_ip: Optional[str] = None


def _pd_dump(obj, **kwargs):
    if hasattr(obj, "model_dump"):
        return obj.model_dump(**kwargs)
    return obj.dict(**{("exclude_none" if k == "exclude_none" else k): v for k, v in kwargs.items()})


def _remote_call_to_dict(c: RemoteApiCall) -> dict:
    return _pd_dump(c)


@app.get("/api/remote-calls")
def list_remote_calls() -> List[dict]:
    """列出所有远端调用定义。"""
    manager = _get_manager()
    return [_remote_call_to_dict(c) for c in manager.list_remote_calls()]


# 注意：/calls 与 /calls/{call_id} 必须在 /{call_id} 之前声明，避免路由冲突。
@app.get("/api/remote-calls/calls")
def list_remote_call_results(limit: int = 100) -> List[dict]:
    """最近 N 条调用结果（内存环形 buffer，默认保留 100 条 / 10 分钟）。"""
    if limit < 1 or limit > 500:
        raise HTTPException(status_code=400, detail="limit must be between 1 and 500")
    return [_pd_dump(r) for r in _remote_call_list(limit)]


@app.get("/api/remote-calls/calls/{call_id}")
def get_remote_call_result(call_id: str) -> dict:
    """查询单次调用结果。async 模式下轮询用。"""
    r = _remote_call_get(call_id)
    if not r:
        raise HTTPException(status_code=404, detail=f"Call {call_id} not found or expired")
    return _pd_dump(r)


@app.get("/api/remote-calls/{call_id}")
def get_remote_call(call_id: str) -> dict:
    """按 id 查询单个远端调用定义。"""
    manager = _get_manager()
    c = manager.get_remote_call(call_id)
    if not c:
        raise HTTPException(status_code=404, detail=f"Remote call {call_id} not found")
    return _remote_call_to_dict(c)


@app.post("/api/remote-calls", status_code=201)
def create_remote_call(req: RemoteCallCreate) -> dict:
    """新增远端调用定义。"""
    manager = _get_manager()
    if manager.get_remote_call(req.id):
        raise HTTPException(status_code=400, detail=f"Remote call {req.id} already exists")
    call = RemoteApiCall(**_pd_dump(req))
    manager.save_remote_call(call)
    return _remote_call_to_dict(call)


@app.put("/api/remote-calls/{call_id}")
def update_remote_call(call_id: str, req: RemoteCallUpdate) -> dict:
    """更新远端调用定义（部分字段）。"""
    manager = _get_manager()
    existing = manager.get_remote_call(call_id)
    if not existing:
        raise HTTPException(status_code=404, detail=f"Remote call {call_id} not found")
    updates = _pd_dump(req, exclude_none=True)
    d = _pd_dump(existing)
    d.update(updates)
    updated = RemoteApiCall(**d)
    manager.save_remote_call(updated)
    return _remote_call_to_dict(updated)


@app.delete("/api/remote-calls/{call_id}")
def delete_remote_call(call_id: str) -> dict:
    """删除远端调用定义。"""
    manager = _get_manager()
    if manager.delete_remote_call(call_id):
        return {"ok": True, "message": f"Deleted remote call {call_id}"}
    raise HTTPException(status_code=404, detail=f"Remote call {call_id} not found")


def _build_device_context(
    manager: FileBasedManager,
    client_ip: Optional[str],
    http_req: Optional[Request],
    caller_variables: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """构建模板变量上下文：用户 variables 平铺 + device.* 子树。

    client_ip 优先级：body.client_ip > HTTP 源 IP。
    """
    ctx: Dict[str, Any] = dict(caller_variables or {})

    ip = client_ip
    if not ip and http_req is not None and http_req.client is not None:
        ip = http_req.client.host

    device: Dict[str, Any] = {"client_ip": ip or ""}
    if ip:
        scenario_id = manager.get_scenario_id_by_client_ip(ip)
        if scenario_id:
            device["scenario_id"] = scenario_id
        last = manager.get_last_request_for_ip(ip)
        if last:
            device["last_request"] = {
                "url": last.get("url", ""),
                "method": last.get("method", ""),
                "path": last.get("path", ""),
                "scenario_id": last.get("scenario_id") or "",
                "headers": last.get("headers") or {},
                "query": last.get("query") or {},
            }
    ctx["device"] = device
    return ctx


def _invoke(call: RemoteApiCall, ctx: Dict[str, Any], timeout_ms: Optional[int], mode: str) -> dict:
    if mode == "async":
        res = _remote_call_submit_async(call, variables=ctx, timeout_ms_override=timeout_ms)
    else:
        res = _remote_call_execute_sync(call, variables=ctx, timeout_ms_override=timeout_ms)
    return _pd_dump(res)


@app.post("/api/remote-calls/{call_id}/invoke")
def invoke_remote_call(
    call_id: str,
    req: Optional[RemoteCallInvokeRequest] = None,
    http_req: Request = None,
    mode: str = "sync",
) -> dict:
    """按 id 触发远端调用。

    ?mode=sync (默认)：阻塞返回最终结果。
    ?mode=async：立即返回 pending + call_id，稍后用 GET /api/remote-calls/calls/{id} 查询。

    模板变量 = caller variables + device.* 自动上下文。
    """
    if mode not in ("sync", "async"):
        raise HTTPException(status_code=400, detail="mode must be sync or async")
    manager = _get_manager()
    call = manager.get_remote_call(call_id)
    if not call:
        raise HTTPException(status_code=404, detail=f"Remote call {call_id} not found")
    client_ip = req.client_ip if req else None
    variables = req.variables if req else None
    timeout_ms = req.timeout_ms if req else None
    ctx = _build_device_context(manager, client_ip, http_req, variables)
    return _invoke(call, ctx, timeout_ms, mode)


@app.post("/api/remote-calls/invoke")
def invoke_remote_call_inline(
    req: RemoteCallInvokeInline, http_req: Request = None, mode: str = "sync"
) -> dict:
    """一次性触发（不落库）。body 内含完整定义 + variables。支持 ?mode=async。"""
    if mode not in ("sync", "async"):
        raise HTTPException(status_code=400, detail="mode must be sync or async")
    manager = _get_manager()
    call_fields = {k: v for k, v in _pd_dump(req).items() if k not in ("variables", "client_ip")}
    call = RemoteApiCall(**call_fields)
    ctx = _build_device_context(manager, req.client_ip, http_req, req.variables)
    return _invoke(call, ctx, req.timeout_ms if req.timeout_ms else None, mode)


# --- 规则编辑器 ---

@app.get("/rules", response_class=HTMLResponse)
@app.get("/editor", response_class=HTMLResponse)
def rule_editor_page() -> HTMLResponse:
    """规则编辑器单页。"""
    if _EDITOR_HTML_PATH.exists():
        return HTMLResponse(content=_EDITOR_HTML_PATH.read_text(encoding="utf-8"))
    raise HTTPException(status_code=404, detail="Editor not found")


# --- 证书安装 ---

@app.get("/certificate", response_class=HTMLResponse)
def certificate_install_page() -> HTMLResponse:
    """证书安装说明页，含各平台下载链接。设备配置代理后访问此页面下载证书。"""
    cert_dir = _get_cert_dir()
    cer_path = cert_dir / "mitmproxy-ca-cert.cer"
    pem_path = cert_dir / "mitmproxy-ca-cert.pem"
    has_cer = cer_path.exists()
    has_pem = pem_path.exists()
    if not has_cer and not has_pem:
        html = _cert_error_html("证书尚未生成，请先启动代理 (beacon-proxy start) 后再访问。")
        return HTMLResponse(content=html, status_code=503)

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Beacon Proxy 证书安装</title>
  <style>
    body {{ font-family: -apple-system, sans-serif; max-width: 600px; margin: 2em auto; padding: 0 1em; }}
    h1 {{ font-size: 1.25em; }}
    .btn {{ display: inline-block; margin: 0.5em 0.5em 0.5em 0; padding: 0.6em 1.2em; background: #007aff; color: white; text-decoration: none; border-radius: 8px; }}
    .btn:hover {{ opacity: 0.9; }}
    .step {{ margin: 1.5em 0; padding-left: 1em; border-left: 3px solid #ddd; }}
    code {{ background: #f5f5f5; padding: 0.2em 0.4em; border-radius: 4px; }}
  </style>
</head>
<body>
  <h1>Beacon Proxy 证书安装</h1>
  <p>请根据设备类型下载并安装证书，用于 HTTPS 流量拦截。</p>

  <h2>下载证书</h2>
  <p>
    {_cert_link("cer", "iOS / 通用 (.cer)") if has_cer else ""}
    {_cert_link("pem", "Android / curl (.pem)") if has_pem else ""}
  </p>

  <h2>iOS 安装步骤</h2>
  <div class="step">
    <p>1. 点击上方「iOS / 通用 (.cer)」下载</p>
    <p>2. 安装描述文件（设置 → 已下载描述文件）</p>
    <p>3. <strong>重要</strong>：设置 → 通用 → 关于本机 → 证书信任设置 → 启用「mitmproxy」信任</p>
  </div>

  <h2>Android 安装步骤</h2>
  <div class="step">
    <p>1. 下载 .pem 文件</p>
    <p>2. 设置 → 安全 → 安装证书 → 选择 CA 证书</p>
  </div>

  <p style="color:#666; font-size:0.9em;">证书路径：<code>{cert_dir}</code></p>
</body>
</html>"""
    return HTMLResponse(content=html)


@app.get("/certificate/download")
def certificate_download(format: str = "cer"):
    """下载证书文件。format: cer (iOS) 或 pem (Android/curl)。"""
    cert_dir = _get_cert_dir()
    if format == "cer":
        path = cert_dir / "mitmproxy-ca-cert.cer"
        media_type = "application/x-x509-ca-cert"
        filename = "mitmproxy-ca-cert.cer"
    elif format == "pem":
        path = cert_dir / "mitmproxy-ca-cert.pem"
        media_type = "application/x-pem-file"
        filename = "mitmproxy-ca-cert.pem"
    else:
        raise HTTPException(status_code=400, detail="format 必须是 cer 或 pem")
    if not path.exists():
        raise HTTPException(status_code=404, detail="证书文件不存在，请先启动代理")
    return FileResponse(path=path, media_type=media_type, filename=filename)


def _cert_link(fmt: str, label: str) -> str:
    return f'<a class="btn" href="/certificate/download?format={fmt}">{label}</a>'


def _cert_error_html(msg: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="UTF-8"><title>证书安装</title></head>
<body><h1>Beacon Proxy</h1><p>{msg}</p></body>
</html>"""


def run_api_server(host: str = "127.0.0.1", port: int = 8765) -> None:
    """Run API server. Use with: beacon-proxy api"""
    import uvicorn
    uvicorn.run(app, host=host, port=port)
