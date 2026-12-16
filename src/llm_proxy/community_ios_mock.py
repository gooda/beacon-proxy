"""iPhone-only routes for the Community mini-game proxy fixtures."""

import json
import logging
from dataclasses import asdict
from pathlib import Path

import yaml
from mitmproxy import http

from llm_proxy.community_android import (
    COMPANION_NOTE_ID, COVER_ASSETS, DETAIL, FEED, FIXTURE_PREFIX, HOST, HTTPDNS_IPS,
    TEST_HOST, WORKLIFE_FT, ZIP_PREFIX, Scenario, active_community_mock, business_host, defer_httpdns_tls,
    detail_note_id, detail_target, feed_target, orientation_assets, prepare_business_origin,
    prepare_detail, rewrite, source_ip, tls_destination,
)
from llm_proxy.community_ios import PHONE

SCENARIOS = {
    f"community_ios_minigame_zip_{name}": scenario
    for name, scenario in {
        "portrait": Scenario("ioszipportrait", 1, "portrait.zip"),
        "landscape": Scenario("iosziplandscape", 2, "landscape.zip"),
        "capability": Scenario("ioszipcapability", 3, "minigame-capability-test.zip"),
        "corrupt_cover": Scenario("ioszipcorruptcover", 4, "corrupt.zip"),
        "corrupt_h5": Scenario("ioszipcorrupth5", 5, "corrupt.zip", fallback=True),
        "disabled": Scenario("ioszipdisabled", 6, "portrait.zip", enabled=False),
    }.items()
}
ASSETS = {
    ZIP_PREFIX + variant.package: ("application/zip", variant.package)
    for variant in SCENARIOS.values()
}
ASSETS.update({
    FIXTURE_PREFIX + "index.html": ("text/html; charset=utf-8", "index.html"),
    FIXTURE_PREFIX + "cover.png": ("image/png", "cover.png"),
})
META = "community_ios_rewrite"
DUAL_CARD_META = "community_ios_dual_card"
REQUEST_ROUTE = "community_ios_route"


def matches_authority(value, hosts, port):
    name = value.lower()
    return name in hosts or any(name == f"{host}:{port}" for host in hosts)


def route(request, destination=None, sni=None):
    host = request.host.lower()
    port = {"http": 80, "https": 443}.get(request.scheme)
    if port is None or request.port != port:
        return None

    path = request.path.partition("?")[0]
    if path == DETAIL:
        return "detail" if detail_target(request, destination, sni) else None
    if path == FEED:
        target = feed_target(request, destination, sni, domain_hosts=(HOST,))
        if target and (request.headers.get_all("Host") or request.authority):
            return target[0]
        return None
    allow_httpdns = False
    if request.method == "POST" and path == WORKLIFE_FT:
        kind, allow_httpdns = "halley", True
    elif request.method == "GET" and request.scheme == "https" and (path in ASSETS or path in COVER_ASSETS):
        kind = path if business_host(request, destination, sni) == HOST else None
    else:
        return None

    # The H1 absolute-form target is available as request.host after mitmproxy
    # clears request.authority. H2 retains :authority and may also send Host.
    if request.authority and not matches_authority(request.authority, (host,), port):
        return None
    host_headers = request.headers.get_all("Host")
    if allow_httpdns and request.scheme == "http" and host in HTTPDNS_IPS:
        # An observed address is insufficient without a Community Host header.
        if len(host_headers) != 1 or not matches_authority(host_headers[0], (HOST, TEST_HOST), port):
            return None
    elif host == HOST:
        if len(host_headers) > 1 or any(not matches_authority(value, (HOST,), port) for value in host_headers):
            return None
        if not host_headers and not request.authority:
            return None
    else:
        return None
    return kind


class CommunityIOSMock:
    def __init__(self, rules_path, manager, sources=frozenset((PHONE,))):
        self.manager = manager
        self.sources = sources
        self.assets = {}
        runtime = Path(rules_path) / "community_android.yaml"
        if not runtime.is_file():
            return
        try:
            root = Path(yaml.safe_load(runtime.read_text(encoding="utf-8"))["assets"]).expanduser()
            legacy_assets = {
                path: (content_type, (root / filename).read_bytes())
                for path, (content_type, filename) in ASSETS.items()
            }
            self.assets = {**legacy_assets, **orientation_assets()}
        except (OSError, KeyError, TypeError, ValueError, yaml.YAMLError):
            logging.getLogger(__name__).error("community iOS: mock fixtures are unavailable")

    def tls_clienthello(self, data):
        if self.assets:
            defer_httpdns_tls(data, self.sources, lambda ip: active_community_mock(self.manager, ip, "ios"))

    def requestheaders(self, flow):
        if source_ip(flow.client_conn.peername) in self.sources:
            destination = tls_destination(flow)
            sni = flow.client_conn.sni if destination else None
            flow.metadata[REQUEST_ROUTE] = route(flow.request, destination, sni)

    def request(self, flow):
        ip = source_ip(flow.client_conn.peername)
        kind = flow.metadata.pop(REQUEST_ROUTE, None)
        if kind is None or flow.error or flow.response is not None or ip not in self.sources or not self.assets:
            return
        destination = tls_destination(flow)
        sni = flow.client_conn.sni if destination else None
        if kind != route(flow.request, destination, sni):
            return
        scenario = active_community_mock(self.manager, ip, "ios", flow.request.pretty_url)
        if scenario is None:
            return
        if kind in self.assets:
            content_type, body = self.assets[kind]
            flow.response = http.Response.make(200, body, {
                "Content-Type": content_type, "Content-Length": str(len(body)), "Cache-Control": "no-store",
            })
        else:
            note_id = None
            if kind == "detail":
                note_id = prepare_detail(flow, detail_target(flow.request, destination, sni))
            elif kind in ("feed", "feed_later"):
                _, host = feed_target(flow.request, destination, sni, domain_hosts=(HOST,))
                prepare_business_origin(flow, host)
            key = DUAL_CARD_META if kind == "feed_later" or note_id == COMPANION_NOTE_ID else META
            flow.metadata[key] = (kind, asdict(scenario))
            for header in ("if-none-match", "if-modified-since"):
                flow.request.headers.pop(header, None)

    def response(self, flow):
        match = flow.metadata.pop(DUAL_CARD_META, None) or flow.metadata.pop(META, None)
        if match is None or flow.response.status_code != 200:
            return
        kind, config = match
        scenario = SCENARIOS.get(config) if isinstance(config, str) else Scenario(**config)
        if scenario is None:
            return
        note_id = detail_note_id(flow.request) if kind == "detail" else None
        try:
            payload = json.loads(flow.response.content)
        except (ValueError, TypeError, RecursionError):
            return
        if not isinstance(payload, dict) or not rewrite(payload, kind, scenario, note_id):
            return
        flow.response.content = json.dumps(payload).encode("utf-8")
        headers = flow.response.headers
        headers["content-type"] = "application/json; charset=utf-8"
        headers["cache-control"] = "no-store"
        for name in ("etag", "last-modified", "digest", "content-md5", "content-digest", "repr-digest"):
            headers.pop(name, None)
