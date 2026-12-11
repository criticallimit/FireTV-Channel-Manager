"""Exercise Beta 42's actual coordinator on real Home Assistant Core.

Only the television is simulated. No live TV, no release, no user credentials.
Run with HA Core 2026.12.0 and the integration's existing dependencies.
"""
import asyncio
import importlib.util
import os
import sys
import types
import unittest
from time import monotonic
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
from unittest.mock import AsyncMock, patch

# Import the existing fake TV before real HA. Its original standalone tests
# install two stub modules; discard them before importing the real HA package.
from event_end_to_end import Television, verified_data
from event_policy_lab import EPOCH, lifecycle, native
for name in ("homeassistant.exceptions", "homeassistant"):
    sys.modules.pop(name, None)

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

pkg = types.ModuleType("fcm_ha_core")
package_dir = Path(os.environ.get("FCM_PACKAGE_DIR") or
                   Path(__file__).resolve().parents[1] / "custom_components/firetv_channel_manager").resolve()
assert (package_dir / "manifest.json").is_file(), package_dir
pkg.__path__ = [str(package_dir)]
print("Testing integration from", package_dir, flush=True)
sys.modules[pkg.__name__] = pkg
from fcm_ha_core.sensor import PlaybackCoordinator
from fcm_ha_core.transport import DirectADB
from fcm_ha_core.event_stream import COMMAND
from fcm_ha_core.operations import run_operation


class SimulatedTV(Television):
    def snapshot(self):
        # The real beta 42 shell probe returns the device clock in non-live
        # mode too; align the old standalone fixture with that actual output.
        raw = super().snapshot()
        if self.power == "Awake" and not self.live:
            raw = raw.replace(b"FCM_MEDIA\n\n", f"FCM_MEDIA\n{EPOCH+self.t}\n".encode())
        return raw


async def eventually(predicate, timeout=5):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(.02)


@asynccontextmanager
async def session(*, standby=False, epg_boundary=None):
    with TemporaryDirectory() as directory:
        hass = HomeAssistant(directory)
        entry = ConfigEntry(
            data={}, discovery_keys=MappingProxyType({}), domain="firetv_channel_manager",
            minor_version=1, options={}, source="user", state=ConfigEntryState.LOADED,
            subentries_data=None, title="Simulated Fire TV", unique_id="test", version=1,
        )
        tv = SimulatedTV()
        tv.power = "Asleep" if standby else "Awake"
        tv.stream_command = COMMAND
        tv.stream_marker = f"FCM_STREAM_START:{EPOCH}\n".encode()
        server = await asyncio.start_server(tv.run, "127.0.0.1", 0)
        transport = DirectADB(hass, "192.168.1.20")
        transport.host = "127.0.0.1"
        transport.signer = object()
        state = verified_data()
        calls = []
        async def load():
            return dict(state)
        async def save(data):
            state.clear()
            state.update(data)
        async def guide(call):
            calls.append(call.data["at"])
            now = datetime.fromisoformat(call.data["at"])
            if epg_boundary is None:
                programmes = [{"title":"Test Sendung","start":(now-timedelta(hours=1)).isoformat(),
                               "end":(now+timedelta(hours=1)).isoformat()}]
            else:
                programmes = [
                    {"title":"Erste Sendung","start":(epg_boundary-timedelta(hours=1)).isoformat(),
                     "end":epg_boundary.isoformat()},
                    {"title":"Zweite Sendung","start":epg_boundary.isoformat(),
                     "end":(epg_boundary+timedelta(hours=1)).isoformat()},
                ]
            return {"channels":[{"id":"vox","name":"VOX","programs":programmes}]}
        hass.services.async_register("tv_guide", "get_guide", guide,
                                     supports_response=SupportsResponse.ONLY)
        manager = types.SimpleNamespace(lock=asyncio.Lock(), transport=transport,
            command=transport.command, store=types.SimpleNamespace(async_load=load, async_save=save))
        coordinator = PlaybackCoordinator(hass, entry, manager)
        assert isinstance(coordinator, DataUpdateCoordinator)
        changes = []
        unsubscribe = coordinator.async_add_listener(lambda: changes.append(dict(coordinator.data or {})))
        with patch("fcm_ha_core.transport.ADB_PORT",server.sockets[0].getsockname()[1]):
            try:
                await coordinator.async_refresh()
                yield hass, entry, tv, transport, coordinator, changes, calls
            finally:
                unsubscribe()
                coordinator.close_events()
                await asyncio.wait_for(transport.close(), 5)
                await asyncio.wait_for(entry._async_process_on_unload(hass), 12)
                server.close()
                await server.wait_closed()
                assert not tv.errors, tv.errors


class CoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_reconfigure_preserves_options_contract(self):
        from fcm_ha_core.config_flow import ConfigFlow
        from inspect import signature
        from unittest.mock import Mock
        with TemporaryDirectory() as directory:
            hass = HomeAssistant(directory)
            flow = ConfigFlow()
            flow.hass = hass
            flow.context = {"source": "reconfigure"}
            flow.flow_id = "reconfigure-test"
            host = "192.168.1.20"
            info = {"host": host, "mac": "02:11:22:33:44:55"}
            pairing = {"host": host, "fingerprint": "a"*64, "token": "fixture"}
            entry = ConfigEntry(
                data=info, discovery_keys=MappingProxyType({}), domain="firetv_channel_manager",
                minor_version=1, options={"existing": True, "turnstile_pairing": pairing},
                source="user", state=ConfigEntryState.LOADED, subentries_data=None,
                title="Simulated Fire TV", unique_id="test", version=1)
            flow._pending_entry = entry
            flow._pending_info = dict(info)
            # Verify against the actual Core method signature before intercepting reload.
            signature(flow.async_update_reload_and_abort).bind(
                entry, data=info, options=dict(entry.options))
            with patch.object(flow, "async_update_reload_and_abort", new_callable=Mock) as update:
                await flow.async_step_pairing({"pair": False})
                update.assert_called_once_with(entry, data=info, options=dict(entry.options))
                update.reset_mock()
                new_pairing = {**pairing, "token": "replacement"}
                flow._fingerprint = pairing["fingerprint"]
                with patch("fcm_ha_core.config_flow.finish_pairing", new_callable=AsyncMock) as finish:
                    finish.return_value = new_pairing
                    await flow.async_step_pairing_pin({"pin": "0123"})
                update.assert_called_once_with(entry, data=info,
                    options={"existing": True, "turnstile_pairing": new_pairing})
                self.assertEqual(entry.options["turnstile_pairing"], pairing)

    async def test_real_config_flow_pairing_contract(self):
        from fcm_ha_core.config_flow import ConfigFlow
        from homeassistant.data_entry_flow import FlowResultType
        with TemporaryDirectory() as directory:
            hass = HomeAssistant(directory)
            flow = ConfigFlow()
            flow.hass = hass
            flow.context = {"source": "user"}
            flow.flow_id = "pairing-test"
            info = {"host": "192.168.1.20", "mac": "02:11:22:33:44:55"}
            pairing = {"host": info["host"], "fingerprint": "a"*64, "token": "fixture"}
            flow._pending_info = info
            flow._pending_entry = None
            with patch("fcm_ha_core.config_flow.start_pairing", new_callable=AsyncMock) as start, patch("fcm_ha_core.config_flow.finish_pairing", new_callable=AsyncMock) as finish:
                start.return_value = pairing["fingerprint"]
                finish.return_value = pairing
                form = await flow.async_step_pairing()
                self.assertEqual(form["type"], FlowResultType.FORM)
                self.assertEqual(form["step_id"], "pairing")
                form = await flow.async_step_pairing({"pair": True})
                self.assertEqual(form["step_id"], "pairing_pin")
                result = await flow.async_step_pairing_pin({"pin": "0123"})
                self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
                self.assertEqual(result["data"], info)
                self.assertEqual(result["options"], {"turnstile_pairing": pairing})
                finish.assert_awaited_once_with(hass, info["host"], "a"*64, "0123")

    async def test_sync_and_restore_isolate_maintenance_and_resume_events(self):
        async with session() as (hass, entry, tv, transport, c, changes, calls):
            await eventually(lambda: c.event_policy.ready and c.event_refresh.task is not None
                             and c.event_refresh.task.done())
            manager = c.manager
            initial_failures = transport.event_failures
            manager.notify = lambda message: None
            invocations = []
            async def sync(*, original):
                invocations.append(original)
                self.assertTrue(manager.lock.locked())
                self.assertTrue(transport.maintenance_active)
                self.assertIsNone(transport.event_stream)
                self.assertFalse(transport.event_capable)
                before = tv.snapshots
                # These are actual ADB commands on the simulated TV.
                for _ in range(3):
                    self.assertEqual(await manager.command("input keyevent 166 && echo SENT"), "SENT\n")
                    self.assertFalse(transport.event_capable)
                await asyncio.sleep(.25)
                self.assertEqual(tv.snapshots, before)
                self.assertFalse(c.event_policy.ready)
                self.assertIsNone(transport.event_stream)
            manager.synchronize = sync
            for operation in ("transfer", "transfer"):
                previous_stream = transport.event_stream
                await run_operation(manager, operation)
                self.assertTrue(previous_stream.task.done())
                self.assertFalse(transport.maintenance_active)
                await eventually(lambda: c.event_policy.ready and c.event_refresh.task is not None
                                 and c.event_refresh.task.done())
                self.assertTrue(transport.event_capable)
                self.assertIsNot(transport.event_stream, previous_stream)
            self.assertEqual(invocations, [False, False])
            self.assertEqual(tv.keys, 6)
            self.assertEqual(transport.event_failures, initial_failures)

    async def test_failed_maintenance_does_not_repeat_and_restores_events(self):
        async with session() as (hass, entry, tv, transport, c, changes, calls):
            await eventually(lambda: c.event_policy.ready and c.event_refresh.task is not None
                             and c.event_refresh.task.done())
            manager = c.manager
            messages = []
            manager.notify = messages.append
            async def sync(*, original):
                self.assertTrue(transport.maintenance_active)
                tv.disconnect_on_key = True
                await manager.command("input keyevent 166 && echo SENT")
            manager.synchronize = sync
            from homeassistant.exceptions import HomeAssistantError
            start = monotonic()
            with self.assertRaisesRegex(HomeAssistantError, "ConnectionError"):
                await run_operation(manager, "transfer")
            self.assertLess(monotonic() - start, 2, "EOF must not block the HA loop")
            self.assertEqual(tv.keys, 1)
            self.assertFalse(transport.maintenance_active)
            self.assertTrue(any("Synchronisierung gestoppt" in message for message in messages))
            tv.disconnect_on_key = False
            await eventually(lambda: c.event_policy.ready and c.event_refresh.task is not None
                             and c.event_refresh.task.done())
            self.assertEqual(tv.keys, 1)
            self.assertTrue(transport.event_capable)


    async def test_maintenance_tcp_timeout_recovers_without_replaying(self):
        # Actual adb-shell TcpTimeoutException, from a peer which ACKs OPEN
        # but never sends its shell result. Keep the production five-second
        # transport timeout instead of injecting an exception.
        async with session() as (hass, entry, tv, transport, c, changes, calls):
            await eventually(lambda: c.event_policy.ready and c.event_refresh.task is not None
                             and c.event_refresh.task.done())
            manager = c.manager
            messages = []
            manager.notify = messages.append
            async def sync(*, original):
                self.assertTrue(transport.maintenance_active)
                self.assertFalse(transport.event_capable)
                self.assertIsNone(transport.event_stream)
                tv.stall_on_key = True
                await manager.command("input keyevent 166 && echo SENT")
            manager.synchronize = sync
            from homeassistant.exceptions import HomeAssistantError
            start = monotonic()
            with self.assertRaisesRegex(HomeAssistantError, "TcpTimeoutException"):
                await run_operation(manager, "transfer")
            elapsed = monotonic() - start
            self.assertGreaterEqual(elapsed, 4.5)
            self.assertLess(elapsed, 9)
            self.assertEqual(tv.keys, 1)
            self.assertFalse(transport.maintenance_active)
            self.assertTrue(any("TcpTimeoutException" in message for message in messages))
            self.assertEqual(transport.traffic.snapshot()["error_types_by_stage"]["shell"].get(
                "TcpTimeoutException"), 1)
            tv.stall_on_key = False
            await eventually(lambda: c.event_policy.ready and c.event_refresh.task is not None
                             and c.event_refresh.task.done())
            self.assertEqual(tv.keys, 1)
            self.assertTrue(transport.event_capable)


    async def test_inventory_timeout_restores_event_stream_without_replay(self):
        from fcm_ha_core.inventory import inspect_channel_overview
        from homeassistant.exceptions import HomeAssistantError
        async with session() as (hass, entry, tv, transport, c, changes, calls):
            await eventually(lambda: c.event_policy.ready and c.event_refresh.task is not None
                             and c.event_refresh.task.done())
            manager = c.manager
            async def read(m):
                self.assertTrue(m.lock.locked())
                self.assertTrue(transport.maintenance_active)
                self.assertIsNone(transport.event_stream)
                self.assertFalse(transport.event_capable)
                tv.stall_on_key = True
                await m.command("input keyevent 166 && echo SENT")
            with patch("fcm_ha_core.inventory.read_broadcast_overview", side_effect=read) as probe:
                with self.assertRaisesRegex(HomeAssistantError, "TcpTimeoutException"):
                    await inspect_channel_overview(manager)
                self.assertEqual(probe.await_count, 1)
            self.assertEqual(tv.keys, 1)
            self.assertFalse(transport.maintenance_active)
            self.assertFalse(manager.lock.locked())
            tv.stall_on_key = False
            await eventually(lambda: c.event_policy.ready and c.event_refresh.task is not None
                             and c.event_refresh.task.done())
            self.assertTrue(transport.event_capable)
            self.assertEqual(tv.keys, 1)

    async def test_real_service_registry_keeps_maintenance_without_retired_diagnostics(self):
        # Load the actual package entry point from the same directory as the
        # Core-tested coordinator (including when testing the release ZIP).
        spec = importlib.util.spec_from_file_location(
            "fcm_core_services", package_dir / "__init__.py",
            submodule_search_locations=[str(package_dir)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        import yaml
        declared = yaml.safe_load((package_dir / "services.yaml").read_text())
        expected = {"tune_channel", "inspect_channel_overview", "cancel_sync",
                    "inspect_playback", "usb_status", "usb_create", "wake_packet", "inspect_traffic", "operation_status", "synchronize"}
        self.assertEqual(set(declared), expected)
        async with session(standby=True) as (hass, entry, tv, transport, c, changes, calls):
            hass.data[module.DOMAIN] = {entry.entry_id: c.manager}
            module._register_tune_service(hass)
            self.assertEqual(set(hass.services.async_services()[module.DOMAIN]), expected)
            before = tv.snapshots
            result = await hass.services.async_call(module.DOMAIN, "inspect_traffic", {},
                                                    blocking=True, return_response=True)
            self.assertIn("coordinator", result)
            self.assertEqual(tv.snapshots, before)
            self.assertFalse(hass.services.has_service(module.DOMAIN, "inspect_tuner_log"))
            self.assertFalse(hass.services.has_service(module.DOMAIN, "inspect_event_stream"))
            self.assertFalse((package_dir / "tuner_diagnostics.py").exists())
            self.assertFalse((package_dir / "stream_diagnostics.py").exists())
            hass.config_entries = types.SimpleNamespace(async_unload_platforms=AsyncMock(return_value=True))
            self.assertTrue(await module.async_unload_entry(hass, entry))
            for service in expected:
                self.assertFalse(hass.services.has_service(module.DOMAIN, service))
            self.assertIsNone(transport.device)

    async def test_real_coordinator_events_epg_and_cleanup(self):
        async with session() as (hass, entry, tv, transport, c, changes, calls):
            self.assertEqual(c.data.get("number"), 2)
            # Must attach after the first snapshot, not wait for the next poll.
            await eventually(lambda: c.event_policy.ready and not c.event_policy.pending)
            await eventually(lambda: c.event_refresh.task is not None and c.event_refresh.task.done())
            self.assertEqual(tv.snapshots, 2)
            await tv.tune(2,"VOX HD")
            await eventually(lambda: c.data.get("number") == 8)
            await eventually(lambda: c.programme_schedule.current() is not None)
            self.assertEqual(c.data["name"],"VOX HD")
            self.assertEqual(c.programme_schedule.current()["title"],"Test Sendung")
            self.assertTrue(any(x.get("number") == 8 for x in changes))
            before = len(calls)
            await c.async_refresh()
            self.assertEqual(len(calls),before)
            self.assertEqual(tv.connections,1)
            tv.t = 3
            tv.power = "Asleep"
            await tv.event((lifecycle(3,"power_screen_state","0")+"\n").encode())
            await eventually(lambda: c.data.get("status") == "off")
            self.assertEqual(c.update_interval.total_seconds(),60)
            self.assertIsNone(c.programme_schedule.current())
            self.assertIsNone(c.programme_schedule.next_at)
            stream = transport.event_stream
        self.assertTrue(stream.task.done())
        self.assertIsNone(transport.device)
        self.assertTrue(c.event_refresh.closed)

    async def test_startup_off_and_remote_wake_with_fallback(self):
        async with session(standby=True) as (hass, entry, tv, transport, c, changes, calls):
            self.assertEqual(c.data["status"],"off")
            self.assertEqual(c.update_interval.total_seconds(),60)
            self.assertIsNone(transport.event_stream)
            self.assertEqual(calls,[])
            tv.power = "Awake"
            tv.t = 40
            tv.history.append(native(5,"VOX HD"))
            # Explicitly simulate the next scheduled fallback read.
            await c.async_refresh()
            self.assertEqual(c.data["number"],8)
            self.assertEqual(c.update_interval.total_seconds(),15)
            await eventually(lambda: c.event_policy.ready)
            self.assertEqual(tv.connections,1)

    async def test_real_coordinator_slow_interval_requires_all_lifecycle_evidence(self):
        async with session() as (hass, entry, tv, transport, c, changes, calls):
            await eventually(lambda: c.event_policy.ready and c.event_refresh.task is not None
                             and c.event_refresh.task.done())
            for t, name, slot in ((1,"RTL HD",3),(2,"VOX HD",8)):
                await tv.tune(t,name)
                await eventually(lambda: c.data.get("number") == slot)
            self.assertEqual(c.update_interval.total_seconds(),15)
            tv.t = 3
            tv.live = False
            await tv.event((lifecycle(3,"wm_pause_activity","com.amazon.tv.livetv")+"\n").encode())
            await eventually(lambda: c.data.get("status") == "not_live_tv")
            tv.t = 4
            tv.live = True
            tv.history.append(native(4,"arte HD"))
            await tv.event((lifecycle(4,"wm_resume_activity","com.amazon.tv.livetv")+"\n"+tv.history[-1]+"\n").encode())
            await eventually(lambda: c.data.get("number") == 9)
            tv.t = 5
            tv.power = "Asleep"
            await tv.event((lifecycle(5,"power_screen_state","0")+"\n").encode())
            await eventually(lambda: c.data.get("status") == "off")
            self.assertEqual(c.update_interval.total_seconds(),60)
            tv.t = 6
            tv.power = "Awake"
            tv.history.append(native(6,"VOX HD"))
            await tv.event((lifecycle(6,"power_screen_state","1")+"\n"+tv.history[-1]+"\n").encode())
            await eventually(lambda: c.data.get("number") == 8)
            self.assertEqual(c.update_interval.total_seconds(),120)
            await tv.tune(7,"RTL HD",deliver=False)
            await c.async_refresh()
            self.assertEqual(c.data.get("number"),3)
            self.assertEqual(c.update_interval.total_seconds(),15)

    async def test_real_scheduled_standby_poll_detects_remote_wake(self):
        # Accelerate only the policy constant, not Home Assistant's scheduling
        # implementation. No manual refresh after the simulated remote wake.
        with patch("fcm_ha_core.event_policy.STANDBY_FALLBACK", 1):
            async with session(standby=True) as (hass, entry, tv, transport, c, changes, calls):
                self.assertEqual(c.data["status"],"off")
                self.assertEqual(c.update_interval.total_seconds(),1)
                self.assertEqual(tv.snapshots,1)
                tv.power = "Awake"
                tv.t = 40
                tv.history.append(native(5,"VOX HD"))
                await eventually(lambda: c.data.get("number") == 8)
                await eventually(lambda: c.event_policy.ready)
                self.assertEqual(c.update_interval.total_seconds(),15)
                self.assertGreaterEqual(tv.snapshots,2)

    async def test_compact_standby_preserves_sixty_second_safety_and_full_wake(self):
        from fcm_ha_core.playback import STANDBY_COMMAND, incremental_command
        with patch("fcm_ha_core.event_policy.STANDBY_FALLBACK",1):
            async with session(standby=True) as (hass,entry,tv,transport,c,changes,calls):
                before = transport.traffic.snapshot()
                await eventually(lambda: tv.snapshots >= 2)
                await eventually(lambda: c.snapshot_off >= 2)
                after = transport.traffic.snapshot()
                self.assertEqual(after["categories"]["power_status"]["shell_calls"] -
                                 before["categories"]["power_status"]["shell_calls"],1)
                self.assertEqual(after["totals"]["command_utf8_bytes"] -
                                 before["totals"]["command_utf8_bytes"],len(STANDBY_COMMAND.encode()))
                self.assertLess(len(STANDBY_COMMAND.encode()),len(incremental_command(EPOCH).encode())/3)
                tv.power = "Awake"
                tv.t = 20
                tv.history.append(native(20,"VOX HD"))
                await eventually(lambda: c.data.get("number") == 8)
                await eventually(lambda: c.event_policy.ready)
                self.assertEqual(c.update_interval.total_seconds(),15)
                self.assertEqual(tv.keys,0)

    async def test_native_wake_bypasses_compact_probe_and_keeps_original_interval(self):
        async with session() as (hass,entry,tv,transport,c,changes,calls):
            await eventually(lambda: c.event_policy.ready and c.event_refresh.task is not None
                             and c.event_refresh.task.done())
            tv.t = 1
            tv.power = "Asleep"
            await tv.event((lifecycle(1,"power_screen_state","0")+"\n").encode())
            await eventually(lambda: c.data.get("status") == "off")
            self.assertEqual(c.update_interval.total_seconds(),60)
            await eventually(lambda: c.event_refresh.task.done())
            before = transport.traffic.snapshot()
            tv.t = 2
            tv.power = "Awake"
            tv.history.append(native(2,"VOX HD"))
            await tv.event((lifecycle(2,"power_screen_state","1")+"\n"+tv.history[-1]+"\n").encode())
            await eventually(lambda: c.data.get("number") == 8)
            await eventually(lambda: c.event_refresh.task.done())
            after = transport.traffic.snapshot()
            self.assertEqual(after["categories"]["power_status"]["shell_calls"],
                             before["categories"]["power_status"]["shell_calls"])
            self.assertEqual(after["totals"]["shell_calls"]-before["totals"]["shell_calls"],1)
            self.assertEqual(c.update_interval.total_seconds(),15)

    async def test_event_and_queued_control_confirmation_share_one_read(self):
        async with session() as (hass,entry,tv,transport,c,changes,calls):
            await eventually(lambda: c.event_policy.ready and c.event_refresh.task is not None
                             and c.event_refresh.task.done())
            before = tv.snapshots
            tv.snapshot_started.clear()
            tv.snapshot_gate = asyncio.Event()
            c.control_followup.request(kind="number",number=8,name="VOX HD")
            await tv.tune(1,"VOX HD")
            await eventually(lambda: tv.snapshot_started.is_set())
            # Event-driven shell read is in flight before the control
            # worker's 0.5s delay elapses. Let the second worker queue.
            await asyncio.sleep(.65)
            self.assertTrue(c.event_control_lock.locked())
            self.assertEqual(tv.snapshots,before+1)
            tv.snapshot_gate.set()
            await eventually(lambda: c.data.get("number")==8)
            await eventually(lambda: c.control_followup.task.done()
                             and c.event_refresh.task.done())
            self.assertEqual(tv.snapshots,before+1)
            self.assertEqual(c.control_followup.reads,0)
            self.assertEqual(c.control_followup.confirmed,1)
            # Later independent native event must still be confirmed.
            tv.snapshot_gate = None
            await tv.tune(2,"RTL HD")
            await eventually(lambda: c.data.get("number")==3)
            self.assertEqual(tv.snapshots,before+2)
            self.assertEqual(tv.keys,0)

    async def test_later_native_event_during_control_read_is_not_discarded(self):
        async with session() as (hass,entry,tv,transport,c,changes,calls):
            await eventually(lambda: c.event_policy.ready and c.event_refresh.task is not None
                             and c.event_refresh.task.done())
            before = tv.snapshots
            tv.snapshot_started.clear()
            tv.snapshot_gate = asyncio.Event()
            await tv.tune(1,"VOX HD",deliver=False)
            c.control_followup.request(kind="number",number=8,name="VOX HD")
            await eventually(lambda: tv.snapshot_started.is_set())
            # The first snapshot payload was captured before the later event.
            # It may confirm the original request but cannot prove the later
            # independent selection, which must receive a fresh snapshot.
            await tv.tune(2,"RTL HD")
            await eventually(lambda: c.event_policy.pending)
            self.assertEqual(tv.snapshots,before+1)
            tv.snapshot_gate.set()
            await eventually(lambda: c.data.get("number")==3)
            await eventually(lambda: c.control_followup.task.done()
                             and c.event_refresh.task.done())
            self.assertEqual(tv.snapshots,before+2)
            self.assertEqual(c.control_followup.reads,1)
            self.assertEqual(c.control_followup.confirmed,1)
            self.assertEqual(tv.keys,0)

    async def test_regular_refresh_overlapping_control_confirmation_preserves_state(self):
        async with session() as (hass,entry,tv,transport,c,changes,calls):
            await eventually(lambda: c.event_policy.ready and c.event_refresh.task is not None
                             and c.event_refresh.task.done())
            before = tv.snapshots
            await tv.tune(1,"VOX HD",deliver=False)
            tv.snapshot_started.clear()
            tv.snapshot_gate = asyncio.Event()
            poll = asyncio.create_task(c.async_refresh())
            try:
                await eventually(lambda: tv.snapshot_started.is_set())
                c.control_followup.request(kind="number",number=8,name="VOX HD")
                await asyncio.sleep(.65)
            finally:
                tv.snapshot_gate.set()
                await poll
            await eventually(lambda: c.control_followup.task.done())
            self.assertEqual(c.data.get("number"),8)
            self.assertEqual(c.control_followup.confirmed,1)
            self.assertEqual(tv.keys,0)
            self.assertEqual(tv.snapshots,before+1)
            self.assertEqual(c.control_followup.reads,0)
            tv.snapshot_gate = None
            await tv.tune(2,"RTL HD")
            await eventually(lambda: c.data.get("number")==3)

    async def test_missing_native_event_still_gets_control_confirmation(self):
        async with session() as (hass,entry,tv,transport,c,changes,calls):
            await eventually(lambda: c.event_policy.ready and c.event_refresh.task is not None
                             and c.event_refresh.task.done())
            before = tv.snapshots
            await tv.tune(1,"VOX HD",deliver=False)
            c.control_followup.request(kind="number",number=8,name="VOX HD")
            await eventually(lambda: c.control_followup.task.done())
            self.assertEqual(c.data.get("number"),8)
            self.assertEqual(tv.snapshots,before+1)
            self.assertEqual(c.control_followup.reads,1)
            self.assertEqual(c.control_followup.confirmed,1)
            self.assertEqual(c.control_followup.expired,0)
            self.assertEqual(tv.keys,0)

    async def test_bookmark_schedule_real_ha_bus_and_service_lifecycle(self):
        from fcm_ha_core.bookmark_schedule import start_bookmark_schedule, CHANGE_EVENT
        with TemporaryDirectory() as directory:
            hass = HomeAssistant(directory)
            manager = object()
            hass.data["firetv_channel_manager"] = {"test": manager}
            rows = []
            reads = []
            async def saved(_call):
                reads.append(True)
                return {"bookmarks": [dict(row) for row in rows], "reminders": []}
            def bookmark(start):
                return {"id": "test", "channelId": "de:ard", "channel": "Das Erste",
                        "start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat()}

            with patch("fcm_ha_core.tuning.tune_channel", new_callable=AsyncMock) as tune:
                scheduler = start_bookmark_schedule(hass, "firetv_channel_manager")
                try:
                    await eventually(lambda: not scheduler.tasks)
                    self.assertIsNone(scheduler.next_at)
                    self.assertEqual(reads, [])
                    first = datetime.now(timezone.utc) + timedelta(minutes=10)
                    rows.append(bookmark(first))
                    hass.services.async_register("tv_guide", "get_saved_programmes", saved,
                                                 supports_response=SupportsResponse.ONLY)
                    await eventually(lambda: scheduler.next_at == first - timedelta(minutes=1))
                    self.assertEqual(len(reads), 1)
                    rows.clear()
                    hass.bus.async_fire(CHANGE_EVENT, {"entry_id": "guide"})
                    await eventually(lambda: scheduler.next_at is None and not scheduler.tasks)
                    self.assertEqual(len(reads), 2)
                    tune.assert_not_awaited()

                    start = datetime.now(timezone.utc) + timedelta(seconds=62)
                    rows.append(bookmark(start))
                    hass.bus.async_fire(CHANGE_EVENT, {"entry_id": "guide"})
                    await eventually(lambda: scheduler.next_at == start - timedelta(minutes=1))
                    await eventually(lambda: tune.await_count == 1, timeout=6)
                    await eventually(lambda: not scheduler.tasks)
                    tune.assert_awaited_once_with(manager, "de:ard", expected_name="Das Erste")
                    self.assertLess(datetime.now(timezone.utc), start)
                    self.assertIsNone(scheduler.next_at)
                    self.assertEqual(len(reads), 4, "Only registration, edits and the deadline read the list")
                    hass.services.async_remove("tv_guide", "get_saved_programmes")
                    await eventually(lambda: not scheduler.tasks)
                    self.assertIsNone(scheduler.next_at)
                    tune.assert_awaited_once()
                finally:
                    await scheduler.close()
            self.assertTrue(scheduler.closed)
            self.assertEqual(scheduler.unsubscribers, [])

    async def test_actual_tv_guide_saved_service_and_bridge_interoperate(self):
        # The CI checkout pins the actual TV Guide event implementation,
        # not a reimplementation of its saved-list API.
        from fcm_ha_core.bookmark_schedule import start_bookmark_schedule
        guide_dir = os.environ.get("TVG_CONTRACT_DIR")
        if not guide_dir:
            self.skipTest("TV Guide contract checkout not provided")
        guide_pkg = types.ModuleType("tvg_contract")
        guide_pkg.__path__ = [str(Path(guide_dir).resolve())]
        sys.modules[guide_pkg.__name__] = guide_pkg
        from tvg_contract.saved_programmes import TVGuideSavedProgrammes
        from tvg_contract.saved_services import async_register_saved_services, async_remove_saved_services

        with TemporaryDirectory() as directory:
            hass = HomeAssistant(directory)
            saved = TVGuideSavedProgrammes(hass, "guide-contract")
            hass.data["tv_guide_saved"] = {"guide-contract": saved}
            manager = object()
            hass.data["firetv_channel_manager"] = {"single-tv": manager}

            async def save(start, record_id):
                await hass.services.async_call("tv_guide", "save_bookmark",
                    {"id":record_id, "title":"Test", "channel":"Das Erste", "channel_id":"de:ard",
                     "start":start.isoformat(), "end":(start+timedelta(hours=1)).isoformat()},
                    blocking=True)

            with patch("fcm_ha_core.tuning.tune_channel", new_callable=AsyncMock) as tune:
                scheduler = start_bookmark_schedule(hass, "firetv_channel_manager")
                try:
                    await eventually(lambda: not scheduler.tasks)
                    self.assertIsNone(scheduler.next_at, "Bridge alone has no pending switch")
                    await async_register_saved_services(hass)
                    await eventually(lambda: not scheduler.tasks)
                    future = datetime.now(timezone.utc) + timedelta(minutes=10)
                    await save(future, "removed")
                    await eventually(lambda: scheduler.next_at == future - timedelta(minutes=1))
                    await hass.services.async_call("tv_guide", "remove_saved_programme",
                        {"id":"removed", "kind":"bookmark"}, blocking=True)
                    await eventually(lambda: scheduler.next_at is None and not scheduler.tasks)
                    tune.assert_not_awaited()

                    start = datetime.now(timezone.utc) + timedelta(seconds=63)
                    await save(start, "actual")
                    await eventually(lambda: scheduler.next_at == start - timedelta(minutes=1))
                    await eventually(lambda: tune.await_count == 1, timeout=8)
                    await eventually(lambda: not scheduler.tasks)
                    tune.assert_awaited_once_with(manager, "de:ard", expected_name="Das Erste")
                    self.assertLess(datetime.now(timezone.utc), start)
                    self.assertEqual(len(saved.bookmarks), 1, "Tuning must not remove saved programmes")

                    pending = datetime.now(timezone.utc) + timedelta(minutes=10)
                    await save(pending, "unload")
                    await eventually(lambda: scheduler.next_at == pending - timedelta(minutes=1))
                    async_remove_saved_services(hass)
                    await eventually(lambda: scheduler.next_at is None and not scheduler.tasks)
                    tune.assert_awaited_once()
                    await async_register_saved_services(hass)
                    await eventually(lambda: scheduler.next_at == pending - timedelta(minutes=1))
                finally:
                    await scheduler.close()
                    async_remove_saved_services(hass)

    async def test_real_epg_boundary_does_not_query_tv(self):
        boundary = datetime.now(timezone.utc) + timedelta(seconds=3)
        async with session(epg_boundary=boundary) as (hass, entry, tv, transport, c, changes, calls):
            await eventually(lambda: c.event_policy.ready and c.event_refresh.task is not None
                             and c.event_refresh.task.done())
            await tv.tune(2,"VOX HD")
            await eventually(lambda: c.data.get("number") == 8)
            await eventually(lambda: c.programme_schedule.current() is not None)
            self.assertEqual(c.programme_schedule.current()["title"],"Erste Sendung")
            self.assertEqual(c.programme_schedule.next_at,boundary)
            await eventually(lambda: c.event_refresh.task.done())
            snapshots = tv.snapshots
            requests = c.programme_reader.requests
            await eventually(lambda: (c.programme_schedule.current() or {}).get("title") == "Zweite Sendung", timeout=8)
            self.assertEqual(tv.snapshots,snapshots)
            self.assertEqual(c.programme_reader.requests,requests+1)
            self.assertEqual(c.programme_schedule.timer_fires,1)

    async def test_stream_disconnect_restores_polling_without_replaying_control(self):
        async with session() as (hass, entry, tv, transport, c, changes, calls):
            await eventually(lambda: c.event_policy.ready)
            tv.writer.close()
            await tv.writer.wait_closed()
            await eventually(lambda: not c.event_policy.ready)
            await eventually(lambda: tv.connections >= 2 and c.data.get("status") == "live_tv")
            self.assertEqual(c.update_interval.total_seconds(),15)
            self.assertEqual(tv.keys,0)
            self.assertFalse(transport.event_capable)


if __name__ == "__main__":
    unittest.main(verbosity=2)
