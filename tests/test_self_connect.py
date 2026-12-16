import socket
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from llm_proxy.self_connect import SelfConnectGuard


class SelfConnectTest(IsolatedAsyncioTestCase):
    async def test_wildcard_listener_rejects_local_destination_and_alias(self):
        listener = SimpleNamespace(
            listen_addrs=[("0.0.0.0", 18083), ("::", 18083, 0, 0)],
            mode=SimpleNamespace(transport_protocol="tcp"),
        )
        proxy = SimpleNamespace(servers=[listener])
        master = SimpleNamespace(addons={"proxyserver": proxy})
        guard = SelfConnectGuard()
        with patch("llm_proxy.self_connect.ctx.master", master, create=True):
            for address, blocked in (
                (("127.0.0.1", 18083), True),
                (("::1", 18083), True),
                (("::ffff:127.0.0.1", 18083), True),
                (("192.0.2.1", 18083), False),
                (("127.0.0.1", 18767), False),
            ):
                with self.subTest(address=address):
                    server = SimpleNamespace(address=address, transport_protocol="tcp", error=None)
                    await guard.server_connect(SimpleNamespace(server=server))
                    self.assertEqual(bool(server.error), blocked)

            resolver = AsyncMock(return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 18083)),
            ])
            with patch("asyncio.get_running_loop") as get_loop:
                get_loop.return_value.getaddrinfo = resolver
                server = SimpleNamespace(address=("proxy.test", 18083), transport_protocol="tcp", error=None)
                await guard.server_connect(SimpleNamespace(server=server))
            self.assertTrue(server.error)
