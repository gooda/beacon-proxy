"""Reject upstream TCP connections back to this proxy's listeners."""

import asyncio
import socket
from ipaddress import ip_address

from mitmproxy import ctx


def local_address(family, address):
    """Check whether the kernel considers an address local without connecting."""
    if ip_address(address[0]).is_unspecified:
        return True
    try:
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            probe.bind((address[0], 0, *address[2:]))
        return True
    except OSError:
        return False


class SelfConnectGuard:
    async def server_connect(self, data):
        server = data.server
        if server.error or not server.address or server.transport_protocol != "tcp":
            return
        host, port, *_ = server.address
        proxy = ctx.master.addons.get("proxyserver")
        listeners = {
            ip_address(address)
            for instance in proxy.servers
            if instance.mode.transport_protocol == "tcp"
            for address, listen_port, *_ in instance.listen_addrs
            if listen_port == port
        }
        if not listeners:
            return

        try:
            candidates = await asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_STREAM
            )
        except OSError:
            return
        for family, _, _, _, address in candidates:
            ip = ip_address(address[0])
            if family == socket.AF_INET6 and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
                family, address = socket.AF_INET, (str(ip), port)
            if ip in listeners or (
                any(listener.version == ip.version and listener.is_unspecified for listener in listeners)
                and local_address(family, address)
            ):
                server.error = "Beacon Proxy will not connect to its own listener."
                return
