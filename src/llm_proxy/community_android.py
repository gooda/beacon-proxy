"""Device-scoped Beacon addon for Android Community mini-game QA."""

import asyncio
import json
import logging
import re
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from ipaddress import IPv4Address
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlsplit

import httpx
import uvicorn
import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from mitmproxy import ctx, http
from pydantic import BaseModel, ConfigDict
from starlette.middleware.trustedhost import TrustedHostMiddleware

from llm_proxy.addon import matches_url
from llm_proxy.manager.file_based import FileBasedManager
from llm_proxy.models import CommunityMockAction

HOST = "api.mifengs.com"
TEST_HOST = "api-test.mifengs.com"
ORIGIN = f"https://{HOST}"
NOTE_ID = "WFC0577UPK175NZY"
COMPANION_NOTE_ID = "WFC0577UPK175NZZ"
NOTE_IDS = (NOTE_ID, COMPANION_NOTE_ID)
DETAIL = "/worklife/api/v1/ugc/detail"
FEED = "/worklife/api/v1/ugc/rec/discover/list"
HALLEY = re.compile(r"/nc/gl/[A-Za-z0-9_-]+/ft")
WORKLIFE_FT = "/nc/gl/worklife/ft"
FEATURE = "minigame_container_config"
ZIP_PREFIX = "/__minigame_mock__/"
FIXTURE_PREFIX = "/__community_android_game__/"
DEEPLINK = f"ntescommunity://nc/recGame?id={NOTE_ID}"
DEEPLINKS = {note_id: f"ntescommunity://nc/recGame?id={note_id}" for note_id in NOTE_IDS}
HTTPDNS_IPS = frozenset(("106.38.195.163", "106.38.195.165", "106.38.195.174", "106.38.195.176"))
BUSINESS_HOSTS = (HOST, TEST_HOST)
ORIENTATION_COVERS = {
    "portrait": ("竖屏", 288, 512),
    "landscape": ("横屏", 512, 288),
}
COVER_ASSETS = {
    FIXTURE_PREFIX + f"cover-{orientation}.png": ("image/png", f"cover-{orientation}.png")
    for orientation in ORIENTATION_COVERS
}
LOOPBACK = "127.0.0.1"
LOCAL_RULES_API = "http://127.0.0.1:8766"
LOGGER = logging.getLogger(__name__)
META = "community_android"
DUAL_CARD_META = "community_android_dual_card"
FEED_TARGET_META = "community_android_feed_target"


def source_ip(peername):
    if peername:
        return peername[0].removeprefix("::ffff:")
    return None


@dataclass(frozen=True)
class Scenario:
    game_id: str
    version: int
    package: str
    enabled: bool = True
    fallback: bool = False
    platform: Optional[str] = None

    @property
    def package_url(self):
        return ORIGIN + ZIP_PREFIX + self.package

    @property
    def orientation(self):
        return "landscape" if self.package == "landscape.zip" else "portrait"

    @property
    def uses_directional_cover(self):
        return self.enabled and self.package in ("portrait.zip", "landscape.zip")


SCENARIOS = {
    f"community_android_minigame_zip_{name}": scenario
    for name, scenario in {
        "portrait": Scenario("androidzipportrait", 1, "portrait.zip"),
        "landscape": Scenario("androidziplandscape", 2, "landscape.zip"),
        "capability": Scenario("androidzipcapability", 3, "minigame-capability-test.zip"),
        "corrupt_cover": Scenario("androidzipcorruptcover", 4, "corrupt.zip"),
        "corrupt_h5": Scenario("androidzipcorrupth5", 5, "corrupt.zip", fallback=True),
        "disabled": Scenario("androidzipdisabled", 6, "portrait.zip", enabled=False),
    }.items()
}


def query_fields(query):
    try:
        return parse_qs(query, keep_blank_values=True, max_num_fields=128)
    except ValueError:
        return {}


def feed_kind(query):
    try:
        offsets = parse_qs(query, keep_blank_values=True, max_num_fields=128).get("offset")
    except ValueError:
        return None
    if offsets is None or offsets == ["0"]:
        return "feed"
    if len(offsets) == 1 and re.fullmatch(r"[1-9][0-9]*", offsets[0]):
        return "feed_later"
    return None


def host_matches(value, host, port):
    return value is not None and value.lower() in (host, f"{host}:{port}")


def business_host(request, destination=None, sni=None, *, httpdns_hosts=()):
    port = {"http": 80, "https": 443}.get(request.scheme)
    if port is None or request.port != port:
        return None

    host = request.host.lower()
    # For TLS origin-form, mitmproxy may infer request.host from Host or
    # :authority. The original tunnel destination is checked independently.
    target = destination[0].lower() if destination else host
    if destination and destination[1] != port:
        return None

    authorities = request.headers.get_all("Host")
    if len(authorities) > 1:
        return None
    if httpdns_hosts and target in HTTPDNS_IPS:
        values = authorities or [request.authority]
        business = next((name for name in httpdns_hosts if host_matches(values[0], name, port)), None)
        if not business or host not in (target, business):
            return None
        if request.authority and not any(
            host_matches(request.authority, name, port) for name in (target, business)
        ):
            return None
    elif target in BUSINESS_HOSTS and host == target:
        business = target
        if request.authority:
            authorities.append(request.authority)
        if any(not host_matches(value, business, port) for value in authorities):
            return None
    else:
        return None
    return business if not sni or sni.lower() == business else None


def detail_note_id(request):
    path, _, query = request.path.partition("?")
    if request.method != "GET" or path != DETAIL:
        return None
    ids = query_fields(query).get("recommendId", [])
    return ids[0] if len(ids) == 1 and ids[0] in NOTE_IDS else None


def detail_target(request, destination=None, sni=None):
    note_id = detail_note_id(request)
    if note_id is None:
        return None
    host = business_host(request, destination, sni, httpdns_hosts=BUSINESS_HOSTS)
    return (note_id, host) if host else None


def feed_target(request, destination=None, sni=None, *, domain_hosts=BUSINESS_HOSTS):
    path, _, query = request.path.partition("?")
    if request.method != "GET" or path != FEED:
        return None
    host = business_host(request, destination, sni, httpdns_hosts=(HOST,))
    kind = feed_kind(query)
    return (kind, host) if kind and host in domain_hosts else None


def tls_destination(flow):
    return flow.server_conn.address if flow.client_conn.tls else None


def active_community_mock(manager, ip, platform, url=None):
    for rule in manager.get_intercept_rules_for_client(ip):
        action = rule.community_mock
        if not isinstance(action, CommunityMockAction) or action.platform not in (None, platform):
            continue
        try:
            if url is None or matches_url(url, rule):
                return Scenario(**{**action.model_dump(), "platform": platform})
        except re.error:
            LOGGER.warning("Community mock rule %s has an invalid URL pattern", rule.id)
    return None


def defer_httpdns_tls(data, sources, mock_enabled):
    client = data.context.client
    destination = data.context.server.address
    ip = source_ip(client.peername)
    if (
        ip in sources and destination and destination[0] in HTTPDNS_IPS and destination[1] == 443
        and (data.client_hello.sni or "").lower() in ("", *BUSINESS_HOSTS)
        and mock_enabled(ip)
    ):
        # The path and Host are available only after TLS. Skip the eager
        # handshake against the IP; only a validated business route can change origin.
        data.establish_server_tls_first = False


def prepare_business_origin(flow, host):
    if flow.request.scheme == "https" and flow.request.host.lower() != host:
        # Use the validated business hostname for upstream SNI and verification.
        flow.request.host = host


def prepare_detail(flow, target):
    note_id, host = target
    prepare_business_origin(flow, host)
    return note_id


def route(request, destination=None, sni=None):
    path = request.path.partition("?")[0]
    if path == FEED:
        feed = feed_target(request, destination, sni)
        return feed[0] if feed else None
    if detail_target(request, destination, sni):
        return "detail"
    host = request.host.lower()
    port = {"http": 80, "https": 443}.get(request.scheme)
    if host not in (HOST, TEST_HOST) or request.port != port:
        return None
    authority = request.host_header
    if authority and authority.lower() not in (host, f"{host}:{port}"):
        return None

    fixture_origin = request.scheme == "https" and business_host(request, destination, sni) == HOST
    if path == WORKLIFE_FT and request.method in ("GET", "POST"):
        return "halley"
    if fixture_origin and request.method == "POST" and HALLEY.fullmatch(path):
        return "halley"
    if request.method != "GET":
        return None
    return path if fixture_origin else None


def object_or_empty(value):
    return value if isinstance(value, dict) else {}


def web_url(value):
    if not isinstance(value, str):
        return False
    try:
        url = urlsplit(value)
        return url.scheme in ("http", "https") and bool(url.hostname)
    except ValueError:
        return False


def package_fields(scenario):
    return {
        "gameId": scenario.game_id,
        "version": scenario.version,
        "gamePackageUrl": scenario.package_url,
    }


def orientation_assets():
    root = Path(__file__).with_name("community_covers")
    return {
        path: (content_type, (root / filename).read_bytes())
        for path, (content_type, filename) in COVER_ASSETS.items()
    }


def note_release(scenario, note_id):
    orientation = "portrait" if note_id == NOTE_ID else "landscape"
    if scenario.orientation == orientation:
        return scenario
    platform = scenario.platform or scenario.game_id.split("zip", 1)[0]
    version = {"portrait": 101, "landscape": 102}[orientation]
    return Scenario(f"{platform}zipcompanion{orientation}", version, f"{orientation}.zip")


def game_card(card, scenario, note_id, *, legacy_cover=False):
    card = dict(card)
    release = note_release(scenario, note_id)
    orientation = release.orientation
    label, width, height = ORIENTATION_COVERS[orientation]
    title = f"小游戏联调 - {label}模式"
    link = DEEPLINKS[note_id]
    card.update(title=title, recTitle=title, docid=note_id, recommendId=note_id,
                skipID=note_id, skipType="recGame", skipUrl=link)
    # The discover UI gives a composed upstream title priority over recTitle.
    card.pop("concateTitle", None)
    for alias in ("recommendID", "skipId"):
        if alias in card:
            card[alias] = note_id
    game = object_or_empty(card.get("gameInfo")).copy()
    if "recommendId" in game:
        game["recommendId"] = note_id
    if "title" in game:
        game["title"] = title
    if "skipUrl" in game:
        game["skipUrl"] = link
    if not web_url(game.get("gameUrl")):
        game["gameUrl"] = ORIGIN + FIXTURE_PREFIX + "index.html"
    cover = object_or_empty(game.get("coverInfo"))
    if not legacy_cover:
        game["coverInfo"] = {
            **cover, "url": ORIGIN + FIXTURE_PREFIX + f"cover-{orientation}.png",
            "width": width, "height": height, "ratio": width / height,
        }
    elif not web_url(cover.get("url")):
        game["coverInfo"] = {
            **cover, "url": ORIGIN + FIXTURE_PREFIX + "cover.png", "ratio": 1.0,
        }
    game.update(package_fields(release))
    card["gameInfo"] = game
    return card


def card_note_id(card):
    if not isinstance(card, dict):
        return None
    for key in ("recommendId", "recommendID", "skipID", "skipId", "docid"):
        if card.get(key) in NOTE_IDS:
            return card[key]
    link = card.get("skipUrl")
    if isinstance(link, str):
        path, _, query = link.partition("?")
        ids = query_fields(query).get("id", [])
        if path == "ntescommunity://nc/recGame" and len(ids) == 1 and ids[0] in NOTE_IDS:
            return ids[0]
    return None


def rewrite(payload, kind, scenario, note_id=NOTE_ID):
    """Return whether a supported JSON object should be rewritten in place."""
    if kind == "halley":
        envelope = payload
        data = payload.get("data")
        if "features" not in payload and isinstance(data, dict) and "features" in data:
            envelope = data
        features = envelope.setdefault("features", {})
        if not isinstance(features, dict):
            return False
        features[FEATURE] = {
            "valueType": 2,
            "value": json.dumps(
                {
                    "enable_package_container": scenario.enabled,
                    "fallback_to_h5_on_error": scenario.fallback,
                    "rollout_percent": 100,
                },
                separators=(",", ":"),
            ),
        }
        return True

    # The app uses code 0. The public unsigned gateway responds with 1120901.
    # Leave other feed errors and unrecognized success envelopes as received.
    data = object_or_empty(payload.get("data"))
    if kind == "detail":
        if note_id not in NOTE_IDS:
            return False
        game = object_or_empty(data.get("gameInfo"))
        if (
            note_id == NOTE_ID and not scenario.uses_directional_cover
            and payload.get("code") == 0 and web_url(game.get("gameUrl"))
        ):
            game.update(package_fields(scenario))
            return True
        legacy_cover = note_id == NOTE_ID and not scenario.uses_directional_cover
        payload["data"] = game_card(data, scenario, note_id, legacy_cover=legacy_cover)
    elif kind == "feed_later":
        cards = data.get("dataList")
        if payload.get("code") != 0 or not isinstance(cards, list):
            return False
        remaining = [card for card in cards if card_note_id(card) is None]
        if len(remaining) == len(cards):
            return False
        data["dataList"] = remaining
    elif payload.get("code") in (0, 1120901):
        cards = data.get("dataList")
        if not isinstance(cards, list):
            if payload.get("code") != 1120901 or "dataList" in data:
                return False
            cards = []
        targets = {}
        remaining = []
        for card in cards:
            existing_id = card_note_id(card)
            if existing_id:
                targets.setdefault(existing_id, card)
            else:
                remaining.append(card)
        data["dataList"] = [
            game_card(targets.get(note, {}), scenario, note) for note in NOTE_IDS
        ] + remaining
        payload["data"] = data
    else:
        return False

    if payload.get("code") != 0:
        payload["code"] = 0
        for key in ("message", "msg"):
            if key in payload:
                payload[key] = ""
    return True


class Activation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_ip: str
    scenario_id: str


def control_app(manager, mac_ip, phone_ip, office_ip, *, shared=False):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[mac_ip])
    operator_sources = {LOOPBACK, mac_ip, office_ip}

    @app.middleware("http")
    async def restrict_control(request, call_next):
        if request.client is None or request.client.host not in operator_sources:
            return JSONResponse({"detail": "Control source outside this test"}, status_code=403)
        media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if request.method == "POST" and media_type != "application/json":
            return JSONResponse({"detail": "Expected application/json"}, status_code=415)
        return await call_next(request)

    def authorize(request, client_ip):
        source = request.client.host
        if source in (LOOPBACK, mac_ip, office_ip) and client_ip == phone_ip:
            return
        if not shared and source in (LOOPBACK, mac_ip) and client_ip == LOOPBACK:
            return
        raise HTTPException(status_code=403, detail="Client or target outside this test")

    async def forward(method, path, **kwargs):
        # Authorization and payload validation happen before calling the loopback API.
        try:
            async with httpx.AsyncClient(base_url=LOCAL_RULES_API, trust_env=False, timeout=2) as client:
                response = await client.request(method, path, **kwargs)
                if method == "DELETE" and response.status_code == 409:
                    raise HTTPException(status_code=409, detail="Activation changed")
                response.raise_for_status()
                return response.json()
        except (httpx.HTTPError, ValueError):
            raise HTTPException(status_code=502, detail="Local rules API unavailable") from None

    @app.get("/api/activate/ip/{client_ip}")
    async def current(client_ip: str, request: Request):
        authorize(request, client_ip)
        scenario = manager.get_scenario_id_by_client_ip(client_ip)
        return {"client_ip": client_ip, "scenario_id": scenario if scenario in SCENARIOS else None}

    @app.post("/api/activate")
    async def activate(activation: Activation, request: Request):
        authorize(request, activation.client_ip)
        if activation.scenario_id not in SCENARIOS:
            raise HTTPException(status_code=422, detail="Unknown Community Android scenario")
        if shared:
            await forward("POST", "/api/activate", json=activation.model_dump())
        else:
            manager.activate(activation.scenario_id, activation.client_ip)
        return {"ok": True, **activation.model_dump()}

    @app.delete("/api/activate/ip/{client_ip}")
    async def deactivate(client_ip: str, request: Request):
        authorize(request, client_ip)
        if shared:
            expected = manager.get_scenario_id_by_client_ip(client_ip)
            if expected in SCENARIOS:
                await forward(
                    "DELETE", f"/api/activate/ip/{client_ip}/binding",
                    params={"expected_scenario_id": expected},
                )
        else:
            manager.deactivate(client_ip=client_ip)
        return {"ok": True, "client_ip": client_ip, "scenario_id": None}

    return app


class ControlServer(uvicorn.Server):
    # mitmdump owns the process lifecycle and shutdown signals.
    def capture_signals(self):
        return nullcontext()

    def install_signal_handlers(self):
        pass


class CommunityAndroidMock:
    def __init__(self, runtime: Path, manager, sources, *, registered=False, diagnostics=False):
        self.manager = manager
        self.sources = sources
        self.registered = registered
        self.diagnostics = diagnostics
        assets = {
            ZIP_PREFIX + name: ("application/zip", name)
            for name in ("portrait.zip", "landscape.zip", "minigame-capability-test.zip", "corrupt.zip")
        }
        assets[FIXTURE_PREFIX + "index.html"] = ("text/html; charset=utf-8", "index.html")
        assets[FIXTURE_PREFIX + "cover.png"] = ("image/png", "cover.png")
        try:
            legacy_assets = {
                path: (content_type, (runtime / name).read_bytes())
                for path, (content_type, name) in assets.items()
            }
            self.assets = {**legacy_assets, **orientation_assets()}
        except OSError:
            if not registered:
                raise
            # Keep the phone excluded from request recording even while fixtures are unavailable.
            self.assets = {}
            LOGGER.error("community Android: mock fixtures are unavailable")

    def private_client(self, ip):
        return ip in self.sources

    def running(self):
        if not self.registered or "dumper_filter" not in ctx.options:
            return
        addresses = "|".join(re.escape(ip) for ip in sorted(self.sources))
        exclude = f"!~src '^(::ffff:)?({addresses}):'"
        existing = ctx.options.dumper_filter
        if not existing or exclude not in existing:
            ctx.options.update(dumper_filter=f"({existing}) & ({exclude})" if existing else exclude)

    def tls_failed_client(self, data):
        if self.diagnostics and self.private_client(source_ip(data.conn.peername)):
            if (data.conn.sni or "").lower() == HOST:
                LOGGER.info("community Android: client TLS failed for %s", HOST)

    def active_mock(self, ip, url=None):
        if self.registered:
            return active_community_mock(self.manager, ip, "android", url)
        # Standalone proxy instances retain the legacy control API presets.
        return SCENARIOS.get(self.manager.get_scenario_id_by_client_ip(ip))

    def tls_clienthello(self, data):
        if self.assets:
            defer_httpdns_tls(data, self.sources, self.active_mock)

    def requestheaders(self, flow):
        if self.private_client(source_ip(flow.client_conn.peername)) and flow.request.path.partition("?")[0] == FEED:
            destination = tls_destination(flow)
            sni = flow.client_conn.sni if destination else None
            flow.metadata[FEED_TARGET_META] = feed_target(flow.request, destination, sni)

    def request(self, flow):
        ip = source_ip(flow.client_conn.peername)
        if flow.error or flow.response is not None or not self.private_client(ip):
            return
        destination = tls_destination(flow)
        sni = flow.client_conn.sni if destination else None
        kind = route(flow.request, destination, sni)
        original_feed = flow.metadata.pop(FEED_TARGET_META, None)
        if kind in ("feed", "feed_later"):
            feed = feed_target(flow.request, destination, sni)
            if original_feed != feed:
                kind = None
        if self.diagnostics:
            self.log_route(flow.request, kind)
        if kind is None or not self.assets:
            return
        scenario = self.active_mock(ip, flow.request.pretty_url)
        if scenario is None:
            return
        if kind in self.assets:
            content_type, body = self.assets[kind]
            flow.response = http.Response.make(
                200, body, {"Content-Type": content_type, "Cache-Control": "no-store"}
            )
            if self.diagnostics:
                LOGGER.info("community Android: fixture served")
        elif kind in ("halley", "detail", "feed", "feed_later"):
            note_id = None
            if kind == "detail":
                note_id = prepare_detail(flow, detail_target(flow.request, destination, sni))
            elif kind in ("feed", "feed_later"):
                prepare_business_origin(flow, feed[1])
            key = DUAL_CARD_META if kind == "feed_later" or note_id == COMPANION_NOTE_ID else META
            flow.metadata[key] = (kind, asdict(scenario))
            for header in ("if-none-match", "if-modified-since"):
                flow.request.headers.pop(header, None)

    def log_route(self, request, kind):
        path = request.path.split("?", 1)[0]
        if HALLEY.fullmatch(path):
            endpoint = "halley"
        elif path == DETAIL:
            endpoint = "detail"
        elif path == FEED:
            endpoint = "feed"
        else:
            return
        method = request.method if request.method in ("GET", "POST") else "other"
        LOGGER.info(
            "community Android: %s %s origin=%s route=%s",
            method, endpoint, request.host.lower() in (HOST, TEST_HOST), kind == endpoint,
        )

    def response(self, flow):
        match = flow.metadata.pop(DUAL_CARD_META, None) or flow.metadata.pop(META, None)
        if match is None:
            return
        kind, config = match
        scenario = SCENARIOS.get(config) if isinstance(config, str) else Scenario(**config)
        if scenario is None:
            return
        note_id = detail_note_id(flow.request) if kind == "detail" else None
        if flow.response.status_code != 200:
            if self.diagnostics:
                LOGGER.info("community Android: %s HTTP %d", kind, flow.response.status_code)
            return
        try:
            payload = json.loads(flow.response.content)
        except (ValueError, TypeError):
            if self.diagnostics:
                LOGGER.info("community Android: %s non-JSON response", kind)
            return
        if self.diagnostics:
            LOGGER.info(
                "community Android: %s response object=%s data_object=%s",
                kind, isinstance(payload, dict),
                isinstance(payload.get("data"), dict) if isinstance(payload, dict) else False,
            )
        if isinstance(payload, dict) and rewrite(payload, kind, scenario, note_id):
            flow.response.content = json.dumps(payload).encode("utf-8")
            headers = flow.response.headers
            headers["content-type"] = "application/json; charset=utf-8"
            headers["cache-control"] = "no-store"
            for name in ("etag", "last-modified", "digest", "content-md5", "content-digest", "repr-digest"):
                headers.pop(name, None)
            if self.diagnostics:
                LOGGER.info("community Android: %s rewritten", kind)


def integrated_mock(rules_path, manager):
    path = Path(rules_path) / "community_android.yaml"
    if not path.is_file():
        return None
    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        phone_ip = str(IPv4Address(config["phone_ip"]))
        return CommunityAndroidMock(
            Path(config["assets"]).expanduser(),
            manager, {phone_ip}, registered=True, diagnostics=config.get("diagnostics", False),
        )
    except (OSError, KeyError, TypeError, ValueError, yaml.YAMLError):
        LOGGER.error("community Android: unable to load mock configuration")
        return None


class CommunityAndroidAddon(CommunityAndroidMock):
    def __init__(
        self, runtime: Path, mac_ip: str, phone_ip: str, office_ip: str, control_port: int,
        *, rules_path=None,
    ):
        manager = FileBasedManager(str(rules_path or runtime / "rules"))
        self.proxy_sources = {LOOPBACK, mac_ip, phone_ip}
        super().__init__(
            runtime, manager, {phone_ip} if rules_path else self.proxy_sources,
            registered=rules_path is not None, diagnostics=rules_path is not None,
        )
        self.control = ControlServer(
            uvicorn.Config(
                control_app(self.manager, mac_ip, phone_ip, office_ip, shared=rules_path is not None),
                host=mac_ip,
                port=control_port,
                proxy_headers=False,
                access_log=False,
                lifespan="off",
            )
        )
        self.control_task: Optional[asyncio.Task] = None

    def running(self):
        super().running()
        self.control_task = asyncio.create_task(self.control.serve())

    def done(self):
        if self.control_task is not None:
            self.control_task.cancel()

    def client_connected(self, client):
        if source_ip(client.peername) not in self.proxy_sources:
            client.error = "Community Android proxy source is not permitted"
