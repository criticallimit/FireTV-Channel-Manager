"""Resolve the current scheduled programme using optional TV Guide cached EPG."""
import asyncio
import re
import unicodedata
from datetime import datetime, timezone
from time import monotonic

from homeassistant.exceptions import HomeAssistantError

# Exact native names from the existing regional synchronization policy;
# canonical IDs from HA-TV-Guide German main-channel catalogue.
REGIONAL_GUIDE_IDS = {
    "ndr fs nds": "ndr", "wdr duisburg": "wdr", "wdr hd duisburg": "wdr",
    "mdr thüringen": "mdr", "rbb berlin": "rbb", "br fernsehen süd": "br",
    "swr bw": "swr", "hr-fernsehen": "hr",
}


def normalize(value):
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())


def select_programme(payload, name, now):
    channels = [ch for ch in payload.get("channels", []) if isinstance(ch, dict)]
    key = normalize(name)
    if not key:
        return None
    exact = [ch for ch in channels if normalize(ch.get("name")) == key]
    regional_match = False
    if not exact:
        neutral = re.sub(r"\s+(?:hd|sd|uhd|4k)$", "", key)
        if neutral != key:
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

    if not exact:
        canonical = REGIONAL_GUIDE_IDS.get(re.sub(r"\s+(?:hd|sd|uhd|4k)$", "", key))
        if canonical:
            exact = [ch for ch in channels if identity(ch) == ("de", canonical)]
            regional_match = bool(exact)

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
    if len(matches) != 1:
        return None
    result = next(iter(matches.values()))
    if regional_match:
        # General broadcaster schedule may differ during local windows.
        result["guide_match"] = "regional_catalogue"
    return result



class CurrentProgrammeReader:
    def __init__(self, hass):
        self.hass = hass
        self.key = None
        self.checked = None
        self.result = None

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
            if (self.result is not None and tick - self.checked < 300
                    and datetime.fromisoformat(self.result["programme_start"]) <= now
                    < datetime.fromisoformat(self.result["programme_end"])):
                return self.result
        self.key, self.checked, self.result = key, tick, None
        try:
            async with asyncio.timeout(8):
                payload = await self.hass.services.async_call(
                    "tv_guide", "get_guide", {"at": now.isoformat()},
                    blocking=True, return_response=True)
            self.result = select_programme(payload or {}, name, now)
        except (HomeAssistantError, TimeoutError, ValueError, RuntimeError, TypeError):
            return None
        return self.result
