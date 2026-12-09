"""Research only: test the actual pinned adb-shell library on a fake TCP peer.

Compare stock shared lock with the smallest possible split-write experiment.
No runtime integration, no TV, no authentication claim.
"""
import asyncio
from contextlib import asynccontextmanager
import unittest

from adb_shell.adb_device_async import AdbDeviceTcpAsync, _AdbIOManagerAsync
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


class Peer:
    def __init__(self):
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
