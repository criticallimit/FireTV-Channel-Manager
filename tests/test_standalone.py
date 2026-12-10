"""Library and configuration-flow contracts, without a physical television."""
import asyncio
import inspect
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import voluptuous as vol
from adb_shell.adb_device_async import AdbDeviceTcpAsync

pkg = types.ModuleType("fcm_standalone")
pkg.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components/firetv_channel_manager")]
sys.modules[pkg.__name__] = pkg
ha = types.ModuleType("homeassistant")
ha_exc = types.ModuleType("homeassistant.exceptions")
ha_exc.HomeAssistantError = RuntimeError
sys.modules["homeassistant"] = ha
sys.modules["homeassistant.exceptions"] = ha_exc


class Flow:
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__()

    def _async_current_entries(self):
        return self.entries

    def async_show_form(self, **kwargs):
        return {"type": "form", **kwargs}

    def async_abort(self, **kwargs):
        return {"type": "abort", **kwargs}

    async def async_set_unique_id(self, value):
        self.unique_id = value

    def _abort_if_unique_id_configured(self):
        pass

    def async_create_entry(self, **kwargs):
        return {"type": "create", **kwargs}

    def async_update_reload_and_abort(self, entry, *, data, options=None):
        return {"type": "updated", "entry_id": entry.entry_id, "data": data, "options": options}


ha_config = types.ModuleType("homeassistant.config_entries")
ha_config.ConfigFlow = Flow
ha_config.OptionsFlow = Flow
ha_helpers = types.ModuleType("homeassistant.helpers")
ha_helpers.entity_registry = types.SimpleNamespace(async_get=lambda hass: hass.registry)
ha.config_entries = ha_config
sys.modules["homeassistant.config_entries"] = ha_config
sys.modules["homeassistant.helpers"] = ha_helpers
ha_client = types.ModuleType("homeassistant.helpers.aiohttp_client")
ha_client.async_get_clientsession = lambda hass: hass.http_session
sys.modules[ha_client.__name__] = ha_client

from fcm_standalone.config_flow import ConfigFlow, TurnstileOptionsFlow
from fcm_standalone.transport import DirectADB, load_signer, send_magic


class StandaloneTests(unittest.IsolatedAsyncioTestCase):
    def flow(self):
        flow = ConfigFlow()
        flow.entries = []
        flow.hass = types.SimpleNamespace(
            registry=types.SimpleNamespace(async_get=lambda _: types.SimpleNamespace(config_entry_id="old-adb")),
            config_entries=types.SimpleNamespace(async_get_entry=lambda _: types.SimpleNamespace(data={"host": "192.168.1.20"})))
        return flow

    async def test_real_library_key_generation_and_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            signer = load_signer(tmp)
            public = signer.GetPublicKey()
            self.assertTrue(public)
            self.assertEqual(load_signer(tmp).GetPublicKey(), public)
            self.assertEqual(Path(tmp, "adbkey").stat().st_mode & 0o777, 0o600)
        inspect.signature(AdbDeviceTcpAsync.connect).bind(
            None, rsa_keys=[], transport_timeout_s=5, auth_timeout_s=30, read_timeout_s=10)
        inspect.signature(AdbDeviceTcpAsync.shell).bind(
            None, "echo OK", transport_timeout_s=5, read_timeout_s=35, timeout_s=40)

    async def test_new_setup_has_ip_and_optional_wake_mac(self):
        flow = self.flow()
        form = await flow.async_step_user()
        self.assertEqual([k.schema for k in form["data_schema"].schema], ["host", "wake_mac"])
        info = {"host": "192.168.1.20", "model": "Fire TV", "mac": "02:11:22:33:44:55"}
        with patch("fcm_standalone.config_flow.DirectADB") as adb:
            adb.return_value.discover = AsyncMock(return_value=info)
            adb.return_value.close = AsyncMock()
            result = await flow.async_step_user({"host": info["host"]})
            self.assertEqual(result["step_id"], "pairing")
            result = await flow.async_step_pairing({"pair": False})
            self.assertEqual(result["data"], info)
            self.assertEqual(flow.unique_id, "mac:" + info["mac"])
            adb.return_value.close.assert_awaited_once()

    async def test_reconfigure_preserves_entry_id_and_blocks_different_device(self):
        flow = self.flow()
        old = types.SimpleNamespace(entry_id="preserved", data={"entity_id": "media_player.old"}, options={"existing": True})
        flow.entries = [old]
        form = await flow._setup_ip(None, old)
        self.assertEqual(form["data_schema"]({})["host"], "192.168.1.20")
        info = {"host": "192.168.1.20", "model": "Fire TV", "mac": "02:11:22:33:44:55"}
        with patch("fcm_standalone.config_flow.DirectADB") as adb:
            adb.return_value.discover = AsyncMock(return_value=info)
            adb.return_value.close = AsyncMock()
            result = await flow._setup_ip({"host": info["host"]}, old)
            self.assertEqual(result["step_id"], "pairing")
            result = await flow.async_step_pairing({"pair": False})
            self.assertEqual(result["entry_id"], "preserved")
            self.assertEqual(result["options"], {"existing": True})
            self.assertNotIn("entity_id", result["data"])
            bad = await flow._setup_ip({"host": "192.168.1.99"}, old)
            self.assertEqual(bad["errors"]["base"], "different_device")
        duplicate = await flow.async_step_user({"host": "192.168.1.20"})
        self.assertEqual(duplicate["reason"], "already_configured")

    async def test_manual_wake_mac_preserves_discovered_identity(self):
        flow = self.flow()
        info = {"host": "192.168.1.20", "model": "Fire TV", "mac": "02:11:22:33:44:55"}
        with patch("fcm_standalone.config_flow.DirectADB") as adb:
            adb.return_value.discover = AsyncMock(return_value=info)
            adb.return_value.close = AsyncMock()
            result = await flow.async_step_user({"host": info["host"], "wake_mac": "02:AA:BB:CC:DD:EE"})
            self.assertEqual(result["step_id"], "pairing")
            result = await flow.async_step_pairing({"pair": False})
            self.assertEqual(result["data"]["wake_mac"], "02:aa:bb:cc:dd:ee")
            self.assertEqual(result["data"]["mac"], info["mac"])
            self.assertEqual(flow.unique_id, "mac:" + info["mac"])
            self.assertNotIn("wake_mac", info)
            old = types.SimpleNamespace(entry_id="preserved", data=result["data"], options={})
            flow.entries = [old]
            form = await flow._setup_ip(None, old)
            self.assertEqual(form["data_schema"]({})["wake_mac"], "02:aa:bb:cc:dd:ee")
            reset = await flow._setup_ip({"host": info["host"], "wake_mac": ""}, old)
            self.assertEqual(reset["step_id"], "pairing")
            reset = await flow.async_step_pairing({"pair": False})
            self.assertEqual(reset["entry_id"], "preserved")
            self.assertNotIn("wake_mac", reset["data"])
            self.assertEqual(reset["data"]["mac"], info["mac"])

    async def test_initial_setup_pairs_before_creating_entry(self):
        flow = self.flow()
        info = {"host": "192.168.1.20", "mac": "02:11:22:33:44:55"}
        pairing = {"host": info["host"], "fingerprint": "a"*64, "token": "fixture"}
        with patch("fcm_standalone.config_flow.DirectADB") as adb, patch("fcm_standalone.config_flow.start_pairing", new_callable=AsyncMock) as start, patch("fcm_standalone.config_flow.finish_pairing", new_callable=AsyncMock) as finish:
            adb.return_value.discover = AsyncMock(return_value=info)
            adb.return_value.close = AsyncMock()
            start.return_value = pairing["fingerprint"]
            finish.return_value = pairing
            self.assertEqual((await flow.async_step_user({"host": info["host"]}))["step_id"], "pairing")
            self.assertEqual((await flow.async_step_pairing({"pair": True}))["step_id"], "pairing_pin")
            result = await flow.async_step_pairing_pin({"pin": "0123"})
            self.assertEqual(result["data"], info)
            self.assertEqual(result["options"], {"turnstile_pairing": pairing})
            finish.assert_awaited_once_with(flow.hass, info["host"], "a"*64, "0123")

    async def test_invalid_manual_mac_does_not_connect(self):
        flow = self.flow()
        with patch("fcm_standalone.config_flow.DirectADB") as adb:
            result = await flow.async_step_user({"host": "192.168.1.20", "wake_mac": "not a mac"})
            self.assertEqual(result["errors"]["wake_mac"], "invalid_mac")
            adb.assert_not_called()

    async def test_authorization_failure_does_not_create_entry(self):
        flow = self.flow()
        with patch("fcm_standalone.config_flow.DirectADB") as adb:
            adb.return_value.discover = AsyncMock(side_effect=RuntimeError("unauthorized"))
            adb.return_value.close = AsyncMock()
            result = await flow.async_step_user({"host": "192.168.1.20"})
            self.assertEqual(result["errors"]["base"], "cannot_connect")
            adb.return_value.close.assert_awaited_once()

    async def test_traffic_counters_measure_existing_calls_only(self):
        transport = DirectADB(types.SimpleNamespace(), "192.168.1.20")
        device = types.SimpleNamespace(available=True, shell=AsyncMock(side_effect=[
            "ZDF HD ä", OSError("private payload")]), close=AsyncMock())
        transport.device = device
        command = "echo FCM_POWER; logcat -d -t 3000 -v epoch"
        self.assertEqual(await transport.command(command), "ZDF HD ä")
        with self.assertRaises(RuntimeError):
            await transport.command("private command")
        self.assertEqual(device.shell.await_count, 2)
        report = transport.traffic.snapshot()
        regular = report["categories"]["playback_regular"]
        self.assertEqual(regular["attempts"], 1)
        self.assertEqual(regular["shell_calls"], 1)
        self.assertEqual(regular["succeeded"], 1)
        self.assertEqual(regular["response_utf8_bytes"], len("ZDF HD ä".encode("utf-8")))
        self.assertEqual(report["categories"]["other"]["failed"], 1)
        self.assertEqual(report["totals"]["attempts"], 2)
        self.assertEqual(report["totals"]["in_progress"], 0)
        self.assertNotIn("private", repr(report))
        self.assertNotIn("ZDF", repr(report))
        self.assertEqual(report["error_types_by_stage"], {"connect": {}, "shell": {"OSError": 1}})
        self.assertEqual(transport.traffic.snapshot()["totals"], report["totals"])
        self.assertEqual(device.shell.await_count, 2)
        await transport.close()

    async def test_traffic_distinguishes_failed_connect_and_cancellation(self):
        transport = DirectADB(types.SimpleNamespace(), "192.168.1.20")
        transport._connect = AsyncMock(side_effect=OSError("offline"))
        with self.assertRaises(RuntimeError):
            await transport.command("dumpsys power")
        transport._connect.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await transport.command("dumpsys power")
        totals = transport.traffic.snapshot()["totals"]
        self.assertEqual(totals["attempts"], 2)
        self.assertEqual(totals["shell_calls"], 0)
        self.assertEqual(totals["failed"], 1)
        self.assertEqual(totals["cancelled"], 1)
        self.assertEqual(totals["in_progress"], 0)
        self.assertEqual(transport.traffic.snapshot()["error_types_by_stage"],
                         {"connect": {"OSError": 1}, "shell": {}})

    async def test_wake_packet_and_retry_without_ha_services(self):
        hass = types.SimpleNamespace(async_add_executor_job=AsyncMock())
        transport = DirectADB(hass, "192.168.1.20", "02:11:22:33:44:55")
        transport.command = AsyncMock(side_effect=[RuntimeError("offline"), "SENT"])
        transport.send_wake_packet = AsyncMock()
        with patch("fcm_standalone.transport.asyncio.sleep", new_callable=AsyncMock):
            await transport.wake()
        self.assertEqual(transport.command.await_count, 2)
        transport.send_wake_packet.assert_awaited_once()

    async def test_wake_packet_targets_configured_tv_ip_without_adb(self):
        hass = types.SimpleNamespace(async_add_executor_job=AsyncMock())
        transport = DirectADB(hass, "192.168.178.85", "02:11:22:33:44:55")
        transport.command = AsyncMock()
        report = await transport.send_wake_packet()
        hass.async_add_executor_job.assert_awaited_once_with(send_magic, transport.mac, transport.host)
        transport.command.assert_not_awaited()
        self.assertEqual(report["broadcast_address"], transport.host)
        self.assertEqual(report["broadcast_port"], 9)
        self.assertTrue(report["sent"])
        self.assertFalse(report["power_confirmed"])
        with patch("fcm_standalone.transport.wakeonlan.send_magic_packet") as sender:
            send_magic(transport.mac, transport.host)
            sender.assert_called_once_with(transport.mac, ip_address=transport.host, port=9)

    async def test_wake_packet_preserves_other_configured_ip_and_reports_errors(self):
        hass = types.SimpleNamespace(async_add_executor_job=AsyncMock(side_effect=OSError("network")))
        transport = DirectADB(hass, "10.0.0.25", "02:11:22:33:44:55")
        with self.assertRaisesRegex(RuntimeError, "10.0.0.25:9"):
            await transport.send_wake_packet()
        hass.async_add_executor_job.assert_awaited_once_with(send_magic, transport.mac, "10.0.0.25")
        hass.async_add_executor_job.reset_mock()
        transport.mac = None
        with self.assertRaisesRegex(RuntimeError, "MAC-Adresse"):
            await transport.send_wake_packet()
        hass.async_add_executor_job.assert_not_awaited()

    async def test_optional_pairing_preserves_other_options(self):
        flow = TurnstileOptionsFlow()
        flow.hass = object()
        flow.config_entry = types.SimpleNamespace(data={"host": "192.168.1.20"}, options={"existing": True})
        pairing = {"host": "192.168.1.20", "fingerprint": "a"*64, "token": "fixture"}
        with patch("fcm_standalone.config_flow.start_pairing", new_callable=AsyncMock) as start, patch("fcm_standalone.config_flow.finish_pairing", new_callable=AsyncMock) as finish:
            start.return_value = pairing["fingerprint"]
            finish.return_value = pairing
            form = await flow.async_step_init({"pair": True})
            self.assertEqual(form["step_id"], "pin")
            result = await flow.async_step_pin({"pin": "0123"})
            self.assertEqual(result["data"], {"existing": True, "turnstile_pairing": pairing})
            finish.assert_awaited_once_with(flow.hass, "192.168.1.20", "a"*64, "0123")
            flow.config_entry.options = result["data"]
            result = await flow.async_step_init({"pair": False})
            self.assertEqual(result["data"], {"existing": True})
