"""Resolve the current scheduled programme using optional TV Guide cached EPG."""
import asyncio
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from time import monotonic

from homeassistant.exceptions import HomeAssistantError


def normalize(value):
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())


def select_programme(payload, name, now):
    channels = [ch for ch in payload.get("channels", []) if isinstance(ch, dict)]
    key = normalize(name)
    if not key:
        return None
    exact = [ch for ch in channels if normalize(ch.get("name")) == key]
    if not exact:
        neutral = re.sub(r"\s+(?:hd|sd|uhd|4k)$", "", key)
        if neutral == key:
            return None
        exact = [ch for ch in channels if normalize(ch.get("name")) == neutral]
    # TV Guide returns main stations and country-prefixed personal copies
    # in the same response. Collapse only aliases of the SAME source.
    def identity(channel):
        channel_id = str(channel.get("id") or "")
        source_id = channel.get("source_channel_id")
        country = channel.get("source_country")
        if source_id and country:
            return str(country), str(source_id)
        if ":" in channel_id:
            return tuple(channel_id.split(":", 1))
        return str(payload.get("country") or ""), channel_id

    groups = {}
    for channel in exact:
        groups.setdefault(identity(channel), []).append(channel)
    if len(groups) != 1:
        return None
    aliases = next(iter(groups.values()))
    matches = {}
    for channel in aliases:
        for item in channel.get("programs", []):
            try:
                start = datetime.fromisoformat(item["start"])
                end = datetime.fromisoformat(item["end"])
                title = item["title"]
                if (start.tzinfo is not None and end.tzinfo is not None and
                        start <= now < end and isinstance(title, str) and title.strip()):
                    key = (title.strip(), start.astimezone(timezone.utc), end.astimezone(timezone.utc))
                    matches.setdefault(key, {"title": title.strip(), "programme_start": start.isoformat(),
                                             "programme_end": end.isoformat(), "guide_channel_id": aliases[0].get("id")})
            except (KeyError, TypeError, ValueError):
                continue
    return next(iter(matches.values())) if len(matches) == 1 else None



class CurrentProgrammeReader:
    def __init__(self, hass):
        self.hass = hass
        self.key = None
        self.checked = None
        self.result = None
        self.requests = 0

    def clear(self):
        self.key = self.checked = self.result = None

    async def read(self, report, *, now=None):
        now = now or datetime.now(timezone.utc)
        name = report.get("name")
        if (report.get("status") != "live_tv" or not name or
                not self.hass.services.has_service("tv_guide", "get_guide")):
            self.clear()
            return None
        key = (name, report.get("reception"))
        tick = monotonic()
        if self.key == key and self.checked is not None:
            if self.result is None and tick - self.checked < 60:
                return None
            if self.result is not None and valid_programme(self.result, now):
                return self.result
        self.key, self.checked, self.result = key, tick, None
        try:
            async with asyncio.timeout(8):
                self.requests += 1
                payload = await self.hass.services.async_call(
                    "tv_guide", "get_guide", {"at": now.isoformat()},
                    blocking=True, return_response=True)
            self.result = select_programme(payload or {}, name, now)
        except (HomeAssistantError, TimeoutError, ValueError, RuntimeError, TypeError):
            return None
        return self.result


def valid_programme(programme, now):
    return (datetime.fromisoformat(programme["programme_start"]) <= now
            < datetime.fromisoformat(programme["programme_end"]))


class ProgrammeSchedule:
    """HA-local one-shot EPG scheduling; no access to the TV transport.

    All callbacks run on the HA event loop. Key changes invalidate old results
    before publishing. The reader lock serializes even cancelled requests.
    """
    def __init__(self, reader, *, schedule_at, spawn, now=None):
        self.reader = reader
        self.schedule_at = schedule_at
        self.spawn = spawn
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.key = None
        self.report = None
        self.result = None
        self.next_at = None
        self.cancel_timer = None
        self.task = None
        self.generation = 0
        self.closed = False
        self.notify = None
        self.lock = asyncio.Lock()
        self.timer_fires = 0

    def _cancel_timer(self):
        if self.cancel_timer is not None:
            self.cancel_timer()
        self.cancel_timer = self.next_at = None

    def _invalidate(self):
        self.generation += 1
        self._cancel_timer()
        if self.task is not None and not self.task.done():
            self.task.cancel()
        self.task = None
        self.result = None

    def close(self):
        self.closed = True
        self._invalidate()
        self.key = self.report = self.notify = None

    def observe(self, report):
        if self.closed:
            return
        key = ((report["name"], report.get("reception"))
               if report.get("status") == "live_tv" and report.get("name") else None)
        if key != self.key:
            self._invalidate()
            self.key = key
            self.report = dict(report) if key else None
            if key:
                self._start()
            return
        if key is None:
            return
        self.report = dict(report)
        # A wall-clock correction can make a cached programme invalid or
        # bring a deadline forward. Normal TV samples do not refetch valid EPG.
        now = self.now()
        if self.task is not None and not self.task.done():
            return
        if ((self.result is not None and not valid_programme(self.result, now))
                or self.next_at is None or now >= self.next_at
                or (self.result is None and self.next_at - now > timedelta(seconds=60))):
            self._cancel_timer()
            self._start()

    def _start(self):
        if self.closed or self.key is None:
            return
        generation = self.generation
        report = dict(self.report)
        self.task = self.spawn(self._load(generation, report))

    def _at_deadline(self, generation):
        if self.closed or generation != self.generation:
            return
        self.cancel_timer = self.next_at = None
        self.timer_fires += 1
        self._start()

    async def _load(self, generation, report):
        async with self.lock:
            if self.closed or generation != self.generation:
                return
            # Only the serialized load touches the reader cache. A previous
            # cancelled call cannot populate the new channel's result.
            if self.reader.key != self.key:
                self.reader.clear()
            result = await self.reader.read(report, now=self.now())
            if self.closed or generation != self.generation:
                return
            now = self.now()
            self.result = result if result is not None and valid_programme(result, now) else None
            # If the request itself crossed the programme boundary, retry
            # promptly instead of displaying the expired title.
            if self.result is not None:
                self.next_at = datetime.fromisoformat(self.result["programme_end"])
            else:
                self.next_at = now + timedelta(seconds=1 if result is not None else 60)
            self.cancel_timer = self.schedule_at(
                self.next_at, lambda: self._at_deadline(generation))
            if self.notify is not None:
                self.notify()

    def current(self):
        if self.result is None or not valid_programme(self.result, self.now()):
            return None
        return self.result
