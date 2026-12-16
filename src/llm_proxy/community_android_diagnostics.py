"""Bounded, opt-in diagnostics for two Android QA endpoints."""

import json
import os
import re
import time
import zlib
from datetime import datetime, timezone
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import parse_qs

from llm_proxy.community_android import DETAIL, FEATURE, HOST, NOTE_ID, active_community_mock, source_ip

HALLEY_PATH = "/nc/gl/worklife/ft"
PROBE_WINDOW_SECONDS = 15 * 60
MAX_EVENTS = 120
MAX_BODY = 256 * 1024
AUTHORITY = re.compile(r"(?:[a-zA-Z0-9][a-zA-Z0-9.-]*|\[[0-9a-fA-F.:]+\])(?::[0-9]{1,5})?")


def safe_authority(value):
    if not value:
        return None
    if len(value) > 259 or "%" in value:
        return "redacted"
    try:
        return str(ip_address(value))
    except ValueError:
        if AUTHORITY.fullmatch(value):
            return value.lower()
        return "redacted"


class CommunityAndroidDiagnostics:
    def __init__(self, rules_path, manager, sources):
        self.marker = Path(rules_path) / ".community-android-probe"
        self.output = self.marker.with_suffix(".jsonl")
        self.manager = manager
        self.sources = sources
        self.connect = {}
        self.remaining = MAX_EVENTS

    def enabled(self):
        try:
            return self.remaining > 0 and 0 <= time.time() - self.marker.stat().st_mtime < PROBE_WINDOW_SECONDS
        except OSError:
            return False

    def emit(self, event, **fields):
        self.remaining -= 1
        data = {
            "utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "event": event, **fields,
        }
        flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            with os.fdopen(os.open(self.output, flags, 0o600), "a", encoding="utf-8") as stream:
                stream.write(json.dumps(data, ensure_ascii=True) + "\n")
        except OSError:
            # Diagnostics must never interrupt proxy traffic.
            pass

    def running(self):
        if self.enabled():
            self.emit("armed", sources=sorted(self.sources), seconds=PROBE_WINDOW_SECONDS)

    def http_connect(self, flow):
        client = flow.client_conn
        if source_ip(client.peername) not in self.sources or not self.enabled():
            return
        if len(self.connect) >= MAX_EVENTS:
            return
        self.connect[client.id] = (safe_authority(flow.request.host), flow.request.port)
        if flow.request.host.lower() == HOST:
            self.emit("connect", connection=client.id, destination=self.connect[client.id])

    def client_disconnected(self, client):
        self.connect.pop(client.id, None)

    def tls_clienthello(self, data):
        client = data.context.client
        if source_ip(client.peername) not in self.sources or not self.enabled():
            return
        destination = self.connect.get(client.id)
        sni = safe_authority(data.client_hello.sni)
        if sni == HOST or (destination and destination[0] == HOST):
            self.emit("tls_hello", connection=client.id, destination=destination,
                      sni=sni, passthrough_requested=data.ignore_connection)

    def tls_established_client(self, data):
        self.tls_result(data.conn, "tls_established")

    def tls_failed_client(self, data):
        self.tls_result(data.conn, "tls_failed")

    def tls_result(self, client, event):
        if source_ip(client.peername) not in self.sources or not self.enabled():
            return
        destination = self.connect.get(client.id)
        sni = safe_authority(client.sni)
        if sni == HOST or (destination and destination[0] == HOST):
            self.emit(event, connection=client.id, destination=destination, sni=sni)

    def request(self, flow):
        client = flow.client_conn
        ip = source_ip(client.peername)
        if ip not in self.sources or not self.enabled():
            return
        req = flow.request
        path, _, query = req.path.partition("?")
        if path not in (HALLEY_PATH, DETAIL):
            return
        try:
            params = parse_qs(query, keep_blank_values=True, max_num_fields=128)
            note = params.get("recommendId", ())
            query_checks = {
                "target_note": note == [NOTE_ID], "recommend_id_count": len(note),
                "packet_id_present": "packetId" in params, "halley_params": [
                    key for key in ("pf", "v", "ci") if key in params
                ],
            }
        except ValueError:
            query_checks = {"query_limit_exceeded": True}

        scenario = self.manager.get_scenario_id_by_client_ip(ip)
        flow.metadata["community_android_probe"] = path
        self.emit(
            "request", connection=client.id, flow=flow.id, source=ip,
            connect=self.connect.get(client.id), sni=safe_authority(client.sni),
            tls_decrypted=client.tls_established, client_http2=req.is_http2,
            scheme=req.scheme if req.scheme in ("http", "https") else "other",
            request_host=safe_authority(req.host), request_port=req.port,
            authority=safe_authority(req.host_header),
            upstream=[safe_authority(flow.server_conn.address[0]), flow.server_conn.address[1]]
            if flow.server_conn.address else None,
            method=req.method if req.method in ("GET", "POST", "HEAD") else "other",
            path=path, query=query_checks,
            scenario=scenario,
            variant_registered=bool(active_community_mock(self.manager, ip, "android")),
            selected_for_rewrite="community_android" in flow.metadata,
        )

    def response(self, flow):
        path = flow.metadata.pop("community_android_probe", None)
        if not path or not self.enabled():
            return
        resp = flow.response
        encoding = resp.headers.get("content-encoding", "identity").lower()
        shape = {"inspection": "skipped_size_or_encoding"}
        content = resp.raw_content
        if content is not None and len(content) <= MAX_BODY and encoding in ("identity", "gzip", "deflate"):
            try:
                if encoding != "identity":
                    window_bits = 31 if encoding == "gzip" else 15
                    content = zlib.decompressobj(window_bits).decompress(content, MAX_BODY + 1)
                body = json.loads(content) if len(content) <= MAX_BODY else None
            except (ValueError, TypeError, RecursionError, zlib.error):
                body = None
            shape = {"inspection": "non_object_or_unreadable"}
            if isinstance(body, dict):
                data = body.get("data")
                data = data if isinstance(data, dict) else {}
                root_features = body.get("features")
                data_features = data.get("features")
                game = data.get("gameInfo")
                code = body.get("code")
                shape = {
                    "inspection": "json_object", "data_object": isinstance(body.get("data"), dict),
                    "root_features": isinstance(root_features, dict),
                    "data_features": isinstance(data_features, dict),
                    "feature_present": any(isinstance(f, dict) and FEATURE in f for f in (root_features, data_features)),
                    "game_object": isinstance(game, dict),
                    "package_present": isinstance(game, dict) and "gamePackageUrl" in game,
                    "business_code": code if type(code) is int and code in (0, 1120901) else "other",
                }
        self.emit("response", flow=flow.id, path=path, status=resp.status_code,
                  encoding=encoding if encoding in ("identity", "gzip", "br", "deflate", "zstd") else "other",
                  shape=shape)
