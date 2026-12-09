"""Single-connection event-capable adapter for the pinned adb-shell 0.4.4.

The existing library handles authentication, packet parsing, routing and ACKs.
Only writes use an independent lock. Always discard the whole connection on
stream cancellation or failure, never resume a partially consumed packet.
"""
import asyncio
from adb_shell.adb_device_async import AdbDeviceAsync, _AdbIOManagerAsync
from adb_shell.transport.tcp_transport_async import TcpTransportAsync


class SplitWriteIO(_AdbIOManagerAsync):
    def __init__(self, transport):
        super().__init__(transport)
        self.write_lock = asyncio.Lock()

    async def send(self, msg, adb_info):
        async with self.write_lock:
            await self._send(msg, adb_info)


class EOFTransport(TcpTransportAsync):
    async def bulk_read(self, numbytes, transport_timeout_s):
        data = await super().bulk_read(numbytes, transport_timeout_s)
        if not data:
            raise ConnectionError("ADB peer disconnected")
        return data


def event_device(host, port):
    transport = EOFTransport(host, port)
    device = AdbDeviceAsync(transport, default_transport_timeout_s=None)
    device._io_manager = SplitWriteIO(transport)
    return device


def sequential_device(host, port):
    """Stock ADB I/O manager, with EOF detection and the original timeout.

    adb-shell 0.4.4 loops on empty reads until its read deadline. Treat a closed
    socket as a connection error before that loop can block the HA event loop.
    No packet routing or concurrent writes are used on this path.
    """
    return AdbDeviceAsync(EOFTransport(host, port), default_transport_timeout_s=5)
