"""Device-scoped iPhone Community QA and request diagnostics."""

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs

from mitmproxy import ctx

from llm_proxy.community_android import DETAIL, FEED, WORKLIFE_FT, source_ip
from llm_proxy.community_android_diagnostics import safe_authority

PHONE = "10.236.182.200"
PROBE_PATHS = frozenset((DETAIL, FEED, WORKLIFE_FT))


def first_page(query):
    try:
        return parse_qs(query, keep_blank_values=True, max_num_fields=128).get("offset") == ["0"]
    except ValueError:
        return False


class CommunityIOSProbe:
    def __init__(self, rules_path):
        self.marker = Path(rules_path) / ".community-ios-probe"
        self.output = self.marker.with_suffix(".jsonl")
        self.remaining = 120

    def running(self):
        if "dumper_filter" in ctx.options:
            exclude = r"!~src '^(::ffff:)?10\.236\.182\.200:'"
            existing = ctx.options.dumper_filter
            if not existing or exclude not in existing:
                ctx.options.update(dumper_filter=f"({existing}) & ({exclude})" if existing else exclude)

    def request(self, flow):
        if source_ip(flow.client_conn.peername) != PHONE or not self.remaining:
            return
        request = flow.request
        path, _, query = request.path.partition("?")
        if path not in PROBE_PATHS:
            return
        try:
            if not 0 <= time.time() - self.marker.stat().st_mtime < 900:
                return
            event = {
                "utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "scheme": request.scheme if request.scheme in ("http", "https") else "other",
                "target": safe_authority(request.host),
                "port": request.port,
                "host": safe_authority(request.headers.get("host")),
                "authority": safe_authority(request.authority),
                "method": request.method if request.method in ("GET", "POST", "HEAD") else "other",
                "path": path,
                "offset_zero": first_page(query) if path == FEED else None,
            }
            self.remaining -= 1
            flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW
            with os.fdopen(os.open(self.output, flags, 0o600), "a", encoding="utf-8") as stream:
                stream.write(json.dumps(event) + "\n")
        except OSError:
            pass
