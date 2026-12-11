"""Offline tests for the Bridge-owned bookmark schedule."""
import asyncio
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import AsyncMock

path = Path(__file__).resolve().parents[1] / "custom_components/firetv_channel_manager/bookmark_schedule.py"
spec = importlib.util.spec_from_file_location("bookmark_schedule_test", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class BookmarkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
        self.start = self.now + timedelta(minutes=5)
        self.deadline = self.start - timedelta(minutes=1)
        self.rows = []
        self.timers = []
        self.tune = AsyncMock()
        async def read():
            return {"bookmarks": list(self.rows)}
        def schedule_at(when, callback):
            item = {"when":when, "callback":callback, "cancelled":False}
            self.timers.append(item)
            def cancel(): item["cancelled"] = True
            return cancel
        self.read = AsyncMock(side_effect=read)
        self.scheduler = module.BookmarkSchedule(read=self.read, tune=self.tune,
            schedule_at=schedule_at, spawn=asyncio.create_task, now=lambda:self.now)

    def row(self, channel_id="de:ard", name="Das Erste", start=None):
        start = start or self.start
        return {"channelId":channel_id, "channel":name, "start":start.isoformat(),
                "end":(start+timedelta(hours=1)).isoformat()}

    async def drain(self):
        while self.scheduler.tasks:
            await asyncio.gather(*tuple(self.scheduler.tasks))

    async def refresh(self):
        self.scheduler.refresh()
        await self.drain()

    async def fire(self):
        self.now = self.deadline
        self.timers[-1]["callback"]()
        await self.drain()

    async def asyncTearDown(self):
        await self.scheduler.close()

    async def test_future_only_once_and_next_deadline(self):
        later = self.start + timedelta(hours=1)
        self.rows = [self.row(),self.row(),self.row("de:zdf","ZDF",later)]
        await self.refresh()
        self.assertEqual(self.scheduler.next_at,self.deadline)
        first = self.timers[-1]["callback"]
        await self.fire()
        self.tune.assert_awaited_once_with("de:ard","Das Erste")
        self.assertEqual(self.scheduler.next_at,later - timedelta(minutes=1))
        first()
        await self.drain()
        self.tune.assert_awaited_once()
        self.assertEqual(self.read.await_count,2)

    async def test_removal_cancels_and_stale_timer_is_ignored(self):
        self.rows = [self.row()]
        await self.refresh()
        old = self.timers[-1]
        self.rows = []
        await self.refresh()
        self.assertTrue(old["cancelled"])
        self.assertIsNone(self.scheduler.next_at)
        self.now = self.deadline
        old["callback"]()
        await self.drain()
        self.tune.assert_not_awaited()

    async def test_deadline_rechecks_removed_bookmark(self):
        self.rows = [self.row()]
        await self.refresh()
        self.rows = []
        await self.fire()
        self.tune.assert_not_awaited()

    async def test_conflict_and_no_late_startup(self):
        self.rows = [self.row(),self.row("de:zdf","ZDF")]
        await self.refresh()
        await self.fire()
        self.tune.assert_not_awaited()
        self.now = self.deadline + timedelta(seconds=1)
        await self.refresh()
        self.assertIsNone(self.scheduler.next_at)

    async def test_failed_tuning_does_not_retry(self):
        self.rows = [self.row()]
        self.tune.side_effect = RuntimeError("TV off")
        await self.refresh()
        await self.fire()
        await self.refresh()
        self.tune.assert_awaited_once()
        self.assertIsNone(self.scheduler.next_at)

    async def test_edit_at_tuning_deadline_preserves_existing_deadline_only(self):
        self.rows = [self.row()]
        await self.refresh()
        old = self.timers[-1]
        self.now = self.deadline
        self.rows.append(self.row("de:zdf", "ZDF", self.start + timedelta(hours=1)))
        await self.refresh()
        self.assertTrue(old["cancelled"])
        self.assertEqual(self.scheduler.next_at, self.deadline)
        old["callback"]()
        self.timers[-1]["callback"]()
        await self.drain()
        self.tune.assert_awaited_once_with("de:ard", "Das Erste")

    async def test_edit_during_due_read_revalidates_without_losing_deadline(self):
        self.rows = [self.row()]
        await self.refresh()
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked_read():
            entered.set()
            await release.wait()
            return {"bookmarks": list(self.rows)}
        self.read.side_effect = blocked_read
        self.now = self.deadline
        self.timers[-1]["callback"]()
        await entered.wait()
        self.scheduler.refresh()
        release.set()
        await self.drain()
        self.assertEqual(self.scheduler.next_at, self.deadline)
        self.tune.assert_not_awaited()
        self.timers[-1]["callback"]()
        await self.drain()
        self.tune.assert_awaited_once_with("de:ard", "Das Erste")

    async def test_tunes_exactly_one_minute_before_start_not_again_at_start(self):
        self.rows = [self.row()]
        await self.refresh()
        self.assertEqual(self.timers[-1]["when"], self.start - timedelta(seconds=60))
        self.now = self.deadline - timedelta(seconds=1)
        self.tune.assert_not_awaited()
        await self.fire()
        self.assertEqual(self.start - self.now, timedelta(seconds=60))
        self.tune.assert_awaited_once()
        self.now = self.start
        await self.refresh()
        self.assertIsNone(self.scheduler.next_at)
        self.tune.assert_awaited_once()

    async def test_new_bookmark_inside_last_minute_does_not_catch_up(self):
        self.now = self.start - timedelta(seconds=20)
        self.rows = [self.row()]
        await self.refresh()
        self.assertIsNone(self.scheduler.next_at)
        self.tune.assert_not_awaited()

    async def test_close_cancels_timer(self):
        self.rows = [self.row()]
        await self.refresh()
        old = self.timers[-1]
        await self.scheduler.close()
        self.assertTrue(old["cancelled"])
        old["callback"]()
        await self.drain()
        self.tune.assert_not_awaited()
