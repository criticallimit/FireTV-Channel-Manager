"""Research only: test the actual pinned adb-shell library on a fake TCP peer.

Compare stock shared lock with the smallest possible split-write experiment.
No runtime integration, no TV, no authentication claim.
"""
import asyncio
from contextlib import asynccontextmanager
import unittest

from adb_shell.adb_device_async import AdbDeviceAsync, AdbDeviceTcpAsync, _AdbIOManagerAsync
from adb_shell.transport.tcp_transport_async import TcpTransportAsync
from adb_shell.auth.keygen import keygen
from adb_shell.auth.sign_pythonrsa import PythonRSASigner
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, utils
from pathlib import Path
from tempfile import TemporaryDirectory
from adb_mux_lab import frame, read_packet


class SplitWriteExperiment(_AdbIOManagerAsync):
    def __init__(self, transport):
        super().__init__(transport)
        self.write_lock = asyncio.Lock()

    async def send(self, msg, adb_info):
        # Keep the existing packet reader, routing, framing and handshake.
        # This is deliberately not yet a production implementation.
        async with self.write_lock:
            await self._send(msg, adb_info)


class EOFTransport(TcpTransportAsync):
    """Avoid a spinning reader on EOF with an unlimited idle-stream timeout."""
    async def bulk_read(self, numbytes, transport_timeout_s):
        data = await super().bulk_read(numbytes, transport_timeout_s)
        if not data:
            raise ConnectionError("ADB peer disconnected")
        return data


class Peer:
    def __init__(self, public_key=None):
        self.public_key = public_key
        self.authenticated = 0
        self.connections = 0
        self.writer = None
        self.event_ids = None
        self.control_open = asyncio.Event()
        self.command_count = 0
        self.write_lock = asyncio.Lock()
        self.errors = []

    async def send(self, cmd, a, b, payload=b""):
        async with self.write_lock:
            self.writer.write(frame(cmd, a, b, payload))
            await self.writer.drain()

    async def event(self, payload):
        await self.send(b"WRTE", *self.event_ids, payload)

    async def run(self, reader, writer):
        self.connections += 1
        self.writer = writer
        try:
            cmd, version, _, _ = await read_packet(reader)
            assert cmd == b"CNXN"
            if self.public_key is not None:
                token = b"\x7f" * 20
                await self.send(b"AUTH", 1, 0, token)
                auth, kind, _, signature = await read_packet(reader)
                assert auth == b"AUTH" and kind == 2
                self.public_key.verify(signature, token, padding.PKCS1v15(),
                                       utils.Prehashed(hashes.SHA1()))
                self.authenticated += 1
            await self.send(b"CNXN", version, 4096, b"device::\0")
            while True:
                cmd, local, remote, data = await read_packet(reader)
                if cmd == b"OPEN":
                    remote = 1000 + local
                    await self.send(b"OKAY", remote, local)
                    if data == b"shell:events\0":
                        self.event_ids = (remote, local)
                        await self.event(b"READY\n")
                    else:
                        self.control_open.set()
                        self.command_count += 1
                        if data != b"shell:stall\0":
                            await self.send(b"WRTE", remote, local, data[:-1] + b"\n")
                elif cmd == b"OKAY":
                    if (remote, local) != self.event_ids:
                        await self.send(b"CLSE", remote, local)
                elif cmd != b"CLSE":
                    raise AssertionError(cmd)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except Exception as exc:
            self.errors.append(exc)
        finally:
            writer.close()
            await writer.wait_closed()


@asynccontextmanager
async def session(split=False):
    peer = Peer()
    server = await asyncio.start_server(peer.run, "127.0.0.1", 0)
    device = AdbDeviceTcpAsync("127.0.0.1", server.sockets[0].getsockname()[1],
                               default_transport_timeout_s=3, banner="research")
    if split:
        device._io_manager = SplitWriteExperiment(device._io_manager._transport)
    assert await device.connect(rsa_keys=[], transport_timeout_s=3, read_timeout_s=3)
    stream = device.streaming_shell("events", transport_timeout_s=3,
                                    read_timeout_s=3, decode=False)
    assert await anext(stream) == b"READY\n"
    idle = asyncio.create_task(anext(stream))
    await asyncio.sleep(.05)
    tasks = [idle]
    try:
        yield peer, device, idle, tasks
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await stream.aclose()
        await device.close()
        server.close()
        await server.wait_closed()
        assert not peer.errors, peer.errors


class ActualLibraryTests(unittest.IsolatedAsyncioTestCase):
    async def test_stock_idle_read_blocks_outgoing_command(self):
        async with session() as (peer, device, idle, tasks):
            command = asyncio.create_task(device.shell("echo test"))
            tasks.append(command)
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(peer.control_open.wait(), .15)
            self.assertFalse(command.done())
            # Unblock the stock reader without a heartbeat or cancellation.
            await peer.event(b"arte HD\n")
            self.assertEqual(await asyncio.wait_for(idle, 1), b"arte HD\n")
            self.assertEqual(await asyncio.wait_for(command, 1), "shell:echo test\n")
            self.assertEqual(peer.connections, 1)

    async def test_split_write_idle_stream_does_not_block_control(self):
        async with session(split=True) as (peer, device, idle, tasks):
            # Multiple actual shell requests, no events to free the read lock.
            for i in range(10):
                command = asyncio.create_task(device.shell(f"echo {i}"))
                tasks.append(command)
                self.assertEqual(await asyncio.wait_for(command, 1),
                                 f"shell:echo {i}\n")
                self.assertFalse(idle.done())
            self.assertEqual(peer.command_count, 10)
            self.assertEqual(peer.connections, 1)
            await peer.event(b"VOX HD\n")
            self.assertEqual(await asyncio.wait_for(idle, 1), b"VOX HD\n")


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_authenticated_idle_disconnect_and_reconnect(self):
        # Use the production signer's actual key format and verify the signature,
        # not just an unconditional AUTH success from the fake endpoint.
        with TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "adbkey")
            keygen(path)
            signer = PythonRSASigner.FromRSAKeyPath(path)
            public = serialization.load_pem_private_key(Path(path).read_bytes(), None).public_key()
            peer = Peer(public)
            server = await asyncio.start_server(peer.run, "127.0.0.1", 0)
            transport = EOFTransport("127.0.0.1", server.sockets[0].getsockname()[1])
            device = AdbDeviceAsync(transport, default_transport_timeout_s=None, banner="research")
            device._io_manager = SplitWriteExperiment(transport)
            stream = idle = None
            try:
                self.assertTrue(await device.connect(rsa_keys=[signer], transport_timeout_s=2,
                                                     read_timeout_s=2, auth_timeout_s=2))
                self.assertEqual(peer.authenticated, 1)
                stream = device.streaming_shell("events", read_timeout_s=float("inf"), decode=False)
                self.assertEqual(await asyncio.wait_for(anext(stream), 1), b"READY\n")
                idle = asyncio.create_task(anext(stream))
                # Idle longer than a short command's timeout without heartbeats.
                await asyncio.sleep(.35)
                self.assertFalse(idle.done())
                self.assertEqual(peer.command_count, 0)
                self.assertEqual(await asyncio.wait_for(device.shell("echo test",
                    transport_timeout_s=.15, read_timeout_s=.15), 1), "shell:echo test\n")
                self.assertFalse(idle.done())
                self.assertEqual(peer.connections, 1)
                # Disconnect must terminate the infinite read instead of spinning.
                peer.writer.close()
                await peer.writer.wait_closed()
                with self.assertRaises(ConnectionError):
                    await asyncio.wait_for(idle, 1)
                await stream.aclose()
                await asyncio.wait_for(device.close(), 1)
                self.assertFalse(device.available)
                # Same key and client can reconnect after closing the old socket.
                self.assertTrue(await device.connect(rsa_keys=[signer], transport_timeout_s=2,
                                                     read_timeout_s=2, auth_timeout_s=2))
                self.assertEqual(await asyncio.wait_for(device.shell("echo after"), 1),
                                 "shell:echo after\n")
                self.assertEqual(peer.connections, 2)
                self.assertEqual(peer.authenticated, 2)
                self.assertFalse(peer.errors)
            finally:
                if idle is not None and not idle.done():
                    idle.cancel()
                    await asyncio.gather(idle, return_exceptions=True)
                if stream is not None:
                    await stream.aclose()
                await asyncio.wait_for(device.close(), 2)
                server.close()
                await server.wait_closed()

    async def test_missing_command_response_requires_bounded_abort(self):
        async with session(split=True) as (peer, device, idle, tasks):
            command = asyncio.create_task(device.shell("stall"))
            tasks.append(command)
            # The request reaches the peer, but no response comes back.
            await asyncio.wait_for(peer.control_open.wait(), 1)
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(command, .2)
            self.assertTrue(command.cancelled())
            self.assertEqual(peer.command_count, 1)
            # Never silently replay an unconfirmed command. Context teardown
            # cancels the stream before closing the shared connection.


if __name__ == "__main__":
    unittest.main(verbosity=2)
