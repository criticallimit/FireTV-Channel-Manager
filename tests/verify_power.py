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
class RestoreEntity:
    async def async_get_last_state(self):
        return getattr(self, "restored_state", None)
module("homeassistant.helpers.restore_state", RestoreEntity=RestoreEntity)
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
    assert switch._attr_is_on is True and not switch._attr_assumed_state
    assert switch.extra_state_attributes["power_confirmed"] is False
    assert switch.writes == writes + 1
    async with manager.lock:
        assert (await reader.read())["status"] == "busy"
    assert switch._attr_is_on is True
    manager.command.return_value = sample("mWakefulness=Dozing")
    await reader.read()
    assert switch._attr_is_on is False
    refreshes = []
    def refresh():
        assert not manager.lock.locked()
        refreshes.append("refresh")
    manager.power_refresh = refresh
    await switch.async_turn_on()
    assert refreshes == ["refresh"]
    assert switch._attr_is_on is True
    manager.set_power.assert_awaited_once_with("on")
    manager.power_state.assert_not_awaited()
    assert switch.extra_state_attributes["power_confirmed"] is True
    await switch.async_will_remove_from_hass()
    publish_power(manager, "off")
    assert switch._attr_is_on is True
    # Switch can also register before any sensor sample.
    del manager.observed_power
    second = TelevisionSwitch(entry, manager)
    await second.async_added_to_hass()
    assert second._attr_available and second._attr_is_on is None and not second._attr_assumed_state
    assert second.extra_state_attributes["power_confirmed"] is False
    restored = TelevisionSwitch(entry, manager)
    restored.restored_state = types.SimpleNamespace(state="off")
    await restored.async_added_to_hass()
    assert restored._attr_available and restored._attr_is_on is False and not restored._attr_assumed_state
    assert restored.extra_state_attributes["power_confirmed"] is False
    await restored.async_will_remove_from_hass()
    manager.power_observed = second._apply_power
    manager.command.return_value = sample("mWakefulness=Awake")
    await reader.read()
    assert second._attr_is_on is True and not second._attr_assumed_state
    assert second.extra_state_attributes["power_confirmed"] is True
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

async def verify_direct_wake_order():
    # Compile actual manager methods in isolation, no TV or HA runtime needed.
    import ast
    source = (Path(__file__).resolve().parents[1] / "custom_components/firetv_channel_manager/button.py").read_text()
    tree = ast.parse(source)
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Manager")
    cls.body = [node for node in cls.body if isinstance(node, ast.AsyncFunctionDef) and node.name in ("set_power", "set_remote_power")]
    scope = {"HomeAssistantError": RuntimeError, "wake_via_dial": AsyncMock(return_value=False)}
    exec(compile(ast.Module(body=[cls], type_ignores=[]), "<wake-order-test>", "exec"), scope)
    manager = scope["Manager"]()
    calls = []
    async def wake():
        calls.append("wake")
    async def confirm(expected, **kwargs):
        calls.append("confirm")
        assert expected == "on"
    manager.transport = types.SimpleNamespace(wake=wake)
    manager.power_state = AsyncMock(side_effect=AssertionError("ADB read before WOL"))
    manager.wait_power = confirm
    manager.cancel = False
    manager.entry_id = "test"
    manager.hass = types.SimpleNamespace(config_entries=types.SimpleNamespace(async_get_entry=lambda _: None))
    await manager.set_remote_power("on")
    assert calls == ["wake", "confirm"]
    manager.power_state.assert_not_awaited()
    scope["wake_via_dial"].assert_not_awaited()
    print("Explicit power-on dispatches WOL before any ADB status read.")

async def verify_duplicate_power_requests():
    entry = types.SimpleNamespace(entry_id="power")
    entered, finish = asyncio.Event(), asyncio.Event()
    calls = []
    async def set_power(expected):
        calls.append(expected)
        entered.set()
        await finish.wait()
    manager = types.SimpleNamespace(transport=object(), lock=asyncio.Lock(),
        set_power=set_power, power_state=AsyncMock(side_effect=AssertionError("redundant ADB read")))
    switch = TelevisionSwitch(entry, manager)
    switch.restored_state = types.SimpleNamespace(state="off")
    await switch.async_added_to_hass()
    first = asyncio.create_task(switch.async_turn_on())
    await entered.wait()
    duplicate = asyncio.create_task(switch.async_turn_on())
    await asyncio.sleep(0)
    assert not duplicate.done() and calls == ["on"]
    finish.set()
    await asyncio.gather(first, duplicate)
    assert calls == ["on"] and switch._attr_is_on is True
    assert switch.extra_state_attributes["power_confirmed"] and not manager.lock.locked()
    manager.power_state.assert_not_awaited()
    # Do not bypass sender-list maintenance.
    async with manager.lock:
        try: await switch.async_turn_off()
        except RuntimeError as exc: assert "TV-Vorgang" in str(exc)
        else: raise AssertionError("maintenance lock ignored")
    assert calls == ["on"]
    # A failed command preserves the last observed state and marks it stale.
    async def fail(expected):
        raise RuntimeError("unconfirmed")
    manager.set_power = fail
    try: await switch.async_turn_off()
    except RuntimeError: pass
    else: raise AssertionError("failed command falsely acknowledged")
    assert switch._attr_is_on is True and not switch._attr_assumed_state
    assert not switch.extra_state_attributes["power_confirmed"]
    assert not manager.lock.locked() and switch._power_task is None
    print("Duplicate power commands joined, confirmed toggle updated without extra ADB read, maintenance protected.")

async def verify_filtered_power():
    import ast
    import re
    from fcm_power_test.traffic import category
    source = (Path(__file__).resolve().parents[1] / "custom_components/firetv_channel_manager/button.py").read_text()
    cls = next(node for node in ast.parse(source).body
               if isinstance(node, ast.ClassDef) and node.name == "Manager")
    cls.body = [node for node in cls.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "power_state"]
    scope = {"re": re}
    exec(compile(ast.Module(body=[cls], type_ignores=[]), "<power-filter-test>", "exec"), scope)
    manager = scope["Manager"]()
    manager.transport = object()
    manager.command = AsyncMock()
    for raw, expected in (("  mWakefulness=Awake\n", "on"),
                          ("  mWakefulness=Dreaming\n", "on"),
                          ("  mWakefulness=Asleep\n", "off"),
                          ("  mWakefulness=Dozing\n", "off"), ("", "unknown")):
        manager.command.return_value = raw
        assert await manager.power_state() == expected
        command = manager.command.await_args.args[0]
        assert command == "dumpsys power | grep -E 'mWakefulness=' | head -n 4"
        assert category(command) == "power_status"
    manager.command.side_effect = OSError("offline")
    assert await manager.power_state() == "unknown"
    manager.transport = None
    manager.command.side_effect = None
    manager.command.return_value = "  mWakefulness=Awake\n"
    assert await manager.power_state() == "on"
    manager.command.assert_awaited_with("dumpsys power")
    print("Filtered direct power query preserves wakefulness mapping; legacy query unchanged.")

asyncio.run(verify_filtered_power())
asyncio.run(verify_duplicate_power_requests())
asyncio.run(verify_direct_wake_order())
asyncio.run(main())
asyncio.run(verify_lock_contention())
