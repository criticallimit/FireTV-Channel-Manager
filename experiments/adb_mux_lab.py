"""Research-only classic ADB packet routing on a local fake endpoint.

Already connected transport only. No auth, TLS, feature negotiation or
production lifecycle. Run: python experiments/adb_mux_lab.py
"""
import asyncio
import struct
import time
import unittest
from contextlib import asynccontextmanager

H = struct.Struct("<6I")
MAX = 1024 * 1024


def frame(cmd, a, b, data=b""):
    c = int.from_bytes(cmd, "little")
    return H.pack(c, a, b, len(data), sum(data) & 0xffffffff, c ^ 0xffffffff) + data


async def read_packet(reader):
    c, a, b, n, checksum, magic = H.unpack(await reader.readexactly(H.size))
    if n > MAX or c ^ 0xffffffff != magic:
        raise ValueError("header")
    data = await reader.readexactly(n)
    if sum(data) & 0xffffffff != checksum:
        raise ValueError("checksum")
    return c.to_bytes(4, "little"), a, b, data


class Mux:
    def __init__(self, r, w):
        self.r, self.w = r, w
        self.streams = {}
        self.seq = 0
        self.lock = asyncio.Lock()
        self.error = None
        self.reader = asyncio.create_task(self.dispatch())

    async def send(self, cmd, a, b, data=b""):
        async with self.lock:
            self.w.write(frame(cmd, a, b, data))
            await self.w.drain()

    async def dispatch(self):
        try:
            while True:
                cmd, remote, local, data = await read_packet(self.r)
                q = self.streams.get(local)
                if q is None:
                    raise ValueError("unknown stream")
                q.put_nowait((cmd, remote, data))
        except (Exception, asyncio.CancelledError) as e:
            self.error = e
            for q in self.streams.values():
                q.put_nowait(e)

    async def receive(self, q):
        x = await q.get()
        if isinstance(x, BaseException):
            raise ConnectionError("transport ended") from x
        return x

    async def open(self, service):
        if self.error is not None:
            raise ConnectionError("transport ended")
        self.seq += 1
        local = self.seq
        q = self.streams[local] = asyncio.Queue()
        await self.send(b"OPEN", local, 0, service.encode() + b"\0")
        cmd, remote, data = await self.receive(q)
        if cmd != b"OKAY":
            raise ValueError("open")
        return local, remote, q

    async def next(self, stream):
        local, remote, q = stream
        cmd, remote2, data = await self.receive(q)
        if remote != remote2:
            raise ValueError("remote id")
        if cmd == b"WRTE":
            await self.send(b"OKAY", local, remote)
            return data
        if cmd == b"CLSE":
            await self.send(b"CLSE", local, remote)
            self.streams.pop(local)
            return None
        raise ValueError("command")

    async def shell(self, service):
        stream = await self.open(service)
        chunks = []
        while (part := await self.next(stream)) is not None:
            chunks.append(part)
        return b"".join(chunks)

    async def close(self):
        self.w.close()
        await self.w.wait_closed()
        await self.reader


class Endpoint:
    def __init__(self):
        self.connections = 0
        self.stream = None
        self.w = None
        self.acks = []
        self.commands = 0
        self.tx = asyncio.Lock()

    async def send(self, cmd, a, b, data=b"", fragment=False):
        async with self.tx:
            p = frame(cmd, a, b, data)
            if fragment:
                for i in range(0, len(p), 7):
                    self.w.write(p[i:i+7])
                    await self.w.drain()
                    await asyncio.sleep(0)
            else:
                self.w.write(p)
                await self.w.drain()

    async def serve(self, r, w):
        self.connections += 1
        self.w = w
        try:
            while True:
                cmd, local, remote, data = await read_packet(r)
                if cmd == b"OPEN":
                    remote = 1000 + local
                    await self.send(b"OKAY", remote, local)
                    if data == b"shell:events\0":
                        self.stream = (remote, local)
                    else:
                        self.commands += 1
                        await self.send(b"WRTE", remote, local, data[:-1], fragment=True)
                elif cmd == b"OKAY":
                    self.acks.append((remote, local))
                    if (remote, local) != self.stream:
                        await self.send(b"CLSE", remote, local)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            w.close()
            await w.wait_closed()

    async def event(self, data):
        await self.send(b"WRTE", *self.stream, data, fragment=True)


@asynccontextmanager
async def lab():
    endpoint = Endpoint()
    server = await asyncio.start_server(endpoint.serve, "127.0.0.1", 0)
    r, w = await asyncio.open_connection(*server.sockets[0].getsockname())
    mux = Mux(r, w)
    try:
        yield endpoint, mux
    finally:
        await mux.close()
        server.close()
        await server.wait_closed()


class Tests(unittest.IsolatedAsyncioTestCase):
    async def test_idle_stream_does_not_block_control(self):
        async with lab() as (e, m):
            stream = await m.open("shell:events")
            waiting = asyncio.create_task(m.next(stream))
            await asyncio.sleep(.1)
            start = time.monotonic()
            self.assertEqual(await asyncio.wait_for(m.shell("shell:echo OK"), 1), b"shell:echo OK")
            elapsed = (time.monotonic() - start) * 1000
            self.assertFalse(waiting.done())
            self.assertEqual(e.connections, 1)
            self.assertEqual(e.commands, 1)
            self.assertEqual(e.acks.count(e.stream), 0)
            await e.event(b"arte HD")
            self.assertEqual(await waiting, b"arte HD")
            print(f"idle stream concurrent command: {elapsed:.2f} ms (loopback only)")

    async def test_interleaved_fragmented_packets(self):
        async with lab() as (e, m):
            stream = await m.open("shell:events")
            waits = asyncio.create_task(m.next(stream))
            tasks = [asyncio.create_task(m.shell(f"shell:echo {i}")) for i in range(100)]
            await e.event(b"VOX HD")
            self.assertEqual(await waits, b"VOX HD")
            out = await asyncio.wait_for(asyncio.gather(*tasks), 5)
            self.assertEqual(out, [f"shell:echo {i}".encode() for i in range(100)])
            self.assertEqual(e.connections, 1)
            self.assertEqual(e.commands, 100)
            self.assertEqual(len(m.streams), 1)

    async def test_disconnect_releases_waiters(self):
        async with lab() as (e, m):
            stream = await m.open("shell:events")
            waiting = asyncio.create_task(m.next(stream))
            e.w.close()
            await e.w.wait_closed()
            with self.assertRaises(ConnectionError):
                await asyncio.wait_for(waiting, 1)
            with self.assertRaises(ConnectionError):
                await m.open("shell:echo OK")

    async def test_bad_packet_rejected(self):
        async with lab() as (e, m):
            stream = await m.open("shell:events")
            waiting = asyncio.create_task(m.next(stream))
            p = bytearray(frame(b"WRTE", *e.stream, b"x"))
            p[-1] ^= 1
            e.w.write(p)
            await e.w.drain()
            with self.assertRaises(ConnectionError):
                await asyncio.wait_for(waiting, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
