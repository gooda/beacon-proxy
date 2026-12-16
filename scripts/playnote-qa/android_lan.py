"""Expose one synthetic Android Playnote release through the local Beacon scenario."""

from collections import deque
from http.client import HTTPConnection, HTTPException
import json
import os
from ipaddress import IPv4Address

from mitmproxy import http

from llm_proxy.addon import apply_response_override, make_mock_response, matches_url
from llm_proxy.manager.file_based import FileBasedManager

IP = str(IPv4Address(os.environ["PLAYNOTE_BEACON_IP"]))
DEVICE = str(IPv4Address(os.environ["PLAYNOTE_ANDROID_IP"]))
PORT = 18742
AUTHORITY = f"{IP}:{PORT}"
ORIGIN = f"https://{AUTHORITY}"
RULES = FileBasedManager(os.environ["LLM_PROXY_RULES"])

GAME = "d115f36c-8554-4cdc-89bd-0fc5e356bf62"
SHA = "374305791aa69d440224db738fc024a33da0887023d1181bddebe84f7e24c343"
CATALOG = f"/game/api/v1/native-zip/releases/{GAME}"
ZIP = f"/minigame/games/{GAME}/v1/{SHA}.zip"
SESSION = "/game-runtime/native-zip/v1/session"
OPERATIONS = {
    f"/game-runtime/native-zip/v1/operations/{operation}"
    for operation in (
        "playerData.list", "playerData.get", "playerData.put",
        "leaderboard.list", "leaderboard.submitScore", "leaderboard.myRank",
    )
}
IDENTITY = {"user-id", "user-u", "user-tk"}
PRIVATE = IDENTITY | {"authorization", "cookie", "proxy-authorization", "user-d", "user-ssn"}
USERS = {"zip-fixture-a", "zip-fixture-b"}
ISSUED = deque(maxlen=1024)


def respond(flow, status, content=b"{}", mime="application/json"):
    flow.response = http.Response.make(status, content, {
        "Content-Type": mime, "Cache-Control": "no-store",
    })


def forward(flow, path, auth=None, upstream=None):
    req = flow.request
    target = path if upstream else f"http://playnote-native-zip-fixture.invalid{path}"
    if upstream:
        conn = HTTPConnection(upstream.upstream_host, upstream.upstream_port or 80, timeout=5)
    else:
        conn = HTTPConnection("::1", 8080, timeout=5)
    try:
        conn.request(req.method, target,
                     body=req.content or b"", headers={
                         "Content-Type": "application/json",
                         "X-Scenario-ID": "playnote_native_zip_local",
                         **(auth or {}),
                     })
        response = conn.getresponse()
        content = response.read()
        if response.status == 200 and path == CATALOG:
            envelope = json.loads(content)
            release = envelope["data"]
            if (
                release["gameId"], release["releaseVersion"], release["archiveSHA256"],
                release["gamePackageUrl"],
            ) != (GAME, 1, SHA, f"https://127.0.0.1:18734{ZIP}"):
                raise ValueError("Unexpected fixture release")
            release["gamePackageUrl"] = ORIGIN + ZIP
            content = json.dumps(envelope).encode()
        elif response.status == 200 and path == SESSION:
            ISSUED.append("Bearer " + json.loads(content)["data"]["sessionToken"])
        respond(flow, response.status, content,
                response.getheader("Content-Type", "application/octet-stream"))
    except (HTTPException, OSError, ValueError, TypeError, KeyError, IndexError):
        respond(flow, 502)
    finally:
        conn.close()


def request(flow):
    respond(flow, 403)
    req = flow.request
    peer = flow.client_conn.peername
    if (flow.is_replay or not peer or peer[0] not in {IP, DEVICE}
            or req.scheme != "https" or req.host_header != AUTHORITY):
        return

    path = req.path
    private = PRIVATE.intersection(name.lower() for name in req.headers.keys())
    if req.method == "GET" and not private and not req.content and path in {CATALOG, ZIP}:
        apply_scenario(flow, path)
        return

    if req.method != "POST" or len(req.content or b"") > 131072:
        return
    if path == SESSION:
        user = req.headers.get("User-id")
        if private and not (
            private == IDENTITY and user in USERS and req.headers.get("User-U") == user
            and req.headers.get("User-tk") == f"fixture-login-{user}"
        ):
            return
        try:
            expected = {"gameId": GAME, "releaseVersion": 1, "archiveSHA256": SHA}
            if json.loads(req.content or b"") != expected:
                return
        except ValueError:
            return
        auth = {name: req.headers[name] for name in IDENTITY} if private else {}
    elif path in OPERATIONS and private == {"authorization"}:
        token = req.headers["Authorization"]
        if token not in ISSUED:
            return
        auth = {"Authorization": token}
    else:
        return

    apply_scenario(flow, path, auth)


def apply_scenario(flow, path, auth=None):
    # A CONNECT tunnel creates a fresh connection from the Mac. This listener is
    # dedicated to one configured phone, so both transports use its activation.
    rules = RULES.get_intercept_rules_for_client(DEVICE)
    rule = next((rule for rule in rules if not rule.community_mock and matches_url(ORIGIN + path, rule)), None)
    if rule and rule.respond_without_upstream:
        flow.response = make_mock_response(rule, RULES)
    else:
        forward(flow, path, auth, upstream=rule if rule and rule.upstream_host else None)
        if rule:
            apply_response_override(flow.response, rule, RULES)
    print(f"{flow.request.method} {path} HTTP {flow.response.status_code}", flush=True)
