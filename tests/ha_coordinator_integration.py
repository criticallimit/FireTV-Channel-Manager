"""Exercise the actual HA refresh lock; only the external TV is simulated."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant.core import SupportsResponse
from pytest_homeassistant.common import MockConfigEntry

from custom_components.firetv_channel_manager.sensor import PlaybackCoordinator


async def test_slow_guide_cannot_block_actual_coordinator(hass):
    entry = MockConfigEntry(domain="firetv_channel_manager", data={})
    entry.add_to_hass(hass)
    manager = SimpleNamespace(transport=None)
    coordinator = PlaybackCoordinator(hass, entry, manager)
    coordinator._metadata_ready = True
    reports = [
        {"status": "live_tv", "name": "ZDF HD", "number": 2, "reception": "satellite"},
        {"status": "live_tv", "name": "VOX HD", "number": 9, "reception": "satellite"},
    ]
    coordinator.reader.read = AsyncMock(side_effect=reports)
    entered, release = asyncio.Event(), asyncio.Event()
    calls, published = [], []
    now = datetime.now(timezone.utc)
    payload = {"country": "de", "channels": [
        {"id": name, "name": name, "programs": [
            {"title": name, "start": (now - timedelta(hours=1)).isoformat(),
             "end": (now + timedelta(hours=1)).isoformat()}
        ]} for name in ("ZDF HD", "VOX HD")
    ]}

    async def guide(call):
        calls.append(call.data)
        if len(calls) == 1:
            entered.set()
            await release.wait()
        return payload

    hass.services.async_register("tv_guide", "get_guide", guide, supports_response=SupportsResponse.ONLY)
    unsubscribe = coordinator.async_add_listener(lambda: published.append(dict(coordinator.data or {})))
    try:
        # Use the actual public coordinator API, including its refresh lock.
        await asyncio.wait_for(coordinator.async_refresh(), 2)
        await asyncio.wait_for(entered.wait(), 2)
        assert not release.is_set()
        await asyncio.wait_for(coordinator.async_refresh(), 2)
        assert coordinator.data["name"] == "VOX HD"
        assert coordinator.data["programme"] is None
        assert coordinator.reader.read.await_count == 2
        release.set()
        await asyncio.wait_for(coordinator._programme_task, 3)
        assert coordinator.data["programme"]["title"] == "VOX HD"
        assert len(calls) == 2
        assert all(not r.get("programme") or r["programme"]["title"] == r["name"] for r in published)
        print("Two actual HA refreshes completed while the first EPG response was blocked.")
    finally:
        release.set()
        task = coordinator._programme_task
        coordinator.close_control_refresh()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        unsubscribe()
        await coordinator.async_shutdown()
        hass.services.async_remove("tv_guide", "get_guide")
