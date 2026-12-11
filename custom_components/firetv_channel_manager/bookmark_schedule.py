"""Tune bookmarked programmes one minute before start, owned by the TV Bridge."""
import asyncio
from datetime import datetime, timedelta, timezone
import logging

_LOGGER = logging.getLogger(__name__)
CHANGE_EVENT = "tv_guide_bookmarks_changed"
LEAD_TIME = timedelta(minutes=1)
GRACE = timedelta(seconds=30)


class BookmarkSchedule:
    def __init__(self, *, read, tune, schedule_at, spawn, now=None):
        self.read, self.tune = read, tune
        self.schedule_at, self.spawn = schedule_at, spawn
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.cancel_timer = None
        self.next_at = None
        self.generation = 0
        self.closed = False
        self.tasks = set()
        self.handled = set()
        self.planned = set()
        self.unsubscribers = []

    def _cancel_timer(self):
        if self.cancel_timer is not None:
            self.cancel_timer()
        self.cancel_timer = self.next_at = None

    def _spawn(self, coro):
        task = self.spawn(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def refresh(self):
        """Read committed bookmarks after a change, startup or service reload."""
        if self.closed:
            return
        self.generation += 1
        self._cancel_timer()
        self._spawn(self._reload(self.generation))

    async def _read(self):
        try:
            async with asyncio.timeout(8):
                payload = await self.read()
            return payload.get("bookmarks", []) if isinstance(payload, dict) else []
        except Exception as exc:
            _LOGGER.debug("TV Guide bookmark read skipped: %s", exc)
            return []

    @staticmethod
    def _slots(rows):
        for row in rows if isinstance(rows, list) else []:
            try:
                start = datetime.fromisoformat(row["start"])
                end = datetime.fromisoformat(row["end"])
                channel_id, name = row["channelId"], row["channel"]
                if (start.tzinfo is not None and end.tzinfo is not None and start < end
                        and isinstance(channel_id, str) and channel_id
                        and isinstance(name, str) and name):
                    yield start.astimezone(timezone.utc) - LEAD_TIME, end, channel_id, name
            except (KeyError, TypeError, ValueError, OverflowError):
                continue

    def _arm(self, rows, generation):
        if self.closed or generation != self.generation:
            return
        self._cancel_timer()
        now = self.now()
        self.handled = {slot for slot in self.handled if slot >= now - timedelta(days=1)}
        # Preserve previously planned deadlines across an edit at the tuning
        # instant. Never catch up on a missed deadline at startup.
        starts = {start for start, end, _, _ in self._slots(rows)
                  if end > now and start not in self.handled
                  and (start > now or (start in self.planned and now - start <= GRACE))}
        self.planned = starts
        if starts:
            start = min(starts)
            self.next_at = start
            self.cancel_timer = self.schedule_at(max(now, start), lambda: self._on_due(start, generation))

    async def _reload(self, generation):
        rows = await self._read()
        self._arm(rows, generation)

    def _on_due(self, start, generation):
        if self.closed or generation != self.generation or self.next_at != start:
            return
        self.cancel_timer = self.next_at = None
        self._spawn(self._due(start, generation))

    async def _due(self, start, generation):
        # Re-read only at the actual deadline so a removed bookmark can never
        # tune using an outdated cached list. No interval polling is needed.
        rows = await self._read()
        if self.closed or generation != self.generation:
            return
        now = self.now()
        # A newer refresh owns the deadline if it superseded this read.
        # Mark handled only once the current read is accepted.
        if now >= start:
            self.handled.add(start)
        self._arm(rows, generation)
        if not start <= now <= start + GRACE:
            return
        targets = {(channel_id, name) for when, end, channel_id, name in self._slots(rows)
                   if when == start and end > now}
        if len(targets) != 1:
            if targets:
                _LOGGER.warning("Automatic TV tuning skipped: conflicting bookmarks")
            return
        try:
            await self.tune(*next(iter(targets)))
        except Exception as exc:
            # One attempt only; never wake a TV or unexpectedly retry later.
            _LOGGER.debug("Automatic TV tuning skipped or failed: %s", exc)

    async def close(self):
        if not self.closed:
            self.closed = True
            self.generation += 1
            self._cancel_timer()
            for unsubscribe in self.unsubscribers:
                unsubscribe()
            self.unsubscribers.clear()
        if self.tasks:
            await asyncio.gather(*tuple(self.tasks), return_exceptions=True)


def start_bookmark_schedule(hass, domain):
    """Connect a single scheduler to HA's bus and the existing tuning path."""
    from homeassistant.core import callback
    from homeassistant.helpers.event import async_track_point_in_utc_time
    from .tuning import tune_channel

    async def read():
        if not hass.services.has_service("tv_guide", "get_saved_programmes"):
            return {}
        return await hass.services.async_call("tv_guide", "get_saved_programmes", {},
                                              blocking=True, return_response=True)

    async def tune(channel_id, name):
        managers = list(hass.data.get(domain, {}).values())
        if len(managers) == 1:
            await tune_channel(managers[0], channel_id, expected_name=name)

    def schedule_at(when, handler):
        @callback
        def at_deadline(_now):
            handler()
        return async_track_point_in_utc_time(hass, at_deadline, when)

    schedule = BookmarkSchedule(read=read, tune=tune, schedule_at=schedule_at,
                                spawn=hass.async_create_task)

    @callback
    def changed(_event):
        schedule.refresh()

    @callback
    def service_changed(event):
        if event.data.get("domain") == "tv_guide" and event.data.get("service") == "get_saved_programmes":
            schedule.refresh()

    async def stop(_event):
        await schedule.close()

    schedule.unsubscribers.extend([
        hass.bus.async_listen(CHANGE_EVENT, changed),
        hass.bus.async_listen("service_registered", service_changed),
        hass.bus.async_listen("service_removed", service_changed),
        hass.bus.async_listen_once("homeassistant_stop", stop),
    ])
    schedule.refresh()
    return schedule
