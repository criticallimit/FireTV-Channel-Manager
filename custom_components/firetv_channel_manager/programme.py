"""Resolve the current scheduled programme using optional TV Guide cached EPG."""
import asyncio
import re
import unicodedata
from datetime import datetime, timezone
from time import monotonic

from homeassistant.exceptions import HomeAssistantError


def normalize(value):
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())


def programme_window(payload, name):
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
                        start < end and isinstance(title, str) and title.strip()):
                    key = (title.strip(), start.astimezone(timezone.utc), end.astimezone(timezone.utc))
                    matches.setdefault(key, {"title": title.strip(), "programme_start": start.isoformat(),
                                             "programme_end": end.isoformat(), "guide_channel_id": aliases[0].get("id")})
            except (KeyError, TypeError, ValueError):
                continue
    return list(matches.values())


def programme_at(window, now):
    matches = [item for item in (window or []) if
               datetime.fromisoformat(item["programme_start"]) <= now <
               datetime.fromisoformat(item["programme_end"])]
    return matches[0] if len(matches) == 1 else None


def select_programme(payload, name, now):
    return programme_at(programme_window(payload, name), now)



class CurrentProgrammeReader:
    def __init__(self, hass):
        self.hass = hass
        self.key = None
        self.checked = None
        self.window = None
        self.result = None
        self.requests = 0

    def clear(self):
        self.key = self.checked = self.result = self.window = None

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
            cached = programme_at(self.window, now)
            if cached is not None and tick - self.checked < 300:
                self.result = cached
                return cached
            if cached is None and tick - self.checked < 60 and self.result is None:
                return None
        self.key, self.checked, self.result, self.window = key, tick, None, None
        self.requests += 1
        try:
            async with asyncio.timeout(8):
                payload = await self.hass.services.async_call(
                    "tv_guide", "get_guide", {"at": now.isoformat()},
                    blocking=True, return_response=True)
            self.window = programme_window(payload or {}, name)
            self.result = programme_at(self.window, now)
        except (HomeAssistantError, TimeoutError, ValueError, RuntimeError, TypeError):
            return None
        return self.result
