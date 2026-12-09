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
from fcm_power_test.controls import press_remote_key
from fcm_power_test.operations import control_access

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
    # Explicit power must always use the known stable WOL/ADB path.
    manager.set_remote_power = AsyncMock(side_effect=AssertionError("HTTP power route used"))
    manager.power_state.return_value = "off"
    await switch.async_turn_off()
    assert switch._attr_is_on is False
    manager.set_power.assert_awaited_with("off")
    manager.power_state.return_value = "on"
    await switch.async_turn_on()
    assert switch._attr_is_on is True
    manager.set_power.assert_awaited_with("on")
    manager.set_remote_power.assert_not_awaited()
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

async def verify_lock_contention():
    # Actual PlaybackReader and remote-control code. ADB responses are fixtures.
    entered, finish = asyncio.Event(), asyncio.Event()
    calls = []
    async def command(cmd):
        calls.append(cmd)
        if cmd.startswith("echo FCM_POWER"):
            entered.set()
            await finish.wait()
            return sample("mWakefulness=Awake")
        assert cmd == "input keyevent 166 && echo SENT"
        return "SENT"
    manager = types.SimpleNamespace(transport=object(), lock=asyncio.Lock(),
        command=command, power_state=AsyncMock(return_value="on"),
        store=types.SimpleNamespace(async_load=AsyncMock(return_value={})))
    reader = PlaybackReader(manager)
    read_task = asyncio.create_task(reader.read())
    await entered.wait()
    assert manager.playback_reading and manager.lock.locked()
    remote = asyncio.create_task(press_remote_key(manager, "channel_up"))
    await asyncio.sleep(0)
    assert not remote.done() and len(calls) == 1
    finish.set()
    await read_task
    await remote
    assert len(calls) == 2 and not manager.lock.locked() and not manager.playback_reading
    # A real maintenance lock is still protected.
    async with manager.lock:
        try: await press_remote_key(manager, "channel_up")
        except RuntimeError: pass
        else: raise AssertionError("maintenance lock ignored")
    # Failure and cancellation must clear the read-owner flag.
    entered.clear()
    finish.clear()
    read_task = asyncio.create_task(reader.read())
    await entered.wait()
    read_task.cancel()
    try: await read_task
    except asyncio.CancelledError: pass
    assert not manager.lock.locked() and not manager.playback_reading
    async with control_access(manager):
        assert manager.lock.locked()
    print("Remote key waits for actual reader, executes once; maintenance remains protected; cancelled read releases lock.")

asyncio.run(main())
asyncio.run(verify_lock_contention())
