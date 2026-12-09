"""Research-only end-to-end event confirmation with the actual beta 41 reader.

Real pinned ADB library and TCP, simulated Android responses. This does not
modify the running integration or prove firmware lifecycle event coverage.
"""
import asyncio
import base64
import csv
import hashlib
import io
import types
import unittest
from contextlib import aclosing, asynccontextmanager

from adb_shell.adb_device_async import AdbDeviceAsync
from adb_library_concurrency import EOFTransport, SplitWriteExperiment, Peer
from adb_mux_lab import read_packet
from event_policy_lab import EventPolicy, EPOCH, native, lifecycle, sections
from fcm_research.playback import PlaybackReader

STREAM = "events"
STATIONS = {"ZDF HD": 2, "RTL HD": 3, "VOX HD": 8, "arte HD": 9}


def verified_data():
    buffer = io.StringIO(newline="")
    csv.writer(buffer).writerows(
        [["", str(slot), "", "fixture-" + str(slot), name, "DAS1", "1"]
         for name, slot in STATIONS.items()])
    raw = buffer.getvalue().encode()
    digest = hashlib.sha256(raw).hexdigest()
    return {"staged": {"sha256": digest}, "last_verification": {
        "verified": True, "sha256": digest, "expected_sha256": digest,
        "actual_base64": base64.b64encode(raw).decode()}}


class Television(Peer):
    def __init__(self):
        super().__init__()
        self.t = 0
        self.power = "Awake"
        self.live = True
        self.history = [native(-1, "ZDF HD", 2)]
        self.snapshots = 0
        self.keys = 0
        self.stream_open = asyncio.Event()
        self.snapshot_started = asyncio.Event()
        self.snapshot_gate = None
        self.stream_command = STREAM
        self.stream_marker = b"READY\n"
        self.suppress_stream_marker = False
        self.disconnect_on_key = False
        self.stall_on_key = False
        self.key_started = asyncio.Event()

    def snapshot(self):
        data = sections(self.t, "\n".join(self.history), self.power, self.live)
        if self.power != "Awake" or not self.live:
            data["tuner"] = ""
            data["tune_events"] = ""
            data["media"] = str(EPOCH + self.t) if self.power != "Awake" else ""
        return ("\n".join(line for name in ("POWER", "ACTIVITY", "TUNER", "MEDIA", "TUNE_EVENTS")
                          for line in ("FCM_" + name, data[name.lower()])) + "\nFCM_END\n").encode()

    async def tune(self, t, name, *, deliver=True):
        self.t = t
        line = native(t, name, 91 if name == "VOX HD" else 15)
        self.history.append(line)
        if deliver:
            # Split the line across separate packets only after the prior ACK.
            await self.event((line + "\n").encode())
        return line

    async def run(self, reader, writer):
        self.connections += 1
        self.writer = writer
        # ADB stream IDs belong to one physical connection. The next
        # connection may legitimately allocate the same logical IDs.
        self.event_ids = None
        try:
            cmd, version, _, _ = await read_packet(reader)
            assert cmd == b"CNXN"
            await self.send(b"CNXN", version, 4096, b"device::\0")
            while True:
                cmd, local, remote, data = await read_packet(reader)
                if cmd == b"OPEN":
                    remote = 1000 + local
                    await self.send(b"OKAY", remote, local)
                    command = data.rstrip(b"\0").decode()
                    if command == "shell:" + self.stream_command:
                        self.event_ids = (remote, local)
                        self.stream_open.set()
                        if not self.suppress_stream_marker:
                            await self.event(self.stream_marker)
                    elif command.startswith("shell:echo FCM_POWER;"):
                        self.snapshots += 1
                        payload = self.snapshot()
                        self.snapshot_started.set()
                        if self.snapshot_gate is not None:
                            await self.snapshot_gate.wait()
                        await self.send(b"WRTE", remote, local, payload)
                    elif command == "shell:input keyevent 166 && echo SENT":
                        self.keys += 1
                        self.key_started.set()
                        if self.disconnect_on_key:
                            return
                        if not self.stall_on_key:
                            await self.send(b"WRTE", remote, local, b"SENT\n")
                    else:
                        raise AssertionError("Unexpected shell service")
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


class Harness:
    def __init__(self, device, television):
        self.device = device
        self.tv = television
        self.policy = EventPolicy()
        self.signal = asyncio.Event()
        self.ready = asyncio.Event()
        self.closed = False
        self.state = verified_data()
        self.report = {}
        self.read_lock = asyncio.Lock()
        self.manager = types.SimpleNamespace(lock=asyncio.Lock(), transport=object(),
            command=self.command, store=types.SimpleNamespace(async_load=self.load,
                                                             async_save=self.save))
        self.reader = PlaybackReader(self.manager)
        self.task = None

    async def command(self, command):
        # The real PlaybackReader creates all status commands; the fake
        # endpoint only responds with the recorded Android output format.
        return await asyncio.wait_for(self.device.shell(command,
            transport_timeout_s=2, read_timeout_s=2), 3)

    async def load(self):
        return dict(self.state)

    async def save(self, data):
        self.state = dict(data)

    async def listen(self):
        buffer = b""
        try:
            async with aclosing(self.device.streaming_shell(
                    STREAM, read_timeout_s=float("inf"), decode=False)) as stream:
                async for chunk in stream:
                    lines = (buffer + chunk).split(b"\n")
                    buffer = lines.pop()
                    if len(buffer) > 32768:
                        raise ValueError("oversized event")
                    for line in lines:
                        if line == b"READY":
                            self.policy.stream_ready(EPOCH)
                            self.ready.set()
                            self.signal.set()
                        elif self.policy.event(line.decode("utf-8", errors="replace")):
                            self.signal.set()
        finally:
            if not self.closed:
                self.policy.stream_lost()
                self.signal.set()

    async def sample(self):
        async with self.read_lock:
            self.signal.clear()
            self.policy.take_request()
            self.report = await self.reader.read()
            self.policy.snapshot(self.report, self.reader.tracker.last_event,
                                 EPOCH + self.tv.t)
            return self.report

    async def next_event(self):
        await asyncio.wait_for(self.signal.wait(), 2)
        return await self.sample()

    async def start(self):
        self.task = asyncio.create_task(self.listen())
        await asyncio.wait_for(self.ready.wait(), 2)
        return await self.next_event()

    async def close(self):
        self.closed = True
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


@asynccontextmanager
async def lab():
    tv = Television()
    server = await asyncio.start_server(tv.run, "127.0.0.1", 0)
    transport = EOFTransport("127.0.0.1", server.sockets[0].getsockname()[1])
    device = AdbDeviceAsync(transport, default_transport_timeout_s=None, banner="research")
    device._io_manager = SplitWriteExperiment(transport)
    h = Harness(device, tv)
    try:
        assert await device.connect(rsa_keys=[], transport_timeout_s=2, read_timeout_s=2)
        yield h, tv
    finally:
        if tv.snapshot_gate is not None:
            tv.snapshot_gate.set()
        await h.close()
        await asyncio.wait_for(device.close(), 2)
        server.close()
        await server.wait_closed()
        assert not tv.errors, tv.errors


class EndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_event_to_verified_programme_slot(self):
        async with lab() as (h, tv):
            self.assertEqual((await h.start())["number"], 2)
            await asyncio.sleep(.1)
            self.assertEqual(tv.snapshots, 1)
            # Original remote event, not an HA-initiated channel command.
            await tv.tune(2, "VOX HD")
            report = await h.next_event()
            self.assertEqual((report["name"], report["number"]), ("VOX HD", 8))
            self.assertEqual(tv.snapshots, 2)
            self.assertEqual(tv.keys, 0)
            self.assertEqual(tv.connections, 1)
            # An outgoing control command can complete while the stream waits.
            self.assertEqual(await h.command("input keyevent 166 && echo SENT"), "SENT\n")
            self.assertEqual(tv.keys, 1)
            self.assertEqual(tv.snapshots, 2)
            await tv.tune(4, "arte HD")
            report = await h.next_event()
            self.assertEqual((report["name"], report["number"]), ("arte HD", 9))
            self.assertEqual(tv.snapshots, 3)
            self.assertEqual(len(h.policy.confirmed), 2)
            # No power/source evidence: the safety interval stays unchanged.
            self.assertEqual(h.policy.interval, 15)

    async def test_new_event_during_confirmation_is_not_lost(self):
        async with lab() as (h, tv):
            await h.start()
            tv.snapshot_started.clear()
            tv.snapshot_gate = asyncio.Event()
            await tv.tune(2, "VOX HD")
            pending = asyncio.create_task(h.next_event())
            try:
                await asyncio.wait_for(tv.snapshot_started.wait(), 2)
                await tv.tune(3, "arte HD")
                await asyncio.wait_for(h.signal.wait(), 2)
                tv.snapshot_gate.set()
                report = await asyncio.wait_for(pending, 2)
                self.assertEqual(report["name"], "VOX HD")
                report = await h.next_event()
                self.assertEqual((report["name"], report["number"]), ("arte HD", 9))
                self.assertEqual(tv.snapshots, 3)
            finally:
                tv.snapshot_gate.set()
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    async def test_source_standby_wake_and_missing_event(self):
        async with lab() as (h, tv):
            await h.start()
            await tv.tune(2, "RTL HD")
            await h.next_event()
            await tv.tune(3, "VOX HD")
            await h.next_event()
            tv.t = 4
            tv.live = False
            await tv.event((lifecycle(4, "wm_pause_activity", "com.amazon.tv.livetv")+"\n").encode())
            self.assertEqual((await h.next_event())["status"], "not_live_tv")
            tv.live = True
            tv.t = 5
            tv.history.append(native(5, "arte HD"))
            await tv.event((lifecycle(5, "wm_resume_activity", "com.amazon.tv.livetv")+"\n"+tv.history[-1]+"\n").encode())
            self.assertEqual((await h.next_event())["name"], "arte HD")
            tv.t = 6
            tv.power = "Asleep"
            await tv.event((lifecycle(6, "power_screen_state", "0")+"\n").encode())
            self.assertEqual((await h.next_event())["status"], "off")
            self.assertEqual(h.policy.interval, 60)
            tv.power = "Awake"
            tv.t = 8
            tv.history.append(native(8, "VOX HD"))
            await tv.event((lifecycle(8, "power_screen_state", "1")+"\n"+tv.history[-1]+"\n").encode())
            self.assertEqual((await h.next_event())["number"], 8)
            self.assertEqual(h.policy.interval, 120)
            await tv.tune(10, "RTL HD", deliver=False)
            self.assertEqual((await h.sample())["name"], "RTL HD")
            self.assertEqual(h.policy.interval, 15)
            self.assertGreater(h.policy.misses, 0)

    async def test_disconnect_requests_immediate_fallback(self):
        async with lab() as (h, tv):
            await h.start()
            tv.writer.close()
            await tv.writer.wait_closed()
            await asyncio.wait_for(h.signal.wait(), 2)
            self.assertFalse(h.policy.ready)
            self.assertTrue(h.policy.pending)
            self.assertEqual(h.policy.interval, 15)
            await asyncio.gather(h.task, return_exceptions=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
