"""Test the candidate runtime transport, not a duplicate implementation."""
import asyncio
import types
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

from event_end_to_end import Television
from event_policy_lab import EPOCH
from fcm_research.transport import DirectADB
from fcm_research.event_stream import COMMAND
from fcm_research.event_policy import EventPolicy, EventRefresh


@asynccontextmanager
async def session():
    tv = Television()
    tv.stream_command = COMMAND
    tv.stream_marker = f"FCM_STREAM_START:{EPOCH}\n".encode()
    server = await asyncio.start_server(tv.run, "127.0.0.1", 0)
    transport = DirectADB(types.SimpleNamespace(), "192.168.1.20")
    transport.host = "127.0.0.1"  # fake endpoint, never a real TV
    transport.signer = object()  # fake peer accepts CNXN; RSA tested separately
    transport.events_enabled = True
    ready = asyncio.Event()
    lost = asyncio.Event()
    lines = []
    def on_ready(epoch):
        assert epoch == EPOCH
        ready.set()
    async def attach():
        await transport.start_events(on_ready, lines.append, lost.set)
    with patch("fcm_research.transport.ADB_PORT", server.sockets[0].getsockname()[1]):
        try:
            yield tv, transport, attach, ready, lost, lines
        finally:
            await asyncio.wait_for(transport.close(), 2)
            server.close()
            await server.wait_closed()
            assert not tv.errors, tv.errors


async def snapshot(transport):
    return await asyncio.wait_for(transport.command("echo FCM_POWER; test"), 3)


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_transport_event_control_and_clean_unload(self):
        async with session() as (tv, transport, attach, ready, lost, lines):
            await snapshot(transport)
            await attach()
            await asyncio.wait_for(ready.wait(), 2)
            stream = transport.event_stream
            await attach()
            self.assertIs(transport.event_stream, stream)
            self.assertEqual(await asyncio.wait_for(
                transport.command("input keyevent 166 && echo SENT"), 2), "SENT\n")
            await tv.tune(2, "VOX HD")
            async with asyncio.timeout(2):
                while not lines:
                    await asyncio.sleep(.01)
            self.assertIn("VOX HD", lines[0])
            self.assertEqual(tv.connections, 1)
            self.assertEqual(tv.keys, 1)
            await asyncio.wait_for(transport.close(), 2)
            self.assertTrue(stream.task.done())
            self.assertIsNone(transport.device)
            self.assertFalse(lost.is_set())
            self.assertEqual(transport.event_failures, 0)
            await attach()
            self.assertIsNone(transport.event_stream)

    async def test_disconnect_fallback_and_upgrade_after_cooldown(self):
        async with session() as (tv, transport, attach, ready, lost, lines):
            await snapshot(transport)
            await attach()
            await asyncio.wait_for(ready.wait(), 2)
            failed = transport.event_stream
            tv.writer.close()
            await tv.writer.wait_closed()
            await asyncio.wait_for(lost.wait(), 2)
            await asyncio.wait_for(asyncio.shield(failed.task), 2)
            self.assertEqual(transport.event_failures, 1)
            await snapshot(transport)
            self.assertFalse(transport.event_capable)
            self.assertIsNone(transport.event_stream)
            self.assertEqual(tv.connections, 2)
            await attach()
            self.assertEqual(tv.connections, 2)
            self.assertEqual(await asyncio.wait_for(
                transport.command("input keyevent 166 && echo SENT"), 2), "SENT\n")
            transport.event_retry_at = 0
            ready.clear()
            await attach()
            await asyncio.wait_for(ready.wait(), 2)
            self.assertTrue(transport.event_capable)
            self.assertEqual(tv.connections, 3)
            self.assertEqual(tv.keys, 1)
            self.assertEqual(transport.event_failures, 1)

    async def test_stream_start_timeout_does_not_leave_unbounded_reader(self):
        async with session() as (tv, transport, attach, ready, lost, lines):
            tv.suppress_stream_marker = True
            await snapshot(transport)
            with patch("fcm_research.event_stream.START_TIMEOUT_SECONDS", .1):
                await attach()
                await asyncio.wait_for(lost.wait(), 2)
                await asyncio.wait_for(asyncio.shield(transport.event_stream.task), 2)
            self.assertFalse(ready.is_set())
            self.assertEqual(transport.event_failures, 1)
            await snapshot(transport)
            self.assertFalse(transport.event_capable)
            self.assertIsNone(transport.event_stream)
            self.assertEqual(tv.connections, 2)

    async def test_control_failure_discards_stream_without_replay(self):
        async with session() as (tv, transport, attach, ready, lost, lines):
            await snapshot(transport)
            await attach()
            await asyncio.wait_for(ready.wait(), 2)
            stream = transport.event_stream
            tv.disconnect_on_key = True
            with self.assertRaises(RuntimeError):
                await asyncio.wait_for(transport.command(
                    "input keyevent 166 && echo SENT"), 2)
            self.assertEqual(tv.keys, 1)
            self.assertEqual(transport.event_failures, 1)
            self.assertTrue(lost.is_set())
            self.assertTrue(stream.task.done())
            self.assertIsNone(transport.device)
            self.assertIsNone(transport.event_stream)
            tv.disconnect_on_key = False
            await snapshot(transport)
            self.assertFalse(transport.event_capable)
            self.assertEqual(tv.keys, 1)
            self.assertEqual(tv.connections, 2)
            self.assertEqual(await asyncio.wait_for(
                transport.command("input keyevent 166 && echo SENT"), 2), "SENT\n")
            self.assertEqual(tv.keys, 2)

    async def test_cancelled_control_releases_idle_stream_without_replay(self):
        async with session() as (tv, transport, attach, ready, lost, lines):
            await snapshot(transport)
            await attach()
            await asyncio.wait_for(ready.wait(), 2)
            stream = transport.event_stream
            tv.stall_on_key = True
            task = asyncio.create_task(transport.command("input keyevent 166 && echo SENT"))
            await asyncio.wait_for(tv.key_started.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
            self.assertTrue(stream.task.done())
            self.assertIsNone(transport.device)
            self.assertIsNone(transport.event_stream)
            self.assertEqual(tv.keys, 1)
            self.assertEqual(transport.event_failures, 1)
            await snapshot(transport)
            self.assertEqual(tv.keys, 1)
            self.assertFalse(transport.event_capable)
            self.assertEqual(tv.connections, 2)

    async def test_event_worker_coalesces_and_retains_events_during_read(self):
        policy = EventPolicy()
        entered, finish = asyncio.Event(), asyncio.Event()
        reads = []
        async def refresh():
            reads.append(1)
            if len(reads) == 1:
                entered.set()
                await finish.wait()
        async def idle():
            pass
        worker = EventRefresh(policy=policy, refresh=refresh,
                              spawn=asyncio.create_task, idle=idle)
        policy.pending = True
        worker.request()
        task = worker.task
        worker.request()
        self.assertIs(worker.task, task)
        try:
            await asyncio.wait_for(entered.wait(), 2)
            policy.pending = True
            worker.request()
            finish.set()
            await asyncio.wait_for(task, 2)
            self.assertEqual(len(reads), 2)
            worker.close()
            policy.pending = True
            worker.request()
            self.assertIs(worker.task, task)
        finally:
            finish.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
