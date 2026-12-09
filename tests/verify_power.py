"""Exercise the actual playback reader and switch using recorded-format samples."""
import asyncio
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock

pkg = types.ModuleType("fcm_power_test")
pkg.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components/firetv_channel_manager")]
sys.modules[pkg.__name__] = pkg

def module(name, **values):
    mod = types.ModuleType(name)
    mod.__dict__.update(values)
    sys.modules[name] = mod
    return mod

class SwitchEntity:
    async def async_added_to_hass(self): pass
    async def async_will_remove_from_hass(self): pass
    def async_write_ha_state(self): self.writes = getattr(self, "writes", 0) + 1

module("homeassistant")
module("homeassistant.components")
module("homeassistant.components.switch", SwitchEntity=SwitchEntity)
module("homeassistant.exceptions", HomeAssistantError=RuntimeError)
module("homeassistant.helpers")
module("homeassistant.helpers.entity", DeviceInfo=lambda **kw: kw)
module("homeassistant.helpers.event", async_track_state_change_event=lambda *a: None)
module("homeassistant.core", callback=lambda f: f)
from fcm_power_test.playback import PlaybackReader, observed_power, publish_power
from fcm_power_test.switch import TelevisionSwitch

def sample(power):
    return ("FCM_POWER\n" + power + "\nFCM_ACTIVITY\nlauncher\n"
            "FCM_TUNER\nFCM_MEDIA\nFCM_TUNE_EVENTS\nFCM_END")

async def main():
    entry = types.SimpleNamespace(entry_id="test")
    manager = types.SimpleNamespace(transport=object(), lock=asyncio.Lock(),
        command=AsyncMock(), store=types.SimpleNamespace(async_load=AsyncMock(return_value={}),
        async_save=AsyncMock()), power_state=AsyncMock(return_value="on"), set_power=AsyncMock())
    reader = PlaybackReader(manager)
    manager.command.return_value = sample("  mWakefulness=Asleep")
    await reader.read()
    switch = TelevisionSwitch(entry, manager)
    await switch.async_added_to_hass()
    assert switch._attr_is_on is False
    assert switch._attr_available
    manager.power_state.assert_not_awaited()
    manager.command.return_value = sample("  mWakefulness=Awake")
    report = await reader.read()
    assert report["status"] == "not_live_tv"
    assert switch._attr_is_on is True
    assert manager.command.await_count == 2
    writes = switch.writes
    await reader.read()
    assert switch.writes == writes
    manager.command.return_value = sample("mWakefulness=Awake\nmWakefulness=Asleep")
    await reader.read()
    assert switch._attr_is_on is True and switch.writes == writes
    async with manager.lock:
        assert (await reader.read())["status"] == "busy"
    assert switch._attr_is_on is True
    manager.command.return_value = sample("mWakefulness=Dozing")
    await reader.read()
    assert switch._attr_is_on is False
    await switch.async_turn_on()
    assert switch._attr_is_on is True
    manager.set_power.assert_awaited_once_with("on")
    await switch.async_will_remove_from_hass()
    publish_power(manager, "off")
    assert switch._attr_is_on is True
    # Switch can also register before any sensor sample.
    del manager.observed_power
    second = TelevisionSwitch(entry, manager)
    await second.async_added_to_hass()
    assert second._attr_available and second._attr_is_on is None
    manager.command.return_value = sample("mWakefulness=Awake")
    await reader.read()
    assert second._attr_is_on is True
    assert observed_power("mWakefulness=Dreaming") == "on"
    assert observed_power("") is None
    print("Confirmed power propagation, both setup orders, standby, non-live TV, busy and ambiguous samples; no additional ADB read.")

asyncio.run(main())
