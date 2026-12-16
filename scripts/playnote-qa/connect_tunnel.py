"""Forward TLS to the two exact local Playnote QA listeners."""

from ipaddress import IPv4Address
import os

from mitmproxy import http
from mitmproxy.proxy.layers.tcp import TCPLayer

try:
    from mitmproxy.net.tls import starts_like_tls_record
except ImportError:
    from mitmproxy.net.tls import is_tls_record_magic as starts_like_tls_record


class PlaynoteQATunnel:
    def __init__(self):
        ip = str(IPv4Address(os.environ["PLAYNOTE_BEACON_IP"]))
        self.android = (ip, 18742)
        self.ios = (ip, 18740)
        self.android_sources = {ip, str(IPv4Address(os.environ["PLAYNOTE_ANDROID_IP"]))}

    def http_connect(self, flow):
        self.block_unlisted_android_source(flow)

    def request(self, flow):
        self.block_unlisted_android_source(flow)

    def block_unlisted_android_source(self, flow):
        peer = flow.client_conn.peername
        if ((flow.request.host, flow.request.port) == self.android
                and (not peer or peer[0] not in self.android_sources)):
            flow.response = http.Response.make(403, b"Android QA device is not configured")

    def next_layer(self, event):
        if not starts_like_tls_record(event.data_client()):
            return
        destination = event.context.server.address
        peer = event.context.client.peername
        if destination == self.ios or (
            destination == self.android and peer and peer[0] in self.android_sources
        ):
            event.layer = TCPLayer(event.context, ignore=True)


addons = [PlaynoteQATunnel()]
