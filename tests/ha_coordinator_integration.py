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


async def test_live_snapshot_failure_uses_normal_interval_then_offline_backoff(hass):
    from homeassistant.exceptions import HomeAssistantError
    entry = MockConfigEntry(domain="firetv_channel_manager", data={})
    entry.add_to_hass(hass)
    manager = SimpleNamespace(transport=None)
    coordinator = PlaybackCoordinator(hass, entry, manager)
    initial = {"status": "live_tv", "name": "ZDF HD", "number": 2, "reception": "satellite"}
    new = {"status": "live_tv", "name": "VOX HD", "number": 9, "reception": "satellite"}
    coordinator.reader.read = AsyncMock(side_effect=[
        initial, HomeAssistantError("incomplete snapshot"), new,
        HomeAssistantError("offline"), HomeAssistantError("still offline")])
    unsubscribe = coordinator.async_add_listener(lambda: None)
    try:
        await coordinator.async_refresh()
        assert coordinator.data["name"] == "ZDF HD"
        await coordinator.async_refresh()
        assert not coordinator.last_update_success
        assert coordinator.update_interval == timedelta(seconds=15)
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert coordinator.data["name"] == "VOX HD"
        await coordinator.async_refresh()
        assert coordinator.update_interval == timedelta(seconds=15)
        await coordinator.async_refresh()
        assert coordinator.update_interval == timedelta(seconds=60)
        assert coordinator.reader.read.await_count == 5
    finally:
        task = coordinator._programme_task
        coordinator.close_control_refresh()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        unsubscribe()
        await coordinator.async_shutdown()
