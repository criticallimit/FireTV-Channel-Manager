import base64
import csv
import hashlib
import io
import sys
import types
import unittest
from pathlib import Path

pkg = types.ModuleType("fcm_test")
pkg.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components/firetv_channel_manager")]
sys.modules["fcm_test"] = pkg
ha = types.ModuleType("homeassistant")
ha_exc = types.ModuleType("homeassistant.exceptions")
ha_exc.HomeAssistantError = RuntimeError
sys.modules["homeassistant"] = ha
sys.modules["homeassistant.exceptions"] = ha_exc

from fcm_test.tuning import resolve_channel, numeric_command, parse_tuner_log, resolve_guide_id, verified_rows, tune_number


class TuningTests(unittest.TestCase):
    def data(self):
        rows = [["", "2", "", "a", "ZDF HD", "DAS1", "1"],
                ["", "12", "", "b", "WDR HD Duisburg", "DAS1", "1"],
                ["", "100", "", "c", "ZDF", "DAS1", "1"]]
        buffer = io.StringIO(newline="")
        csv.writer(buffer).writerows(rows)
        raw = buffer.getvalue().encode()
        digest = hashlib.sha256(raw).hexdigest()
        return {"staged": {"sha256": digest}, "last_verification": {
            "verified": True, "sha256": digest, "expected_sha256": digest,
            "actual_base64": base64.b64encode(raw).decode()}}
    
    def test_real_slots_and_hd_preference(self):
        self.assertEqual(resolve_channel(self.data(), {"name": "ZDF"}), (2, "ZDF HD"))
        self.assertEqual(resolve_channel(self.data(), {"name": "WDR"}), (12, "WDR HD Duisburg"))
    
    def test_unverified_or_stale(self):
        data = self.data()
        data["staged"]["sha256"] = "changed"
        with self.assertRaises(RuntimeError):
            resolve_channel(data, {"name": "ZDF"})
        data = self.data()
        data["last_verification"]["verified"] = False
        with self.assertRaises(RuntimeError):
            resolve_channel(data, {"name": "ZDF"})

    def test_unknown_channel(self):
        with self.assertRaises(RuntimeError):
            resolve_channel(self.data(), {"name": "Unknown"})

    def test_numeric(self):
        self.assertEqual(numeric_command(2), "input keyevent KEYCODE_2")
        self.assertEqual(numeric_command(12), "input keyevent KEYCODE_1; sleep 0.15; input keyevent KEYCODE_2")
        self.assertEqual(numeric_command(1049).count("input keyevent"), 4)
        for value in (0, -1, "2; echo bad", True):
            with self.assertRaises(RuntimeError):
                numeric_command(value)

    def test_logs(self):
        self.assertIsNone(parse_tuner_log("MARKER_OK"))
        self.assertEqual(parse_tuner_log("MARKER_OK\n2\tZDF HD\n12\tWDR HD Duisburg\n"), (12, "WDR HD Duisburg"))

    def test_import_trace_older_than_verified_export(self):
        data = self.data()
        data["last_verification"]["created"] = "2026-12-08T10:00:00+00:00"
        data["import_trace"] = {"sha256": data["staged"]["sha256"],
                                "status": "checked_before_export", "captured": "2026-12-08T09:00:00+00:00"}
        self.assertEqual(resolve_channel(data, {"name": "ZDF"}), (2, "ZDF HD"))
        data["import_trace"]["captured"] = "2026-12-08T11:00:00+00:00"
        with self.assertRaises(RuntimeError):
            resolve_channel(data, {"name": "ZDF"})

    def test_main_and_personal_channel_ids(self):
        payload = {"country": "de", "countries": ["at", "de"],
                   "order": ["de:ard"],
                   "channels": [{"id": "de:ard", "name": "Das Erste"},
                                {"id": "de:zdf", "name": "ZDF"},
                                {"id": "at:zdf", "name": "Other ZDF"}]}
        for channel_id in ("zdf", "de:zdf"):
            channel = resolve_guide_id(payload, channel_id)
            self.assertEqual(channel["id"], "de:zdf")
            self.assertEqual(resolve_channel(self.data(), channel), (2, "ZDF HD"))
        self.assertEqual(resolve_guide_id(payload, "at:zdf")["name"], "Other ZDF")

    def test_raw_xmltv_and_missing_country(self):
        payload = {"channels": [{"id": "zdf", "name": "ZDF"}], "order": []}
        self.assertEqual(resolve_guide_id(payload, "zdf")["name"], "ZDF")
        payload = {"countries": ["de"], "channels": [{"id": "de:zdf", "name": "ZDF"}]}
        self.assertEqual(resolve_guide_id(payload, "zdf")["id"], "de:zdf")
        payload["countries"].append("at")
        with self.assertRaises(RuntimeError):
            resolve_guide_id(payload, "zdf")

    def test_unknown_and_duplicate_catalogue_ids(self):
        payload = {"country": "de", "channels": [{"id": "de:zdf", "name": "ZDF"}] * 2}
        for channel_id in ("zdf", "de:zdf", "unknown", "at:zdf"):
            with self.assertRaises(RuntimeError):
                resolve_guide_id(payload, channel_id)


class RemoteControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_keys_and_lock(self):
        import asyncio
        from fcm_test.controls import REMOTE_KEYS, press_remote_key
        class Manager:
            def __init__(self):
                self.lock = asyncio.Lock()
                self.power = "on"
                self.commands = []
            async def power_state(self):
                return self.power
            async def command(self, command):
                self.commands.append(command)
                return "SENT"
        manager = Manager()
        for kind, (code, _, _) in REMOTE_KEYS.items():
            await press_remote_key(manager, kind)
            self.assertEqual(manager.commands[-1], f"input keyevent {code} && echo SENT")
        self.assertEqual(len(manager.commands), 6)
        async with manager.lock:
            with self.assertRaises(RuntimeError):
                await press_remote_key(manager, "channel_up")
        manager.power = "off"
        with self.assertRaises(RuntimeError):
            await press_remote_key(manager, "volume_up")
        with self.assertRaises(RuntimeError):
            await press_remote_key(manager, "unknown")
        self.assertEqual(len(manager.commands), 6)

    async def test_programme_slot_selection(self):
        import asyncio
        from unittest.mock import AsyncMock, patch
        manager = types.SimpleNamespace(lock=asyncio.Lock(), cancel=False,
            store=types.SimpleNamespace(async_load=AsyncMock(return_value=TuningTests().data())))
        with patch("fcm_test.tuning.tune_verified", new_callable=AsyncMock) as tune:
            tune.return_value = {"number": 12, "confirmed": True}
            self.assertEqual((await tune_number(manager, 12))["number"], 12)
            tune.assert_awaited_once_with(manager, 12, "WDR HD Duisburg", None)
            with self.assertRaises(RuntimeError):
                await tune_number(manager, 13)
            tune.assert_awaited_once()


class FastTuningTests(unittest.IsolatedAsyncioTestCase):
    async def test_confirmation_without_fixed_delay(self):
        from unittest.mock import AsyncMock, patch
        from fcm_test.tuning import tune_verified
        manager = types.SimpleNamespace(cancel=False, command=AsyncMock(side_effect=[
            "SENT", "MARKER_OK\nTUNER|2|ZDF HD"
        ]))
        with patch("fcm_test.tuning.asyncio.sleep", new_callable=AsyncMock) as sleep:
            result = await tune_verified(manager, 2, "ZDF HD", "zdf")
            self.assertTrue(result["confirmed"])
            self.assertEqual(manager.command.await_count, 2)
            sleep.assert_not_awaited()
        command = manager.command.await_args_list[0].args[0]
        self.assertIn("dumpsys power", command)
        self.assertIn("dumpsys activity", command)
        self.assertIn("KEYCODE_2", command)

    async def test_off_and_wrong_activity_stop_before_log_query(self):
        from unittest.mock import AsyncMock
        from fcm_test.tuning import tune_verified
        for response in ("TV_OFF", "NOT_LIVE_TV", ""):
            manager = types.SimpleNamespace(cancel=False, command=AsyncMock(return_value=response))
            with self.assertRaises(RuntimeError):
                await tune_verified(manager, 2, "ZDF HD", "zdf")
            manager.command.assert_awaited_once()

    def test_log_requires_fresh_marker(self):
        from fcm_test.tuning import parse_fresh_tuner_log, fresh_tuner_command, fast_tune_command
        marker = "FCM_" + "a"*32
        self.assertIsNone(parse_fresh_tuner_log("TUNER|2|ZDF HD"))
        self.assertEqual(parse_fresh_tuner_log("MARKER_OK\nTUNER|1|Das Erste HD\nTUNER|12|WDR HD"), (12, "WDR HD"))
        command = fresh_tuner_command(marker)
        self.assertIn(r"TUNER|\2|\1", command)
        self.assertNotIn("awk", command)
        self.assertIn("KEYCODE_1 && sleep 0.15 && input keyevent KEYCODE_2", fast_tune_command(12, marker))
