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

from fcm_test.tuning import resolve_channel, numeric_command, resolve_guide_id, verified_rows, tune_number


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
                self.https_commands = []
                self.power_reads = 0
            async def power_state(self):
                self.power_reads += 1
                return self.power
            async def remote_https(self, kind):
                self.https_commands.append(kind)
                return self.power == "on"
            async def command(self, command):
                self.commands.append(command)
                return "SENT"
        manager = Manager()
        for kind, (code, _, _) in REMOTE_KEYS.items():
            await press_remote_key(manager, kind)
            if kind in ("volume_up", "volume_down", "mute"):
                self.assertIsNone(code)
                self.assertEqual(manager.https_commands[-1], kind)
                self.assertEqual(manager.power_reads, 0)
                self.assertEqual(manager.commands, [])
            else:
                self.assertEqual(manager.commands[-1], f"input keyevent {code} && echo SENT")
        self.assertEqual(manager.https_commands, ["volume_up", "volume_down", "mute"])
        self.assertEqual(len(manager.commands), 3)
        self.assertEqual(manager.power_reads, 3)
        async with manager.lock:
            with self.assertRaises(RuntimeError):
                await press_remote_key(manager, "channel_up")
        manager.power = "off"
        with self.assertRaisesRegex(RuntimeError, "Kein ADB-Ersatzbefehl"):
            await press_remote_key(manager, "volume_up")
        with self.assertRaises(RuntimeError):
            await press_remote_key(manager, "unknown")
        self.assertEqual(len(manager.commands), 3)
        self.assertEqual(manager.power_reads, 3)

    async def test_programme_slot_selection(self):
        import asyncio
        from unittest.mock import AsyncMock, patch
        manager = types.SimpleNamespace(lock=asyncio.Lock(), cancel=False,
            store=types.SimpleNamespace(async_load=AsyncMock(return_value=TuningTests().data())))
        with patch("fcm_test.tuning.tune_verified", new_callable=AsyncMock) as tune:
            tune.return_value = {"number": 12, "sent": True}
            self.assertEqual((await tune_number(manager, 12))["number"], 12)
            tune.assert_awaited_once_with(manager, 12, "WDR HD Duisburg", None)
            with self.assertRaises(RuntimeError):
                await tune_number(manager, 13)
            tune.assert_awaited_once()


class FastTuningTests(unittest.IsolatedAsyncioTestCase):
    async def test_dispatch_in_one_call_without_confirmation(self):
        from unittest.mock import AsyncMock
        from fcm_test.tuning import tune_verified
        manager = types.SimpleNamespace(cancel=False, command=AsyncMock(return_value="SENT"))
        result = await tune_verified(manager, 2, "ZDF HD", "zdf")
        self.assertEqual(result, {"sent": True, "channel_id": "zdf", "number": 2, "name": "ZDF HD"})
        manager.command.assert_awaited_once()
        command = manager.command.await_args.args[0]
        self.assertIn("dumpsys power", command)
        self.assertIn("dumpsys activity", command)
        self.assertIn("KEYCODE_2", command)
        self.assertNotIn("logcat", command)

    async def test_off_or_ambiguous_dispatch_never_opens_live_tv(self):
        from unittest.mock import AsyncMock
        from fcm_test.tuning import tune_verified
        for response in ("TV_OFF", ""):
            manager = types.SimpleNamespace(cancel=False, command=AsyncMock(return_value=response))
            with self.assertRaises(RuntimeError):
                await tune_verified(manager, 2, "ZDF HD", "zdf")
            manager.command.assert_awaited_once()

    async def test_home_screen_opens_live_tv_once_then_tunes(self):
        from unittest.mock import AsyncMock, patch
        from fcm_test.tuning import tune_verified, fast_tune_command, open_live_tv_command
        manager = types.SimpleNamespace(cancel=False, command=AsyncMock(
            side_effect=["NOT_LIVE_TV", "LIVE_TV_REQUESTED", "NOT_LIVE_TV", "SENT"]))
        with patch("fcm_test.tuning.asyncio.sleep", new_callable=AsyncMock) as sleep:
            result = await tune_verified(manager, 12, "WDR HD Duisburg", "wdr")
        self.assertEqual(result["number"], 12)
        self.assertEqual([c.args[0] for c in manager.command.await_args_list],
            [fast_tune_command(12), open_live_tv_command(), fast_tune_command(12), fast_tune_command(12)])
        self.assertIn("input keyevent 170", open_live_tv_command())
        self.assertNotIn("KEYCODE_1", open_live_tv_command())
        sleep.assert_awaited_once_with(0.5)

    async def test_activation_failure_stops_without_digits(self):
        from unittest.mock import AsyncMock
        from fcm_test.tuning import tune_verified
        for response in ("TV_OFF", "", "unexpected"):
            manager = types.SimpleNamespace(cancel=False, command=AsyncMock(
                side_effect=["NOT_LIVE_TV", response]))
            with self.assertRaises(RuntimeError):
                await tune_verified(manager, 2, "ZDF HD", "zdf")
            self.assertEqual(manager.command.await_count, 2)

    async def test_live_tv_never_ready_has_bounded_attempts(self):
        from unittest.mock import AsyncMock, patch
        from fcm_test.tuning import tune_verified
        manager = types.SimpleNamespace(cancel=False, command=AsyncMock(
            side_effect=["NOT_LIVE_TV", "LIVE_TV_REQUESTED"] + ["NOT_LIVE_TV"] * 10))
        with patch("fcm_test.tuning.asyncio.sleep", new_callable=AsyncMock):
            with self.assertRaisesRegex(RuntimeError, "Live-TV nicht bestätigt"):
                await tune_verified(manager, 2, "ZDF HD", "zdf")
        self.assertEqual(manager.command.await_count, 12)

    async def test_uncertain_digit_dispatch_is_not_replayed(self):
        from unittest.mock import AsyncMock
        from fcm_test.tuning import tune_verified
        manager = types.SimpleNamespace(cancel=False, command=AsyncMock(
            side_effect=["NOT_LIVE_TV", "LIVE_TV_READY", RuntimeError("ADB disconnected")]))
        with self.assertRaisesRegex(RuntimeError, "ADB disconnected"):
            await tune_verified(manager, 2, "ZDF HD", "zdf")
        self.assertEqual(manager.command.await_count, 3)

    async def test_cancellation_after_activation_stops(self):
        from unittest.mock import AsyncMock
        from fcm_test.tuning import tune_verified
        manager = types.SimpleNamespace(cancel=False)
        async def command(cmd):
            if "input keyevent 170" in cmd:
                manager.cancel = True
                return "LIVE_TV_REQUESTED"
            return "NOT_LIVE_TV"
        manager.command = AsyncMock(side_effect=command)
        with self.assertRaisesRegex(RuntimeError, "abgebrochen"):
            await tune_verified(manager, 2, "ZDF HD", "zdf")
        self.assertEqual(manager.command.await_count, 2)

    def test_multiple_digits(self):
        from fcm_test.tuning import fast_tune_command
        self.assertIn("KEYCODE_1 && sleep 0.15 && input keyevent KEYCODE_2", fast_tune_command(12))


class CatalogueFastPathTests(unittest.IsolatedAsyncioTestCase):
    def manager(self):
        from unittest.mock import AsyncMock
        entry = types.SimpleNamespace(entry_id="guide", state="loaded", options={"country": "de"}, data={})
        services = types.SimpleNamespace(async_call=AsyncMock(return_value={
            "country": "de", "channels": [{"id": "de:zdf", "name": "ZDF"},
                                         {"id": "de:ard", "name": "Das Erste"},
                                         {"id": "at:ard", "name": "Other ARD"}]}))
        return types.SimpleNamespace(hass=types.SimpleNamespace(
            config_entries=types.SimpleNamespace(async_entries=lambda _: [entry]),
            services=services)), entry

    async def test_saved_personal_and_main_ids_need_no_catalogue(self):
        from fcm_test.tuning import guide_channel_for_tuning
        manager, _ = self.manager()
        data = {"guide_order": [{"id": "de:zdf", "name": "ZDF"}]}
        for channel_id in ("zdf", "de:zdf"):
            self.assertEqual((await guide_channel_for_tuning(manager, data, channel_id))["name"], "ZDF")
        manager.hass.services.async_call.assert_not_awaited()

    async def test_missing_personal_channel_uses_cached_catalogue(self):
        from fcm_test.tuning import guide_channel_for_tuning
        manager, entry = self.manager()
        for channel_id in ("ard", "de:zdf", "de:ard"):
            self.assertIn((await guide_channel_for_tuning(manager, {}, channel_id))["name"], ("Das Erste", "ZDF"))
        manager.hass.services.async_call.assert_awaited_once()
        entry.options["country"] = "at"
        manager.hass.services.async_call.return_value["country"] = "at"
        self.assertEqual((await guide_channel_for_tuning(manager, {}, "ard"))["name"], "Other ARD")
        self.assertEqual(manager.hass.services.async_call.await_count, 2)

    async def test_full_tune_avoids_catalogue_and_uses_verified_slot(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.tuning import tune_channel
        manager, _ = self.manager()
        data = TuningTests().data()
        data["guide_order"] = [{"id": "de:zdf", "name": "ZDF"}]
        manager.store = types.SimpleNamespace(async_load=AsyncMock(return_value=data))
        manager.lock = asyncio.Lock()
        manager.command = AsyncMock(return_value="SENT")
        result = await tune_channel(manager, "zdf")
        self.assertEqual(result["number"], 2)
        manager.hass.services.async_call.assert_not_awaited()
        manager.command.assert_awaited_once()
        self.assertIn("KEYCODE_2", manager.command.await_args.args[0])


class BroadcastOverviewTests(unittest.IsolatedAsyncioTestCase):
    def overview(self, cable="Zum Hinzufügen auswählen", terrestrial="Zum Hinzufügen auswählen", boundary=True):
        prefix = "com.amazon.tv.livetv:id/"
        def n(text, ident):
            return f'<node package="com.amazon.tv.livetv" resource-id="{prefix}{ident}" text="{text}" focusable="false"/>'
        parts = [
            n("Live-TV-Quellen", "channel_management_screen_title"),
            n("Meine Listen", "pinned_list_header_text"),
            n("Lieblingssender", "orderable_row_title"),
            n("50 Sender", "orderable_row_subtitle"),
            n("Broadcast-Sender", "channel_management_station_group_category_title"),
            n("HD+", "orderable_row_title"),
            n("1049 Sender", "orderable_row_subtitle"),
            n("Terrestrische Sender", "orderable_row_title"),
            n(terrestrial, "orderable_row_subtitle"),
            n("Kabelsender", "orderable_row_title"),
            n(cable, "orderable_row_subtitle"),
        ]
        if boundary:
            parts.extend([n("Streaming-Sender", "channel_management_station_group_category_title"),
                          n("Prime Video", "orderable_row_title"),
                          n("136 Sender", "orderable_row_subtitle")])
        return "<hierarchy>" + "".join(parts) + "</hierarchy>"

    def test_real_xiaomi_broadcast_scope(self):
        from fcm_test.inventory import parse_channel_overview
        result = parse_channel_overview(self.overview(), 1523)
        self.assertEqual(result["broadcast_count"], 1049)
        self.assertEqual(result["global_displayed_total"], 1523)
        self.assertEqual(len(result["groups"]), 3)
        self.assertEqual(result["groups"][1]["state"], "not_configured")
        self.assertFalse(result["complete_inventory"])

    def test_multiple_configured_groups_and_unverified_exports(self):
        from fcm_test.inventory import parse_channel_overview
        result = parse_channel_overview(self.overview("350 Sender", "124 Sender"))
        self.assertEqual(result["broadcast_count"], 1523)
        self.assertEqual([g["state"] for g in result["groups"]], ["configured"] * 3)
        self.assertEqual([g["native_export"] for g in result["groups"]],
                         ["verified_hdplus", "unverified", "unverified"])

    def test_clipped_or_unknown_group_counts_are_not_complete(self):
        from fcm_test.inventory import parse_channel_overview
        for xml in (self.overview(boundary=False), self.overview(cable="")):
            result = parse_channel_overview(xml)
            self.assertIsNone(result["broadcast_count"])
            self.assertFalse(result["group_overview_complete"])

    def test_reject_other_screen(self):
        from fcm_test.inventory import parse_channel_overview
        with self.assertRaises(RuntimeError):
            parse_channel_overview('<hierarchy><node text="Live-TV"/></hierarchy>')

    async def test_navigation_does_not_open_scan_or_provider(self):
        import asyncio
        from unittest.mock import AsyncMock, patch
        from fcm_test.inventory import inspect_channel_overview
        manager = types.SimpleNamespace(lock=asyncio.Lock(), cancel=False,
            power_state=AsyncMock(return_value="on"), dismiss_screensaver=AsyncMock(),
            command=AsyncMock(), select=AsyncMock(),
            xml=AsyncMock(side_effect=['<hierarchy/>', self.overview()]))
        with patch("fcm_test.inventory.asyncio.sleep", new_callable=AsyncMock):
            result = await inspect_channel_overview(manager)
        self.assertEqual(result["broadcast_count"], 1049)
        self.assertEqual([call.args[0] for call in manager.select.await_args_list],
                         ["Live-TV", "Sender hinzufügen und verwalten"])



    async def test_inventory_isolates_events_and_restores_on_success_or_failure(self):
        import asyncio
        from unittest.mock import AsyncMock, Mock, patch
        from fcm_test.inventory import inspect_channel_overview
        for fail in (False, True):
            order = []
            manager = types.SimpleNamespace(lock=asyncio.Lock(), cancel=False,
                transport=types.SimpleNamespace(
                    begin_maintenance=AsyncMock(side_effect=lambda: order.append("begin")),
                    end_maintenance=Mock(side_effect=lambda: order.append("end"))),
                traffic_coordinator=types.SimpleNamespace(
                    suspend_for_maintenance=Mock(side_effect=lambda: order.append("suspend")),
                    resume_after_maintenance=Mock(side_effect=lambda: order.append("resume"))))
            async def read(m):
                self.assertTrue(m.lock.locked())
                order.append("read")
                if fail:
                    raise RuntimeError("TcpTimeoutException")
                return {"broadcast_count": 1049}
            with patch("fcm_test.inventory.read_broadcast_overview", side_effect=read) as mock:
                if fail:
                    with self.assertRaises(RuntimeError):
                        await inspect_channel_overview(manager)
                else:
                    self.assertEqual(await inspect_channel_overview(manager), {"broadcast_count":1049})
                self.assertEqual(mock.await_count, 1)
            self.assertEqual(order, ["begin","suspend","read","end","resume"])
            self.assertFalse(manager.lock.locked())

    def test_preflight_stops_partial_sync_before_native_writes(self):
        from fcm_test.inventory import parse_channel_overview, require_verified_sync_groups
        result = parse_channel_overview(self.overview())
        self.assertEqual(require_verified_sync_groups(result)["channel_count"], 1049)
        for xml in (self.overview(cable="350 Sender"), self.overview(boundary=False)):
            with self.assertRaises(RuntimeError):
                require_verified_sync_groups(parse_channel_overview(xml))

    def test_export_count_and_native_format_verified(self):
        from fcm_test.inventory import verify_broadcast_export
        group = {"label": "HD+", "channel_count": 2}
        raw = b",1,,a,ZDF HD,DAS1,1\n,2,,b,Das Erste HD,DAS1,1\n"
        self.assertEqual(verify_broadcast_export(group, raw), 2)
        for invalid in (raw.splitlines()[0], raw.replace(b",2,,", b",1,,"),
                        raw.replace(b",DAS1,1", b"")):
            with self.assertRaises(RuntimeError):
                verify_broadcast_export(group, invalid)


    async def test_native_archives_preserve_original_bytes_and_partial_attempts(self):
        from fcm_test.inventory import backup_broadcast_groups, parse_channel_overview
        from unittest.mock import AsyncMock
        overview = parse_channel_overview(self.overview("2 Sender"))
        overview["groups"][0]["channel_count"] = 1
        overview["broadcast_count"] = 3
        satellite = b",1,,a,ZDF HD,DAS1,1\n"
        cable = b",1,,a,ZDF HD,CAB,1\n,2,,b,Das Erste HD,CAB,1\n"
        data = {"native_original": {"legacy": True}}
        async def save(value):
            data.update(value)
        manager = types.SimpleNamespace(cancel=False,
            export_current=AsyncMock(side_effect=[("/storage/test/s.csv", satellite),
                                                  ("/storage/test/c.csv", cable)]),
            store=types.SimpleNamespace(async_load=AsyncMock(side_effect=lambda: dict(data)),
                                        async_save=AsyncMock(side_effect=save)))
        result = await backup_broadcast_groups(manager, overview)
        self.assertTrue(result["complete"])
        self.assertEqual(len(result["groups"]), 2)
        self.assertEqual(base64.b64decode(result["groups"][1]["base64"]), cable)
        self.assertFalse(result["groups"][1]["import_verified"])
        self.assertTrue(data["native_original"]["legacy"])
        original = data["broadcast_original"]
        manager.export_current = AsyncMock(side_effect=[("/storage/test/s2.csv", satellite),
                                                        ("/storage/test/c2.csv", b"unknown format")])
        result = await backup_broadcast_groups(manager, overview)
        self.assertFalse(result["complete"])
        self.assertIsNone(result["groups"][1]["verified_count"])
        self.assertEqual(base64.b64decode(result["groups"][1]["base64"]), b"unknown format")
        self.assertEqual(data["broadcast_original"], original)
        self.assertEqual(data["broadcast_latest"], original)


    def test_common_catalog_preserves_duplicates_and_refuses_ambiguous_matches(self):
        from fcm_test.broadcast_plan import plan_broadcast
        def group(label, raw, count):
            return {"label": label, "base64": base64.b64encode(raw).decode(),
                    "sha256": hashlib.sha256(raw).hexdigest(), "expected_count": count}
        archive = {"complete": True, "expected_count": 4, "groups": [
            group("HD+", b",1,,a,ZDF HD,DAS1,1\n,2,,b,RTL HD,DAS1,1\n", 2),
            group("Kabelsender", b",1,,a,ZDF HD,CAB,1\n,3,,c,VOX HD,CAB,1\n", 2)]}
        guide = [{"id": x.lower(), "name": x} for x in ("ZDF", "RTL", "VOX", "Unknown")]
        result = plan_broadcast(archive, guide)
        self.assertEqual(result["count"], 4)
        self.assertEqual(result["duplicate_slots"], [1])
        self.assertEqual(result["matched"], 2)
        self.assertEqual([r["status"] for r in result["entries"]],
                         ["ambiguous", "matched", "matched", "missing"])
        self.assertEqual(result["entries"][2]["station"]["group"], "Kabelsender")
        self.assertFalse(result["import_ready"])
        archive["groups"][1]["sha256"] = "bad"
        with self.assertRaises(RuntimeError):
            plan_broadcast(archive, guide)


    def test_documented_terrestrial_txt_format(self):
        from fcm_test.inventory import parse_broadcast_export
        from fcm_test.broadcast_plan import plan_broadcast
        raw = ("40;n-tv HD;8468-16385-16900\r\n"
               "44;NITRO HD;8468-16385-16901\r\n").encode()
        group = {"label": "Terrestrische Sender", "channel_count": 2}
        format_id, records = parse_broadcast_export(group, raw)
        self.assertEqual(format_id, "native_txt3")
        self.assertEqual(records[0], {"number": 40, "native_id": "8468-16385-16900", "name": "n-tv HD"})
        archive = {"complete": True, "expected_count": 2, "groups": [
            {"label": group["label"], "base64": base64.b64encode(raw).decode(),
             "sha256": hashlib.sha256(raw).hexdigest(), "expected_count": 2, "format": format_id}]}
        report = plan_broadcast(archive, [{"id": "ntv", "name": "n-tv"}])
        self.assertEqual(report["matched"], 1)
        self.assertFalse(report["import_ready"])
        for invalid in (raw.replace(b"44;", b"40;"), raw.replace(b"8468-16385-16900", b"unknown")):
            with self.assertRaises(RuntimeError):
                parse_broadcast_export(group, invalid)
        with self.assertRaises(RuntimeError):
            parse_broadcast_export({"label": "HD+", "channel_count": 2}, raw)

    async def test_native_export_discovery_includes_txt(self):
        from unittest.mock import AsyncMock
        from fcm_test.guide_sync import export_paths
        volume = "public:8,1 mounted FBEB-1A16"
        listing = "HD+_channel_order_20261208100000.csv\nTerrestrischeSender_channel_order_20231215194240.txt\nfoo.zip\nLIST_OK"
        manager = types.SimpleNamespace(command=AsyncMock(side_effect=[volume, listing]))
        paths = await export_paths(manager, all_broadcast=True)
        self.assertEqual(len(paths), 2)
        self.assertTrue(any(p.endswith(".txt") for p in paths))
        manager.command = AsyncMock(side_effect=[volume, listing])
        self.assertEqual(len(await export_paths(manager)), 1)


    def test_restore_plan_checks_all_native_fields_and_group_membership(self):
        from fcm_test.broadcast_plan import plan_broadcast_restore
        def group(label, raw, count):
            return {"label": label, "base64": base64.b64encode(raw).decode(),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "expected_count": count, "import_verified": label == "HD+"}
        sat = b",1,,a,ZDF HD,DAS1,1\n"
        dvbt = b"40;n-tv HD;8468-16385-16900\r\n"
        original = {"complete": True, "expected_count": 2, "groups": [
            group("HD+", sat, 1), group("Terrestrische Sender", dvbt, 1)]}
        current = {"complete": True, "expected_count": 2, "groups": [
            group("HD+", sat.replace(b",1,,", b",2,,"), 1),
            group("Terrestrische Sender", dvbt.replace(b"40;", b"4;"), 1)]}
        report = plan_broadcast_restore(original, current)
        self.assertTrue(report["same_inventory"])
        self.assertFalse(report["import_ready"])
        self.assertEqual(report["current_count"], 2)
        current["groups"][0] = group("HD+", sat.replace(b"DAS1,1", b"DAS1,0"), 1)
        self.assertFalse(plan_broadcast_restore(original, current)["same_inventory"])
        current["groups"][0] = group("HD+", sat, 1)
        current["groups"][1] = group("Kabelsender", dvbt, 1)
        self.assertFalse(plan_broadcast_restore(original, current)["same_inventory"])


    def test_broadcast_diagnostic_does_not_hide_partial_latest_attempt(self):
        from fcm_test.inventory import broadcast_diagnostic
        data = {"broadcast_original": {"complete": True},
                "broadcast_latest_attempt": {"complete": False, "expected_count": 3,
                    "groups": [{"label": "HD+", "expected_count": 2, "verified_count": 2,
                                "format": "native_csv7", "import_verified": True},
                               {"label": "Kabelsender", "expected_count": 1, "verified_count": None,
                                "error": "Kein nativer Senderexport sichtbar."}]}}
        report = broadcast_diagnostic(data)
        self.assertIn("Vollständige Sicherung: Nein", report)
        self.assertIn("Originalsicherung vorhanden: Ja", report)
        self.assertIn("Geprüfte Sender: 2 / 3", report)
        self.assertIn("Kabelsender: ungeprüft / 1", report)
        self.assertIn("Kein nativer Senderexport sichtbar.", report)
        self.assertEqual(broadcast_diagnostic({}), "")


    def test_experimental_native_txt_candidate_preserves_bytes_and_inventory(self):
        from fcm_test.broadcast_experimental import candidate_for, compare_native
        group = {"label": "Terrestrische Sender", "channel_count": 3}
        raw = b"\xef\xbb\xbf40;n-tv HD;8468-16385-16900\r\n44;NITRO HD;8468-16385-16901\r\n50;ZDF HD;8468-16385-16902\r\n"
        result, matched = candidate_for(group, raw, [{"name": "ZDF"}, {"name": "n-tv"}])
        self.assertEqual(matched, 2)
        self.assertEqual(result, b"\xef\xbb\xbf1;ZDF HD;8468-16385-16902\r\n2;n-tv HD;8468-16385-16900\r\n40;NITRO HD;8468-16385-16901\r\n")
        self.assertTrue(compare_native(group, raw, result, True))
        self.assertFalse(compare_native(group, raw, result))
        self.assertTrue(compare_native(group, result, result))
        self.assertFalse(compare_native(group, result, result.replace(b"NITRO HD", b"OTHER HD"), True))
        from fcm_test.tuning import verified_rows
        with self.assertRaises(RuntimeError):
            verified_rows({"broadcast_experimental_active": True})


    async def test_experimental_tuning_uses_only_checked_snapshot(self):
        from fcm_test.broadcast_experimental import save_tuning_snapshot
        from fcm_test.tuning import resolve_channel, verified_rows
        from unittest.mock import AsyncMock
        raw = b"40;n-tv HD;8468-16385-16900\r\n44;ZDF HD;8468-16385-16901\r\n"
        data = {"broadcast_experimental_active": True}
        async def save(value):
            data.update(value)
        manager = types.SimpleNamespace(store=types.SimpleNamespace(
            async_load=AsyncMock(side_effect=lambda: dict(data)), async_save=AsyncMock(side_effect=save)))
        await save_tuning_snapshot(manager, {"label": "Terrestrische Sender", "channel_count": 2},
                                   raw, "/storage/test/list.txt")
        self.assertEqual(resolve_channel(data, {"name": "ZDF"}), (44, "ZDF HD"))
        self.assertEqual(resolve_channel(data, {"name": "n-tv"}), (40, "n-tv HD"))
        data["broadcast_tuning"]["sha256"] = "bad"
        with self.assertRaises(RuntimeError):
            verified_rows(data)
        data.pop("broadcast_tuning")
        with self.assertRaises(RuntimeError):
            verified_rows(data)


    def test_global_plan_keeps_native_group_files_and_all_stations(self):
        from fcm_test.broadcast_plan import plan_broadcast, plan_native_targets
        def group(label, raw, count):
            return {"label": label, "base64": base64.b64encode(raw).decode(),
                    "sha256": hashlib.sha256(raw).hexdigest(), "expected_count": count}
        archive = {"complete": True, "expected_count": 4, "groups": [
            group("HD+", b",1,,a,ZDF HD,DAS1,1\n,2,,b,RTL HD,DAS1,1\n", 2),
            group("Terrestrische Sender", b"1;VOX HD;8468-16385-16900\r\n2;NITRO HD;8468-16385-16901\r\n", 2)]}
        guide = [{"id": x.lower(), "name": x} for x in ("VOX", "ZDF")]
        preview = plan_broadcast(archive, guide)
        result = plan_native_targets(archive, preview)
        self.assertEqual(result["count"], 4)
        self.assertEqual(result["matched"], 2)
        self.assertEqual(result["numbering_model"], "hypothetical_global")
        self.assertFalse(result["import_ready"])
        files = {f["group"]: base64.b64decode(f["candidate_base64"]) for f in result["groups"]}
        self.assertEqual(files["HD+"], b",2,,a,ZDF HD,DAS1,1\n,3,,b,RTL HD,DAS1,1\n")
        self.assertEqual(files["Terrestrische Sender"], b"1;VOX HD;8468-16385-16900\r\n4;NITRO HD;8468-16385-16901\r\n")


class ProgrammeNumberTests(unittest.IsolatedAsyncioTestCase):
    async def test_numeric_box_reflects_observed_position_and_uses_verified_slots(self):
        import asyncio
        from unittest.mock import AsyncMock, patch
        # Minimal HA entity stubs for the custom platform lifecycle.
        components = types.ModuleType("homeassistant.components")
        number_module = types.ModuleType("homeassistant.components.number")
        helpers = types.ModuleType("homeassistant.helpers")
        entity_module = types.ModuleType("homeassistant.helpers.entity")
        class Entity:
            async def async_added_to_hass(self):
                pass
            async def async_will_remove_from_hass(self):
                pass
            def async_write_ha_state(self):
                pass
        number_module.NumberEntity = Entity
        number_module.NumberMode = types.SimpleNamespace(BOX='box')
        entity_module.DeviceInfo = dict
        modules = {"homeassistant.components": components,
                   "homeassistant.components.number": number_module,
                   "homeassistant.helpers": helpers,
                   "homeassistant.helpers.entity": entity_module}
        with patch.dict(sys.modules, modules):
            from fcm_test.number import ProgrammeNumber
            raw = b",1,,a,Das Erste HD,DAS1,1\n,6,,b,ZDF HD,DAS1,1\n,1049,,c,Other,DAS1,1\n"
            digest = hashlib.sha256(raw).hexdigest()
            data = {"staged": {"sha256": digest}, "last_verification": {
                "verified": True, "sha256": digest, "expected_sha256": digest,
                "actual_base64": base64.b64encode(raw).decode()}}
            manager = types.SimpleNamespace(lock=asyncio.Lock(), cancel=False,
                store=types.SimpleNamespace(async_load=AsyncMock(return_value=data)),
                command=AsyncMock(return_value="SENT"))
            entity = ProgrammeNumber(types.SimpleNamespace(entry_id="test"), manager)
            await entity.refresh(write=False)
            self.assertIsNone(entity._attr_native_value)
            self.assertEqual(entity._attr_mode, "box")
            self.assertEqual(entity._attr_native_step, 1)
            self.assertEqual(entity._attr_native_min_value, 1)
            self.assertEqual(entity._attr_native_max_value, 1049)
            self.assertTrue(entity._attr_available)
            manager.command.assert_not_awaited()
            await entity.async_added_to_hass()
            self.assertEqual(manager.programme_refresh, entity.refresh)
            entity.apply_playback({"status": "live_tv", "number": 1049})
            self.assertEqual(entity._attr_native_value, 1049)
            manager.command.assert_not_awaited()
            await entity.async_set_native_value(6.0)
            self.assertEqual(entity._attr_native_value, 1049)
            manager.command.assert_awaited_once()
            entity.apply_playback({"status": "live_tv", "number": 6})
            self.assertEqual(entity._attr_native_value, 6)
            manager.command.assert_awaited_once()
            entity.apply_playback({"status": "off"})
            self.assertIsNone(entity._attr_native_value)
            for invalid in (7, 6.5, 0, float("nan"), True):
                with self.assertRaises(RuntimeError):
                    await entity.async_set_native_value(invalid)
            manager.command.assert_awaited_once()
            manager.store.async_load.return_value = {}
            await entity.refresh()
            self.assertFalse(entity._attr_available)
            self.assertIsNone(entity._attr_native_value)
            manager.command.assert_awaited_once()
            await entity.async_will_remove_from_hass()
            self.assertIsNone(manager.programme_refresh)
            self.assertIsNone(manager.programme_observed)


class DirectTransportTests(unittest.IsolatedAsyncioTestCase):
    def test_exact_interface_mac_and_magic_packet(self):
        from fcm_test.transport import interface_mac, validated_host
        from wakeonlan import create_magic_packet
        data = ("2: eth0 inet 192.168.178.85/24 scope global eth0\n"
                "3: wlan0 inet 192.168.178.86/24 scope global wlan0\n"
                "2: eth0: <UP> mtu 1500 link/ether 02:11:22:33:44:55 brd ff:ff:ff:ff:ff:ff\n"
                "3: wlan0: <UP> mtu 1500 link/ether 04:11:22:33:44:66 brd ff:ff:ff:ff:ff:ff")
        self.assertEqual(interface_mac("192.168.178.85", data), "02:11:22:33:44:55")
        self.assertIsNone(interface_mac("192.168.178.99", data))
        self.assertEqual(create_magic_packet("02:11:22:33:44:55"),
                         b"\xff"*6 + bytes.fromhex("021122334455")*16)
        self.assertEqual(validated_host(" 192.168.178.85 "), "192.168.178.85")
        for value in ("127.0.0.1", "224.1.1.1", "0.0.0.0", "bad"):
            with self.assertRaises(ValueError):
                validated_host(value)

    async def test_command_does_not_repeat_failed_mutation(self):
        from unittest.mock import AsyncMock
        from fcm_test.transport import DirectADB
        transport = DirectADB(types.SimpleNamespace(), "192.168.178.85")
        device = types.SimpleNamespace(available=True, shell=AsyncMock(side_effect=OSError()),
                                       close=AsyncMock())
        transport.device = device
        with self.assertRaises(RuntimeError):
            await transport.command("input keyevent 23")
        device.shell.assert_awaited_once()
        device.close.assert_awaited_once()
        self.assertIsNone(transport.device)

    async def test_discovery_uses_exact_mac(self):
        from unittest.mock import AsyncMock
        from fcm_test.transport import DirectADB
        hass = types.SimpleNamespace(async_add_executor_job=AsyncMock())
        transport = DirectADB(hass, "192.168.178.85")
        transport.command = AsyncMock(return_value="FCM_ADB_OK\nXiaomi\nL75MB-FPEU\nFCM_NETWORK\n"
            "2: eth0 inet 192.168.178.85/24 scope global eth0\n"
            "2: eth0: <UP> mtu 1500 link/ether 02:11:22:33:44:55 brd ff:ff:ff:ff:ff:ff\n")
        result = await transport.discover()
        self.assertEqual(result["mac"], "02:11:22:33:44:55")
        self.assertEqual(result["model"], "L75MB-FPEU")
        hass.async_add_executor_job.assert_not_awaited()


class MaintenanceOperationTests(unittest.IsolatedAsyncioTestCase):
    async def test_sync_and_cancel_only(self):
        import asyncio
        from unittest.mock import AsyncMock, Mock
        from fcm_test.operations import run_operation
        manager = types.SimpleNamespace(lock=asyncio.Lock(), cancel=True,
            synchronize=AsyncMock(), programme_refresh=AsyncMock(), notify=Mock())
        await run_operation(manager, "transfer")
        manager.synchronize.assert_awaited_once_with(original=False)
        self.assertFalse(manager.cancel)
        for retired in ("original", "diagnose_csv"):
            with self.assertRaises(RuntimeError):
                await run_operation(manager, retired)
        async with manager.lock:
            await run_operation(manager, "cancel")
            self.assertTrue(manager.cancel)
            with self.assertRaises(RuntimeError):
                await run_operation(manager, "transfer")
        self.assertEqual(manager.synchronize.await_count, 1)
        self.assertEqual(manager.programme_refresh.await_count, 1)

    async def test_compact_migration_and_invalidated_mapping(self):
        from unittest.mock import AsyncMock
        from fcm_test.tuning import migrate_sender_map, verified_rows, resolve_channel
        legacy = TuningTests().data()
        legacy["native_original"] = {"base64": "existing backup"}
        store = types.SimpleNamespace(async_load=AsyncMock(return_value=legacy),
                                      async_save=AsyncMock())
        await migrate_sender_map(store)
        store.async_save.assert_awaited_once()
        data = store.async_save.await_args.args[0]
        self.assertEqual(resolve_channel(data, {"name": "ZDF"}), (2, "ZDF HD"))
        self.assertEqual(data["native_original"], {"base64": "existing backup"})
        data["sender_map"]["records"][0][0] = 99
        with self.assertRaises(RuntimeError):
            verified_rows(data)
        data["sender_map"] = {"verified": False}
        with self.assertRaises(RuntimeError):
            verified_rows(data)
        store.async_save.reset_mock()
        await migrate_sender_map(store)
        store.async_save.assert_not_awaited()

    async def test_error_still_refreshes_and_releases_lock(self):
        import asyncio
        from unittest.mock import AsyncMock, Mock
        from fcm_test.operations import run_operation
        manager = types.SimpleNamespace(lock=asyncio.Lock(), cancel=False,
            synchronize=AsyncMock(side_effect=RuntimeError("test failure")),
            programme_refresh=AsyncMock(), notify=Mock())
        with self.assertRaises(RuntimeError):
            await run_operation(manager, "transfer")
        manager.programme_refresh.assert_awaited_once()
        manager.notify.assert_called_once()
        self.assertFalse(manager.lock.locked())

    def test_device_buttons_and_legacy_cleanup(self):
        import ast
        root = Path(__file__).resolve().parents[1] / "custom_components/firetv_channel_manager"
        source = (root / "button.py").read_text()
        self.assertIn('ManagerButton(entry, manager, "transfer")', source)
        self.assertIn("for kind in REMOTE_KEYS", source)
        self.assertNotIn('("cancel", "transfer", "original", "diagnose_csv")', source)
        init = (root / "__init__.py").read_text()
        self.assertIn("'cancel', 'original', 'diagnose_csv'", init)
        for service in ("cancel_sync", "synchronize"):
            self.assertIn('"' + service + '"', init)
            self.assertIn(service + ":", (root / "services.yaml").read_text())
        for service in ("restore_original", "diagnose", "usb_list", "usb_delete", "usb_cleanup"):
            self.assertNotIn("\n" + service + ":", (root / "services.yaml").read_text())
        self.assertNotIn("class USBButton", source)
        self.assertNotIn("async_register_management_panel", init)


class PlaybackProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_probe_is_read_only_and_validates_sections(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.playback import inspect_playback, parse_probe, COMMAND
        raw = ("FCM_POWER\nmWakefulness=Awake\nFCM_ACTIVITY\n"
               "com.amazon.tv.livetv/.TvChannelsPlayerActivity\nFCM_TUNER\n"
               "inputId: com.vewd.core.tis/.SatelliteHbbTvInputService\n"
               "FCM_MEDIA\nmetadata: unknown\nFCM_TUNE_EVENTS\n"
               "StationTuner: Tune to ZDF HD\nFCM_END\n")
        manager = types.SimpleNamespace(lock=asyncio.Lock(), command=AsyncMock(return_value=raw),
                                        store=types.SimpleNamespace(async_load=AsyncMock(return_value={})))
        result = await inspect_playback(manager)
        self.assertIn("ZDF HD", result["tune_events"])
        self.assertIn("SatelliteHbbTvInputService", result["tuner"])
        self.assertEqual(manager.command.await_count, 2)
        self.assertEqual(manager.command.await_args_list[0].args, (COMMAND,))
        self.assertIn("parsed_result", result)
        for forbidden in ("input keyevent", "am start", "logcat -c", "content update"):
            self.assertNotIn(forbidden, COMMAND)
        with self.assertRaises(RuntimeError):
            parse_probe(raw.replace("FCM_END", ""))
        async with manager.lock:
            with self.assertRaises(RuntimeError):
                await inspect_playback(manager)


class CurrentChannelTrackerTests(unittest.TestCase):
    def sections(self, event="", clock="1796749200", session="abc", activity=None, power="Awake"):
        return {"power": "mWakefulness=" + power,
                "activity": activity if activity is not None else "mResumedActivity: ActivityRecord{ com.amazon.tv.livetv/.TvChannelsPlayerActivity }",
                "tuner": "android.os.Binder@a: com.android.server.tv.TvInputManagerService$SessionState@abc\n"
                         "inputId: com.vewd.core.tis/.SatelliteHbbTvInputService\n"
                         "sessionId: " + session + "\ncallingPid: 123\nsessionToken: android.os.Binder@a\n"
                         "mainSessionToken: android.os.Binder@a",
                "media": clock + "\n123", "tune_events": event}

    def test_recent_tuner_event_and_no_stale_cross_session(self):
        from fcm_test.playback import PlaybackTracker
        tracker = PlaybackTracker()
        rows = [["", "2", "", "a", "ZDF HD", "", ""], ["", "3", "", "b", "RTL HD", "", ""]]
        event = "1796749199.500 123 456 I StationTuner: Tune to ZDF HD"
        result = tracker.update(self.sections(event), rows)
        self.assertEqual(result["name"], "ZDF HD")
        self.assertEqual(result["number"], 2)
        self.assertEqual(result["source"], "tuner_reported_selection")
        self.assertEqual(tracker.update(self.sections(event, clock="1796749260"), rows)["name"], "ZDF HD")
        event2 = "1796749261.000 123 456 I StationTuner: Tune to RTL HD"
        self.assertEqual(tracker.update(self.sections(event2, clock="1796749262"), rows)["name"], "RTL HD")
        self.assertIsNone(tracker.update(self.sections(event2, clock="1796749320", session="new"), rows)["name"])
        self.assertIsNone(tracker.update(self.sections(event, activity="mResumedActivity: other.app/.Main"), rows)["name"])
        self.assertEqual(tracker.update(self.sections(event, power="Asleep"), rows)["status"], "off")

    def test_unknown_stale_wrong_pid_or_ambiguous_channel(self):
        from fcm_test.playback import PlaybackTracker
        row = ["", "2", "", "a", "ZDF HD", "", ""]
        for event, rows in (
            ("1796749000.000 123 456 I StationTuner: Tune to ZDF HD", [row]),
            ("1796749199.000 999 456 I StationTuner: Tune to ZDF HD", [row]),
            ("1796749199.000 123 456 I StationTuner: Tune to ZDF HD", [row, row]),
        ):
            self.assertIsNone(PlaybackTracker().update(self.sections(event), rows)["name"])

    def test_explicit_session_name_does_not_need_saved_csv(self):
        from fcm_test.playback import PlaybackTracker
        sections = self.sections()
        sections["tuner"] = sections["tuner"].replace("mainSessionToken:",
            "currentChannelName: ZDF HD\ncurrentChannelNumber: 2\nmainSessionToken:")
        result = PlaybackTracker().update(sections)
        self.assertEqual(result["name"], "ZDF HD")
        self.assertEqual(result["source"], "active_session")


class NativeTunerEventTests(CurrentChannelTrackerTests):
    def native(self, stamp="1796749199.555", name="ZDF HD", number=2, delivery="TYPE_DVB_S2"):
        # Real event format supplied by the Xiaomi Fire TV diagnostic.
        return (f"{stamp} 2158 2158 I tvsdk_HbbTvTisSession: onChannelChanged "
                "service_id=11110 description= locked=0 internal_provider_flag1=0 "
                "browsable=1 searchable=1 internal_provider_id=ccid://S-.1.1011.11110.65534.2 "
                f"video_format=VIDEO_FORMAT_1080P type={delivery} "
                'internal_provider_data={"networkId":1,"shortServiceName":"ZDF HD","signalQualityIndex":100} '
                "service_type=SERVICE_TYPE_AUDIO_VIDEO original_network_id=1 transport_stream_id=1011 "
                f"display_name={name} display_number={number}, quiet: 0, replaced null")

    def test_real_native_event_independent_of_livetv_pid_and_csv(self):
        from fcm_test.playback import PlaybackTracker, CURRENT_COMMAND
        tracker = PlaybackTracker()
        result = tracker.update(self.sections(self.native()))
        self.assertEqual(result["name"], "ZDF HD")
        self.assertEqual(result["number"], 2)
        self.assertEqual(result["service_id"], 11110)
        self.assertEqual(result["reception"], "satellite")
        self.assertEqual(result["source"], "tuner_reported_selection")
        self.assertIn("tvsdk_HbbTvTisSession.*onChannelChanged", CURRENT_COMMAND)
        self.assertEqual(tracker.update(self.sections(self.native(), clock="1796749260"))["name"], "ZDF HD")
        result = tracker.update(self.sections(self.native("1796749261.555", "RTL HD", 3), clock="1796749262"))
        self.assertEqual(result["name"], "RTL HD")
        self.assertEqual(result["number"], 3)
        self.assertIsNone(tracker.update(self.sections(self.native("1796749261.555", "RTL HD", 3), clock="1796749263", session="other"))["name"])

    def test_wrong_delivery_stale_or_invalid_native_event(self):
        from fcm_test.playback import PlaybackTracker
        for line in (self.native(delivery="TYPE_DVB_T2"),
                     self.native(stamp="1796749000.555"),
                     self.native(number=-1)):
            self.assertIsNone(PlaybackTracker().update(self.sections(line))["name"])

    def test_current_channel_lost_when_leaving_live_tv(self):
        from fcm_test.playback import PlaybackTracker
        tracker = PlaybackTracker()
        self.assertEqual(tracker.update(self.sections(self.native()))["name"], "ZDF HD")
        self.assertIsNone(tracker.update(self.sections(self.native(), activity="mResumedActivity: other.app/.Main"))["name"])
        self.assertIsNone(tracker.update(self.sections(self.native(), clock="1796749201"))["name"])


class StartupPlaybackTests(NativeTunerEventTests):
    def test_already_running_channel_from_retained_history(self):
        from fcm_test.playback import PlaybackTracker, STARTUP_COMMAND
        tracker = PlaybackTracker()
        result = tracker.update(self.sections(self.native(), clock="1796760000"), startup=True)
        self.assertEqual(result["name"], "ZDF HD")
        self.assertEqual(result["number"], 2)
        self.assertEqual(result["evidence"], "retained_tuner_event")
        self.assertGreater(result["event_age_seconds"], 10000)
        self.assertIn("logcat -d -v epoch", STARTUP_COMMAND)
        self.assertNotIn("-t 3000", STARTUP_COMMAND)
        self.assertEqual(tracker.update(self.sections("", clock="1796760015"))["name"], "ZDF HD")

    def test_startup_does_not_infer_without_active_session_or_history(self):
        from fcm_test.playback import PlaybackTracker
        self.assertIsNone(PlaybackTracker().update(self.sections("", clock="1796760000"), startup=True)["name"])
        self.assertIsNone(PlaybackTracker().update(self.sections(self.native(), power="Asleep"), startup=True)["name"])
        self.assertIsNone(PlaybackTracker().update(self.sections(self.native(), activity="mResumedActivity: other.app/.Main"), startup=True)["name"])

    def test_latest_other_delivery_prevents_replaying_old_channel(self):
        from fcm_test.playback import PlaybackTracker
        events = self.native() + "\n" + self.native("1796749250.555", delivery="TYPE_DVB_T2")
        self.assertIsNone(PlaybackTracker().update(self.sections(events, clock="1796760000"), startup=True)["name"])

    def test_retained_history_not_reused_after_session_change(self):
        from fcm_test.playback import PlaybackTracker
        tracker = PlaybackTracker()
        self.assertEqual(tracker.update(self.sections(self.native(), clock="1796760000"), startup=True)["name"], "ZDF HD")
        self.assertIsNone(tracker.update(self.sections(self.native(), clock="1796760015", session="other"), startup=True)["name"])


class IndependentProgrammeNumberTests(NativeTunerEventTests):
    def test_native_number_with_empty_missing_or_null_name(self):
        from fcm_test.playback import PlaybackTracker
        for line in (self.native(name=""), self.native(name="null"),
                     self.native().replace("display_name=ZDF HD ", "")):
            report = PlaybackTracker().update(self.sections(line))
            self.assertIsNone(report["name"])
            self.assertEqual(report["number"], 2)
            self.assertEqual(report["status"], "live_tv")

    def test_current_session_number_without_name(self):
        from fcm_test.playback import PlaybackTracker
        sections = self.sections()
        sections["tuner"] = sections["tuner"].replace(
            "mainSessionToken:", "currentChannelNumber: 8\nmainSessionToken:")
        report = PlaybackTracker().update(sections)
        self.assertIsNone(report["name"])
        self.assertEqual(report["number"], 8)
        self.assertEqual(report["source"], "active_session")

    def test_number_cleared_on_exit(self):
        from fcm_test.playback import PlaybackTracker
        tracker = PlaybackTracker()
        self.assertEqual(tracker.update(self.sections(self.native(name="")))["number"], 2)
        self.assertIsNone(tracker.update(self.sections("", power="Asleep")).get("number"))

    def test_number_only_startup_history(self):
        from fcm_test.playback import PlaybackTracker
        report = PlaybackTracker().update(self.sections(self.native(name=""), clock="1796760000"), startup=True)
        self.assertEqual(report["number"], 2)
        self.assertIsNone(report["name"])

    def test_two_sensors_use_one_coordinator(self):
        import ast
        root = Path(__file__).resolve().parents[1] / "custom_components/firetv_channel_manager"
        source = (root / "sensor.py").read_text()
        ast.parse(source)
        self.assertEqual(source.count("coordinator = PlaybackCoordinator("), 1)
        self.assertEqual(source.count("CurrentBroadcast(coordinator, entry,"), 2)
        self.assertIn('"current_channel"', source)
        self.assertIn('"current_programme"', source)
        self.assertNotIn("async def async_update(", source)


class VerifiedProgrammePositionTests(unittest.TestCase):
    def report(self, name="VOX HD", native_id="ccid://example"):
        return {"name": name, "number": 91, "native_id": native_id,
                "number_source": "native_display_number", "source": "tuner_reported_selection",
                "status": "live_tv", "reception": "satellite"}

    def test_vox_native_91_is_verified_slot_8(self):
        from fcm_test.playback import mapped_programme
        rows = [["", "8", "", "vox", "VOX HD", "", ""],
                ["", "91", "", "other", "Other HD", "", ""]]
        result = mapped_programme(self.report(), rows, list_kind="satellite")
        self.assertEqual(result["number"], 8)
        self.assertEqual(result["native_display_number"], 91)
        self.assertEqual(result["number_source"], "verified_channel_list")

    def test_native_identity_without_name(self):
        from fcm_test.playback import mapped_programme
        rows = [["", "8", "", "ccid://example", "VOX HD", "", ""]]
        result = mapped_programme(self.report(name=None), rows, list_kind="satellite")
        self.assertEqual(result["number"], 8)
        self.assertEqual(result["name"], "VOX HD")

    def test_duplicate_names_missing_list_and_wrong_reception(self):
        from fcm_test.playback import mapped_programme
        rows = [["", "8", "", "a", "VOX HD", "", ""],
                ["", "9", "", "b", "VOX HD", "", ""]]
        for candidates, kind in ((rows, "satellite"), ([], "satellite"), (rows[:1], "cable")):
            result = mapped_programme(self.report(), candidates, list_kind=kind)
            self.assertIsNone(result["number"])
            self.assertEqual(result["native_display_number"], 91)
            self.assertEqual(result["name"], "VOX HD")
        self.assertIsNone(mapped_programme(self.report(), [["", "8", "", "a", "VOX", "", ""]], list_kind="satellite")["number"])


class CurrentProgrammeTests(unittest.IsolatedAsyncioTestCase):
    def payload(self):
        return {"channels": [
            {"id": "de:vox", "name": "VOX", "programs": [
                {"title": "First Dates", "start": "2026-12-08T18:00:00+01:00", "end": "2026-12-08T19:00:00+01:00"},
                {"title": "Das perfekte Dinner", "start": "2026-12-08T19:00:00+01:00", "end": "2026-12-08T20:15:00+01:00"}]},
            {"id": "de:zdf", "name": "ZDF", "programs": []}]}

    async def test_current_epg_and_boundary_and_off(self):
        from datetime import datetime
        from unittest.mock import AsyncMock, Mock
        from fcm_test.programme import CurrentProgrammeReader
        services = types.SimpleNamespace(has_service=Mock(return_value=True), async_call=AsyncMock(return_value=self.payload()))
        reader = CurrentProgrammeReader(types.SimpleNamespace(services=services))
        report = {"name":"VOX HD","status":"live_tv","reception":"satellite"}
        first = datetime.fromisoformat("2026-12-08T18:59:50+01:00")
        self.assertEqual((await reader.read(report, now=first))["title"], "First Dates")
        self.assertEqual((await reader.read(report, now=first))["title"], "First Dates")
        self.assertEqual(services.async_call.await_count, 1)
        self.assertEqual(reader.requests, 1)
        boundary = datetime.fromisoformat("2026-12-08T19:00:00+01:00")
        self.assertEqual((await reader.read(report, now=boundary))["title"], "Das perfekte Dinner")
        self.assertEqual(services.async_call.await_count, 2)
        self.assertEqual(reader.requests, 2)
        self.assertIsNone(await reader.read({"status":"off"}, now=boundary))
        self.assertEqual(reader.requests, 2)
        self.assertIsNone(await reader.read({**report, "name":"ZDF HD"}, now=boundary))
        services.has_service.return_value = False
        self.assertIsNone(await reader.read(report, now=boundary))

    def test_ambiguous_missing_and_future_programme(self):
        from datetime import datetime
        from fcm_test.programme import select_programme
        payload = self.payload()
        now = datetime.fromisoformat("2026-12-08T18:30:00+01:00")
        self.assertIsNone(select_programme(payload, "VOX SD Extra", now))
        self.assertIsNone(select_programme(payload, "VOX HD", datetime.fromisoformat("2026-12-08T17:00:00+01:00")))
        payload["channels"].append(dict(payload["channels"][0], id="other:vox"))
        self.assertIsNone(select_programme(payload, "VOX HD", now))


class RestoredPlaybackTests(NativeTunerEventTests):
    def test_same_session_can_restore_without_log_and_new_event_wins(self):
        from fcm_test.playback import PlaybackTracker, restore_session, playback_record
        old = PlaybackTracker()
        old.update(self.sections(self.native()))
        saved = playback_record(old)
        new = PlaybackTracker()
        sections = self.sections("", clock="1796760000")
        self.assertTrue(restore_session(new, sections, saved))
        report = new.update(sections, startup=True)
        self.assertEqual(report["name"], "ZDF HD")
        self.assertEqual(report["evidence"], "restored_same_session")
        fresh = self.native("1796760001.555", "VOX HD", 91)
        report = new.update(self.sections(fresh, clock="1796760002"))
        self.assertEqual(report["name"], "VOX HD")
        self.assertNotIn("evidence", report)
        self.assertEqual(playback_record(new)["selection"]["number"], 91)

    def test_different_session_or_off_does_not_restore(self):
        from fcm_test.playback import PlaybackTracker, restore_session, playback_record
        old = PlaybackTracker()
        old.update(self.sections(self.native()))
        saved = playback_record(old)
        for sections in (self.sections("", session="different"), self.sections("", power="Asleep"),
                         self.sections("", activity="mResumedActivity: other.app/.Main")):
            self.assertFalse(restore_session(PlaybackTracker(), sections, saved))


class PlaybackReaderRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def sections(self, event="", clock="1796749200", power="Awake"):
        fixture = NativeTunerEventTests()
        return fixture.sections(event, clock=clock, power=power)

    def raw(self, sections):
        return "\n".join(line for name in ("POWER", "ACTIVITY", "TUNER", "MEDIA", "TUNE_EVENTS")
                         for line in ("FCM_" + name, sections[name.lower()])) + "\nFCM_END\n"

    async def test_real_reader_recovers_after_busy_and_restart(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.playback import PlaybackReader, PLAYBACK_CACHE
        state = {}
        async def load():
            return dict(state)
        async def save(data):
            state.clear()
            state.update(data)
        event = NativeTunerEventTests().native()
        manager = types.SimpleNamespace(lock=asyncio.Lock(),
            command=AsyncMock(return_value=self.raw(self.sections(event))),
            store=types.SimpleNamespace(async_load=load, async_save=save))
        reader = PlaybackReader(manager)
        self.assertEqual((await reader.read())["name"], "ZDF HD")
        self.assertIn(PLAYBACK_CACHE, state)
        async with manager.lock:
            self.assertEqual((await reader.read())["status"], "busy")
        manager.command.return_value = self.raw(self.sections("", clock="1796749250"))
        self.assertEqual((await reader.read())["name"], "ZDF HD")
        reader = PlaybackReader(manager)
        manager.command.return_value = self.raw(self.sections("", clock="1796749251", power=""))
        self.assertEqual((await reader.read())["status"], "unknown")
        self.assertIn(PLAYBACK_CACHE, state)
        manager.command.return_value = self.raw(self.sections("", clock="1796749252"))
        self.assertEqual((await reader.read())["name"], "ZDF HD")
        fresh = NativeTunerEventTests().native("1796749253.555", "VOX HD", 91)
        manager.command.return_value = self.raw(self.sections(fresh, clock="1796749254"))
        self.assertEqual((await reader.read())["name"], "VOX HD")
        self.assertEqual(state[PLAYBACK_CACHE]["selection"]["name"], "VOX HD")
        manager.command.return_value = self.raw(self.sections("", clock="1796749255", power="Asleep"))
        self.assertEqual((await reader.read())["status"], "off")
        self.assertNotIn(PLAYBACK_CACHE, state)


class ProgrammeAliasTests(unittest.TestCase):
    def payload(self):
        item = {"title": "Das perfekte Dinner", "start": "2026-12-08T19:00:00+01:00",
                "end": "2026-12-08T20:15:00+01:00"}
        return {"country": "de", "main_channel_ids": ["vox"], "custom_channel_ids": ["de:vox"],
                "channels": [{"id": "vox", "name": "VOX", "programs": [item]},
                             {"id": "de:vox", "source_country": "de", "source_channel_id": "vox",
                              "name": "VOX", "programs": [dict(item)]}]}

    def test_main_and_personal_alias_same_station(self):
        from datetime import datetime
        from fcm_test.programme import select_programme
        now = datetime.fromisoformat("2026-12-08T19:41:00+01:00")
        payload = self.payload()
        self.assertEqual(select_programme(payload, "VOX HD", now)["title"], "Das perfekte Dinner")
        payload["channels"][0]["programs"] = []
        self.assertEqual(select_programme(payload, "VOX HD", now)["title"], "Das perfekte Dinner")

    def test_other_country_or_conflicting_programmes_still_ambiguous(self):
        from datetime import datetime
        from fcm_test.programme import select_programme
        now = datetime.fromisoformat("2026-12-08T19:41:00+01:00")
        payload = self.payload()
        payload["channels"][1]["source_country"] = "at"
        self.assertIsNone(select_programme(payload, "VOX HD", now))
        payload = self.payload()
        payload["channels"][1]["programs"][0]["title"] = "Other programme"
        self.assertIsNone(select_programme(payload, "VOX HD", now))


class IncrementalTunerReaderTests(PlaybackReaderRecoveryTests):
    async def test_native_time_filter_keeps_all_events_after_previous_sample(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.playback import PlaybackReader, CURRENT_COMMAND, incremental_command
        from fcm_test.traffic import category
        fixture = NativeTunerEventTests()
        old = fixture.native("1796749199.500", "ZDF HD", 2)
        events = "\n".join(fixture.native(stamp, name, number) for stamp, name, number in (
            ("1796749204.100", "ProSieben HD", 90),
            ("1796749209.200", "RTL HD", 88),
            ("1796749214.300", "arte HD", 15)))
        manager = types.SimpleNamespace(lock=asyncio.Lock(), command=AsyncMock(side_effect=[
            self.raw(self.sections(old, clock="1796749200")),
            self.raw(self.sections(events, clock="1796749215")),
            self.raw(self.sections("", clock="1796749230"))]),
            store=types.SimpleNamespace(async_load=AsyncMock(return_value={}), async_save=AsyncMock()))
        reader = PlaybackReader(manager)
        self.assertEqual((await reader.read())["name"], "ZDF HD")
        self.assertEqual((await reader.read())["name"], "arte HD")
        self.assertEqual((await reader.read())["name"], "arte HD")
        self.assertEqual([c.args[0] for c in manager.command.await_args_list],
            [CURRENT_COMMAND, incremental_command(1796749200), incremental_command(1796749215)])
        self.assertIn("-t '1796749197.000' -v epoch -s tvsdk_HbbTvTisSession:I StationTuner:I",
                      incremental_command(1796749200))
        self.assertNotIn("-t 3000", incremental_command(1796749200))
        self.assertEqual(category(incremental_command(1796749200)), "playback_regular")
        self.assertEqual(category(CURRENT_COMMAND), "playback_history_or_diagnostic")

    async def test_rejected_filter_recovers_using_full_reference(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.playback import PlaybackReader, CURRENT_COMMAND, STARTUP_COMMAND, incremental_command
        fixture = NativeTunerEventTests()
        first = self.raw(self.sections(fixture.native("1796749199.500"), clock="1796749200"))
        failure = self.raw(self.sections("FCM_LOG_FAILED", clock="1796749215"))
        fresh = self.raw(self.sections(fixture.native("1796749214.500", "VOX HD", 91), clock="1796749215"))
        manager = types.SimpleNamespace(lock=asyncio.Lock(),
            command=AsyncMock(side_effect=[first, failure, fresh, failure, failure]),
            store=types.SimpleNamespace(async_load=AsyncMock(return_value={}), async_save=AsyncMock()))
        reader = PlaybackReader(manager)
        await reader.read()
        self.assertEqual((await reader.read())["name"], "VOX HD")
        self.assertEqual([c.args[0] for c in manager.command.await_args_list],
            [CURRENT_COMMAND, incremental_command(1796749200), STARTUP_COMMAND])
        with self.assertRaisesRegex(RuntimeError, "Tuner-Logabfrage"):
            await reader.read()
        self.assertTrue(reader.recover_history)
        self.assertIsNone(reader.last_device_clock)
        self.assertFalse(manager.lock.locked())

    async def test_startup_recovery_and_clock_discontinuity_use_history(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.playback import PlaybackReader, CURRENT_COMMAND, incremental_command
        first = self.raw(self.sections(NativeTunerEventTests().native("1796749199.500"), clock="1796749200"))
        backwards = self.raw(self.sections("", clock="1796749100"))
        manager = types.SimpleNamespace(lock=asyncio.Lock(),
            command=AsyncMock(side_effect=[first, backwards, backwards]),
            store=types.SimpleNamespace(async_load=AsyncMock(return_value={}), async_save=AsyncMock()))
        reader = PlaybackReader(manager)
        await reader.read()
        await reader.read()
        self.assertEqual([c.args[0] for c in manager.command.await_args_list],
            [CURRENT_COMMAND, incremental_command(1796749200), CURRENT_COMMAND])
        self.assertEqual(reader.last_device_clock, 1796749100)


class CompactStandbyTests(PlaybackReaderRecoveryTests):
    async def test_short_off_and_full_wake_preserve_mapping_and_clock(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.playback import PlaybackReader, CURRENT_COMMAND, STANDBY_COMMAND, incremental_command
        from fcm_test.traffic import category
        first = self.raw(self.sections("",clock="1796749200",power="Asleep"))
        quiet = self.raw(self.sections("",clock="1796749260",power="Asleep"))
        awake = self.raw(self.sections("",clock="1796749320"))
        full = self.raw(self.sections(NativeTunerEventTests().native("1796749319.500","VOX HD",91),clock="1796749320"))
        manager = types.SimpleNamespace(lock=asyncio.Lock(),command=AsyncMock(side_effect=[first,quiet,awake,full]),
            store=types.SimpleNamespace(async_load=AsyncMock(return_value={}),async_save=AsyncMock()))
        reader = PlaybackReader(manager)
        self.assertEqual((await reader.read(standby_only=True))["status"],"off")
        self.assertEqual((await reader.read(standby_only=True))["status"],"off")
        self.assertEqual(reader.last_confirmed_off_clock,1796749260)
        self.assertEqual((await reader.read(standby_only=True))["name"],"VOX HD")
        self.assertEqual([x.args[0] for x in manager.command.await_args_list],
                         [CURRENT_COMMAND,STANDBY_COMMAND,STANDBY_COMMAND,incremental_command(1796749260)])
        self.assertEqual(category(STANDBY_COMMAND),"power_status")
        old = len(incremental_command(1796749260).encode())
        new = len(STANDBY_COMMAND.encode())
        self.assertLess(new,old/3)
        print(f"Quiet standby command bytes: {old} -> {new}; not TCP wire bytes")

    async def test_invalid_short_sample_falls_back_without_accepting_false_off(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.playback import PlaybackReader, CURRENT_COMMAND, STANDBY_COMMAND, incremental_command
        first = self.raw(self.sections("",clock="1796749200",power="Asleep"))
        full = self.raw(self.sections(NativeTunerEventTests().native("1796749259.500","VOX HD",91),clock="1796749260"))
        for short in ("incomplete",self.raw(self.sections("",clock="1796749100",power="Asleep")),
                      self.raw(self.sections("",clock="",power="Asleep")),
                      self.raw(self.sections("",clock="1796749260",power="Asleep\nmWakefulness=Awake"))):
            manager = types.SimpleNamespace(lock=asyncio.Lock(),command=AsyncMock(side_effect=[first,short,full]),
                store=types.SimpleNamespace(async_load=AsyncMock(return_value={}),async_save=AsyncMock()))
            reader = PlaybackReader(manager)
            self.assertEqual((await reader.read(standby_only=True))["status"],"off")
            self.assertEqual((await reader.read(standby_only=True))["name"],"VOX HD")
            self.assertEqual([x.args[0] for x in manager.command.await_args_list],
                             [CURRENT_COMMAND,STANDBY_COMMAND,incremental_command(1796749200)])

    async def test_short_transport_error_is_not_replayed(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.playback import PlaybackReader, STANDBY_COMMAND
        from homeassistant.exceptions import HomeAssistantError
        first = self.raw(self.sections("",clock="1796749200",power="Asleep"))
        manager = types.SimpleNamespace(lock=asyncio.Lock(),
            command=AsyncMock(side_effect=[first,HomeAssistantError("TCP timeout")]),
            store=types.SimpleNamespace(async_load=AsyncMock(return_value={}),async_save=AsyncMock()))
        reader = PlaybackReader(manager)
        await reader.read()
        with self.assertRaisesRegex(HomeAssistantError,"TCP timeout"):
            await reader.read(standby_only=True)
        self.assertEqual(manager.command.await_count,2)
        self.assertEqual(manager.command.await_args.args[0],STANDBY_COMMAND)
        self.assertTrue(reader.recover_history)
        self.assertIsNone(reader.last_device_clock)

class StateConditionalProbeTests(unittest.TestCase):
    def test_actual_shell_skips_expensive_commands_in_standby_and_launcher(self):
        import os
        import subprocess
        import tempfile
        from pathlib import Path
        from fcm_test.playback import CURRENT_COMMAND, incremental_command, parse_probe
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            trace = directory / "trace"
            scripts = {
                "dumpsys": '#!/bin/sh\nprintf "%s\\n" "$1" >> "$TRACE"\n'
                    'case "$1" in power) echo "mWakefulness=$POWER";; '
                    'activity) echo "mResumedActivity: $ACTIVITY";; tv_input) echo "sessionStateMap:";; esac\n',
                "logcat": '#!/bin/sh\necho logcat >> "$TRACE"\n',
                "pidof": '#!/bin/sh\necho pidof >> "$TRACE"\necho 19019\n',
                "date": '#!/bin/sh\necho date >> "$TRACE"\necho 1796749200\n',
            }
            for name, body in scripts.items():
                path = directory / name
                path.write_text(body)
                path.chmod(0o755)
            for command in (CURRENT_COMMAND, incremental_command(1796749190)):
                for power, activity, expected in (
                    ("Asleep", "launcher", ["power", "date"]),
                    ("Dozing", "launcher", ["power", "date"]),
                    ("Awake", "com.amazon.tv.launcher/.Main", ["power", "activity", "date"]),
                    ("Awake", "com.amazon.tv.livetv/.TvChannelsPlayerActivity t7082",
                     ["power", "activity", "tv_input", "date", "pidof", "logcat"]),
                    ("Awake", "com.amazon.tv.livetv/.TvChannelsPlayerActivityAlias}",
                     ["power", "activity", "tv_input", "date", "pidof", "logcat"]),
                ):
                    trace.write_text("")
                    env = dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"],
                               TRACE=str(trace), POWER=power, ACTIVITY=activity)
                    raw = subprocess.check_output(["sh", "-c", command], env=env, text=True)
                    sections = parse_probe(raw)
                    self.assertEqual(trace.read_text().splitlines(), expected)
                    self.assertIn("mWakefulness=" + power, sections["power"])
                    if power != "Awake":
                        self.assertEqual(sections["tuner"], "")
                        self.assertEqual(sections["media"], "1796749200")
                        self.assertEqual(sections["tune_events"], "")


class StandbyWakeRecoveryTests(PlaybackReaderRecoveryTests):
    async def test_remote_wake_detects_native_event_older_than_thirty_seconds(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.playback import PlaybackReader, incremental_command
        fixture = NativeTunerEventTests()
        old = fixture.native("1796749199.500", "ZDF HD", 2)
        off = self.sections("", clock="1796749205", power="Asleep")
        off["media"] = "1796749205"
        new = fixture.native("1796749210.500", "VOX HD", 91)
        manager = types.SimpleNamespace(lock=asyncio.Lock(), command=AsyncMock(side_effect=[
            self.raw(self.sections(old, clock="1796749200")), self.raw(off),
            self.raw(self.sections(new, clock="1796749265"))]),
            store=types.SimpleNamespace(async_load=AsyncMock(return_value={}), async_save=AsyncMock()))
        reader = PlaybackReader(manager)
        self.assertEqual((await reader.read())["name"], "ZDF HD")
        self.assertEqual((await reader.read())["status"], "off")
        self.assertEqual((await reader.read())["name"], "VOX HD")
        self.assertEqual(manager.command.await_args_list[-1].args[0], incremental_command(1796749205))
        self.assertIsNone(reader.last_confirmed_off_clock)

    def test_stale_native_event_before_standby_is_not_reused(self):
        from fcm_test.playback import PlaybackTracker
        tracker = PlaybackTracker()
        fixture = NativeTunerEventTests()
        old = fixture.native("1796749200.500", "ZDF HD", 2)
        self.assertEqual(tracker.update(self.sections(old, clock="1796749201"))["name"], "ZDF HD")
        tracker.update(self.sections("", clock="1796749205", power="Asleep"))
        stale = fixture.native("1796749203.500", "VOX HD", 91)
        report = tracker.update(self.sections(stale, clock="1796749265"), wake_since=1796749205)
        self.assertIsNone(report["name"])
        report = tracker.update(self.sections(stale, clock="1796749210"), wake_since=1796749205)
        self.assertIsNone(report["name"])


class ProgrammeScheduleTests(unittest.IsolatedAsyncioTestCase):
    async def test_boundary_updates_without_playback_poll_and_off_cancels(self):
        import asyncio
        from datetime import datetime, timedelta
        from unittest.mock import AsyncMock, Mock
        from fcm_test.programme import ProgrammeSchedule, CurrentProgrammeReader
        services = types.SimpleNamespace(has_service=Mock(return_value=True),
            async_call=AsyncMock(return_value=CurrentProgrammeTests().payload()))
        reader = CurrentProgrammeReader(types.SimpleNamespace(services=services))
        clock = [datetime.fromisoformat("2026-12-08T18:30:00+01:00")]
        timers = {}
        def schedule_at(when, fire):
            timers[when] = fire
            return lambda: timers.pop(when, None)
        schedule = ProgrammeSchedule(reader, schedule_at=schedule_at,
            spawn=asyncio.create_task, now=lambda: clock[0])
        notify = Mock()
        schedule.notify = notify
        report = {"name":"VOX HD", "status":"live_tv", "reception":"satellite"}
        schedule.observe(report)
        await schedule.task
        self.assertEqual(schedule.current()["title"], "First Dates")
        for _ in range(10):
            clock[0] += timedelta(seconds=120)
            schedule.observe(report)
        self.assertEqual(reader.requests, 1)
        self.assertEqual(len(timers), 1)
        clock[0] = next(iter(timers))
        fire = timers.pop(clock[0])
        fire()
        await schedule.task
        self.assertEqual(schedule.current()["title"], "Das perfekte Dinner")
        self.assertEqual(schedule.timer_fires, 1)
        self.assertEqual(reader.requests, 2)
        self.assertEqual(notify.call_count, 2)
        stale = next(iter(timers.values()))
        schedule.observe({"status":"off"})
        self.assertEqual(timers, {})
        self.assertIsNone(schedule.current())
        stale()
        self.assertIsNone(schedule.task)
        self.assertEqual(reader.requests, 2)
        schedule.close()

    async def test_channel_change_cancels_pending_result_and_missing_data_retries(self):
        import asyncio
        from datetime import datetime, timedelta
        from unittest.mock import AsyncMock, Mock
        from fcm_test.programme import ProgrammeSchedule, CurrentProgrammeReader
        first_started = asyncio.Event()
        async def service(*args, **kwargs):
            if not first_started.is_set():
                first_started.set()
                await asyncio.Event().wait()
            return CurrentProgrammeTests().payload()
        services = types.SimpleNamespace(has_service=Mock(return_value=True),
                                        async_call=AsyncMock(side_effect=service))
        reader = CurrentProgrammeReader(types.SimpleNamespace(services=services))
        clock = [datetime.fromisoformat("2026-12-08T18:30:00+01:00")]
        timers = {}
        def schedule_at(when, fire):
            timers[when] = fire
            return lambda: timers.pop(when, None)
        schedule = ProgrammeSchedule(reader, schedule_at=schedule_at,
            spawn=asyncio.create_task, now=lambda: clock[0])
        schedule.observe({"name":"VOX HD", "status":"live_tv"})
        await first_started.wait()
        pending = schedule.task
        schedule.observe({"name":"ZDF HD", "status":"live_tv"})
        await asyncio.gather(pending, return_exceptions=True)
        await schedule.task
        self.assertIsNone(schedule.current())
        self.assertEqual(schedule.next_at, clock[0] + timedelta(seconds=60))
        self.assertEqual(reader.requests, 2)
        schedule.close()
        self.assertEqual(timers, {})


class ControlFollowupTests(unittest.IsolatedAsyncioTestCase):
    async def test_confirmation_stops_after_first_changed_read(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.followup import ControlFollowup
        report = {"status":"live_tv","name":"ZDF HD","number":2}
        async def refresh():
            report.update(name="VOX HD", number=8)
        f = ControlFollowup(refresh=AsyncMock(side_effect=refresh),
            observed=lambda: report, spawn=asyncio.create_task, sleep=AsyncMock())
        f.request(kind="number",number=8,name="VOX HD")
        await f.task
        self.assertEqual((f.requests,f.reads,f.confirmed,f.expired),(1,1,1,0))
        f.close()

    async def test_waiting_confirmation_can_be_satisfied_by_event(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.followup import ControlFollowup
        report = {"status":"live_tv","name":"ZDF HD","number":2}
        refresh = AsyncMock()
        waiting, release = asyncio.Event(), asyncio.Event()
        async def guarded(predicate):
            waiting.set()
            await release.wait()
            if not predicate():
                return False
            await refresh()
            return True
        f = ControlFollowup(refresh=refresh,refresh_if=guarded,
            observed=lambda:report,spawn=asyncio.create_task,sleep=AsyncMock())
        f.request(kind="number",number=8,name="VOX HD")
        await waiting.wait()
        report.update(name="VOX HD",number=8)
        release.set()
        await f.task
        self.assertEqual((f.requests,f.reads,f.confirmed,f.expired),(1,0,1,0))
        refresh.assert_not_awaited()

    async def test_superseded_queued_control_is_not_dispatched(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.followup import ControlFollowup
        report = {"status":"live_tv","name":"ZDF HD","number":2}
        queued, release = asyncio.Event(), asyncio.Event()
        dispatches = []
        async def guarded(predicate):
            if not queued.is_set():
                queued.set()
                await release.wait()
            if not predicate():
                return False
            dispatches.append("read")
            report.update(name="VOX HD",number=8)
            return True
        f = ControlFollowup(refresh=AsyncMock(),refresh_if=guarded,
            observed=lambda:report,spawn=asyncio.create_task,sleep=AsyncMock())
        f.request(kind="number",number=3,name="RTL HD")
        await queued.wait()
        worker = f.task
        f.request(kind="number",number=8,name="VOX HD")
        release.set()
        await worker
        self.assertEqual(dispatches,["read"])
        self.assertEqual((f.requests,f.reads,f.confirmed,f.expired),(2,1,1,0))

    async def test_queued_control_expires_without_late_read(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.followup import ControlFollowup, DEADLINE_SECONDS
        report = {"status":"live_tv","name":"ZDF HD","number":2}
        now = [0.0]
        async def guarded(predicate):
            now[0] = DEADLINE_SECONDS + 1
            self.assertFalse(predicate())
            return False
        refresh = AsyncMock()
        f = ControlFollowup(refresh=refresh,refresh_if=guarded,
            observed=lambda:report,spawn=asyncio.create_task,
            sleep=AsyncMock(),clock=lambda:now[0])
        f.request(kind="channel_up")
        await f.task
        self.assertEqual((f.requests,f.reads,f.confirmed,f.expired),(1,0,0,1))
        refresh.assert_not_awaited()

    async def test_no_confirmation_is_bounded_and_never_resends(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.followup import ControlFollowup
        report = {"status":"live_tv","name":"ZDF HD","number":2}
        refresh = AsyncMock()
        f = ControlFollowup(refresh=refresh, observed=lambda: report,
                            spawn=asyncio.create_task, sleep=AsyncMock())
        f.request(kind="channel_up")
        await f.task
        self.assertEqual((f.reads,f.confirmed,f.expired),(4,0,1))
        self.assertEqual(refresh.await_count,4)
        f.close()

    async def test_new_request_does_not_cancel_inflight_read(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.followup import ControlFollowup
        report = {"status":"live_tv","name":"ZDF HD","number":2}
        entered, finish = asyncio.Event(), asyncio.Event()
        async def refresh():
            if not entered.is_set():
                entered.set()
                await finish.wait()
                report.update(name="RTL HD",number=3)
            else:
                report.update(name="VOX HD",number=8)
        f = ControlFollowup(refresh=refresh,observed=lambda:report,
                            spawn=asyncio.create_task,sleep=AsyncMock())
        f.request(kind="number",number=3,name="RTL HD")
        await entered.wait()
        worker=f.task
        f.request(kind="number",number=8,name="VOX HD")
        self.assertIs(f.task,worker)
        self.assertFalse(worker.cancelled())
        finish.set()
        await worker
        self.assertEqual((f.requests,f.reads,f.confirmed,f.expired),(2,2,1,0))
        f.close()

    async def test_audio_does_not_request_followup_and_channel_releases_lock(self):
        import asyncio
        from unittest.mock import AsyncMock, Mock
        from fcm_test.controls import press_remote_key
        manager=types.SimpleNamespace(lock=asyncio.Lock(),remote_https=AsyncMock(return_value=True),
            power_state=AsyncMock(return_value="on"),command=AsyncMock(return_value="SENT"))
        def request(**kwargs):
            self.assertFalse(manager.lock.locked())
        manager.channel_followup=Mock(side_effect=request)
        await press_remote_key(manager,"volume_up")
        manager.channel_followup.assert_not_called()
        manager.command.assert_not_awaited()
        await press_remote_key(manager,"channel_up")
        manager.channel_followup.assert_called_once_with(kind="channel_up")


class VirtualUSBTests(unittest.IsolatedAsyncioTestCase):
    def manager(self, states, activation="FCM_STORAGE_OK"):
        import asyncio
        from unittest.mock import AsyncMock
        states = iter(states)
        current = None
        async def command(cmd):
            nonlocal current
            if cmd.startswith("getprop "):
                current = next(states)
                value = current[0]
            elif cmd.startswith("sm list-disks"):
                value = current[1]
            elif cmd.startswith("sm list-volumes"):
                value = current[2]
            elif cmd == "sm set-virtual-disk true && echo FCM_STORAGE_OK":
                return activation
            else:
                raise AssertionError(cmd)
            return value + "\nFCM_STORAGE_OK" if value else "FCM_STORAGE_OK"
        return types.SimpleNamespace(lock=asyncio.Lock(), command=AsyncMock(side_effect=command))

    async def test_status_is_read_only(self):
        from fcm_test.usb import usb_provision
        m = self.manager([("true","disk:7,0","public:7,1 mounted ABCD-1234")])
        r = await usb_provision(m)
        self.assertEqual(r["mounted_public"],["ABCD-1234"])
        self.assertEqual(m.command.await_count,3)

    async def test_creation_once_and_mount(self):
        from unittest.mock import AsyncMock, patch
        from fcm_test.usb import usb_provision
        m = self.manager([("","","private mounted null"),("true","disk:7,0","public:7,1 mounted ABCD-1234")])
        with patch("fcm_test.usb.asyncio.sleep",new_callable=AsyncMock):
            r = await usb_provision(m,create=True)
        self.assertEqual(r["status"],"mounted")
        self.assertEqual(sum("set-virtual-disk" in c.args[0] for c in m.command.await_args_list),1)

    async def test_existing_public_never_changes_disk(self):
        from fcm_test.usb import usb_provision
        m = self.manager([("","disk:8,0","public:8,1 mounted ABCD-1234")])
        r = await usb_provision(m,create=True)
        self.assertFalse(r["changed"])
        self.assertEqual(m.command.await_count,3)

    async def test_existing_unmounted_disk_is_protected(self):
        from fcm_test.usb import usb_provision
        m = self.manager([("","disk:8,0","public:8,1 unmounted null")])
        with self.assertRaises(RuntimeError):
            await usb_provision(m,create=True)
        self.assertEqual(m.command.await_count,3)

    async def test_enabled_disk_not_reset(self):
        from fcm_test.usb import usb_provision
        m = self.manager([("true","disk:7,0","public:7,1 unmounted null")])
        r = await usb_provision(m,create=True)
        self.assertFalse(r["changed"])
        self.assertEqual(m.command.await_count,3)

    async def test_failed_activation_not_replayed(self):
        from fcm_test.usb import usb_provision
        m = self.manager([("","","private mounted null")],activation="error")
        with self.assertRaises(RuntimeError):
            await usb_provision(m,create=True)
        self.assertEqual(m.command.await_count,4)

    async def test_unconfirmed_mount_does_not_format(self):
        from unittest.mock import AsyncMock, patch
        from fcm_test.usb import usb_provision
        m = self.manager([("","","private mounted null")]+[("true","disk:7,0","public:7,1 unmounted null")]*5)
        with patch("fcm_test.usb.asyncio.sleep",new_callable=AsyncMock):
            r = await usb_provision(m,create=True)
        self.assertEqual(r["status"],"enabled_mount_unconfirmed")
        self.assertEqual(m.command.await_count,19)


    async def test_private_diagnostics_detect_primary_and_app_paths(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.usb import usb_provision
        uuid = "c9a252c2-385b-49cb-a609-07a96576ef4c"
        replies = ["true", "disk:7,8",
                   "private mounted null\nemulated;0 mounted null\nprivate:7,10 mounted " + uuid + "\nemulated:7,10;0 unmounted null",
                   uuid, "package:/mnt/expand/" + uuid + "/app/example/base.apk=example\npackage:/data/app/other/base.apk=other",
                   "DiskInfo{disk:7,8}", "/data/misc/vold/virtual_disk"]
        m = types.SimpleNamespace(lock=asyncio.Lock(), command=AsyncMock(
            side_effect=[v + "\nFCM_STORAGE_OK" for v in replies]))
        r = await usb_provision(m)
        self.assertEqual(r["private_uuids"], [uuid])
        self.assertTrue(r["primary_on_private"])
        self.assertEqual(len(r["packages_on_private"]), 1)
        self.assertFalse(r["safe_to_format"])
        self.assertTrue(r["virtual_disk_identity"])
        self.assertEqual(m.command.await_count, 7)

    async def test_private_diagnostics_missing_evidence_never_allows_format(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.usb import usb_provision
        uuid = "c9a252c2-385b-49cb-a609-07a96576ef4c"
        m = types.SimpleNamespace(lock=asyncio.Lock(), command=AsyncMock(side_effect=[
            "true\nFCM_STORAGE_OK", "disk:7,8\nFCM_STORAGE_OK",
            "private:7,10 mounted " + uuid + "\nFCM_STORAGE_OK",
            "Permission denied", OSError("unavailable"), "Permission denied"]))
        r = await usb_provision(m)
        self.assertIsNone(r["primary_on_private"])
        self.assertIsNone(r["packages_on_private"])
        self.assertIsNone(r["mount_details"])
        self.assertFalse(r["safe_to_format"])

    async def test_private_diagnostics_no_apps_is_not_proof_of_empty_disk(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.usb import usb_provision
        uuid = "c9a252c2-385b-49cb-a609-07a96576ef4c"
        replies = ["true", "disk:7,8", "private:7,10 mounted " + uuid,
                   "null", "package:/data/app/other/base.apk=other", "DiskInfo{disk:7,8}"]
        m = types.SimpleNamespace(lock=asyncio.Lock(), command=AsyncMock(
            side_effect=[v + "\nFCM_STORAGE_OK" for v in replies]))
        r = await usb_provision(m)
        self.assertFalse(r["primary_on_private"])
        self.assertEqual(r["packages_on_private"], [])
        self.assertFalse(r["safe_to_format"])


    async def test_virtual_identity_rejects_other_backing_file(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.usb import usb_provision
        uuid = "c9a252c2-385b-49cb-a609-07a96576ef4c"
        replies = ["true", "disk:7,8", "private:7,10 mounted " + uuid,
                   "null", "package:/data/app/example/base.apk=example",
                   "DiskInfo{disk:7,8}", "/data/local/tmp/other.img"]
        m = types.SimpleNamespace(lock=asyncio.Lock(), command=AsyncMock(
            side_effect=[v + "\nFCM_STORAGE_OK" for v in replies]))
        r = await usb_provision(m)
        self.assertIs(r["virtual_disk_identity"], False)
        self.assertFalse(r["safe_to_format"])
        self.assertEqual(m.command.await_args.args[0],
                         "cat /sys/dev/block/7:8/loop/backing_file && echo FCM_STORAGE_OK")

    async def test_virtual_identity_unavailable_remains_unknown(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.usb import usb_provision
        uuid = "c9a252c2-385b-49cb-a609-07a96576ef4c"
        replies = ["true", "disk:7,8", "private:7,10 mounted " + uuid,
                   "null", "package:/data/app/example/base.apk=example",
                   "DiskInfo{disk:7,8}"]
        m = types.SimpleNamespace(lock=asyncio.Lock(), command=AsyncMock(
            side_effect=[v + "\nFCM_STORAGE_OK" for v in replies] + ["Permission denied"]))
        r = await usb_provision(m)
        self.assertIsNone(r["virtual_disk_identity"])
        self.assertFalse(r["safe_to_format"])


    def conversion_manager(self, *, primary="null", packages="package:/data/app/example/base.apk=example",
                           backing="/data/misc/vold/virtual_disk", changed=False, activation="FCM_STORAGE_OK"):
        import asyncio
        from unittest.mock import AsyncMock
        uuid = "c9a252c2-385b-49cb-a609-07a96576ef4c"
        initial = "private mounted null\nprivate:7,10 mounted " + uuid
        count = 0
        converted = False
        async def command(cmd):
            nonlocal count, converted
            if cmd.startswith("getprop "):
                count += 1
                value = "true"
            elif cmd.startswith("sm list-disks"):
                value = "disk:8,0" if changed and count > 1 else "disk:7,8"
            elif cmd.startswith("sm list-volumes"):
                value = "private mounted null\npublic:7,9 mounted ABCD-1234" if converted else initial
            elif cmd.startswith("sm get-primary"):
                value = primary
            elif cmd.startswith("pm list packages"):
                value = packages
            elif cmd.startswith("dumpsys mount"):
                value = "DiskInfo{disk:7,8}"
            elif cmd.startswith("cat /sys/dev/block/"):
                value = backing
            elif "sm partition" in cmd:
                self.assertIn("sm partition disk:7,8 public", cmd)
                self.assertIn("/sys/dev/block/7:8/loop/backing_file", cmd)
                converted = activation == "FCM_STORAGE_OK"
                return activation
            elif cmd.startswith("test -d /storage/ABCD-1234"):
                return "FCM_STORAGE_OK"
            else:
                raise AssertionError(cmd)
            return value + "\nFCM_STORAGE_OK"
        return types.SimpleNamespace(lock=asyncio.Lock(), command=AsyncMock(side_effect=command)), uuid

    async def test_conversion_requires_exact_uuid_and_explicit_loss_acceptance(self):
        from fcm_test.usb import usb_provision
        for wrong_uuid, accepted in ((True, True), (False, False)):
            m, uuid = self.conversion_manager()
            r = await usb_provision(m, create=True, confirm_uuid="wrong" if wrong_uuid else uuid,
                                    accept_data_loss=accepted)
            self.assertEqual(r["status"], "conversion_blocked")
            self.assertFalse(any("sm partition" in c.args[0] for c in m.command.await_args_list))

    async def test_conversion_blocks_primary_apps_and_wrong_backing(self):
        from fcm_test.usb import usb_provision
        uuid = "c9a252c2-385b-49cb-a609-07a96576ef4c"
        for kwargs in ({"primary":uuid}, {"packages":"package:/mnt/expand/"+uuid+"/app/a/base.apk=a"},
                       {"backing":"/data/local/tmp/other.img"}, {"primary":"unknown"}):
            m, uuid = self.conversion_manager(**kwargs)
            r = await usb_provision(m, create=True, confirm_uuid=uuid, accept_data_loss=True)
            self.assertFalse(r["conversion_eligible"])
            self.assertFalse(any("sm partition" in c.args[0] for c in m.command.await_args_list))

    async def test_conversion_rechecks_inventory_before_partition(self):
        from fcm_test.usb import usb_provision
        m, uuid = self.conversion_manager(changed=True)
        with self.assertRaises(RuntimeError):
            await usb_provision(m, create=True, confirm_uuid=uuid, accept_data_loss=True)
        self.assertFalse(any("sm partition" in c.args[0] for c in m.command.await_args_list))

    async def test_conversion_verifies_public_mount_and_dispatches_once(self):
        from unittest.mock import AsyncMock, patch
        from fcm_test.usb import usb_provision
        m, uuid = self.conversion_manager()
        with patch("fcm_test.usb.asyncio.sleep", new_callable=AsyncMock):
            r = await usb_provision(m, create=True, confirm_uuid=uuid, accept_data_loss=True)
        self.assertEqual(r["status"], "converted")
        self.assertEqual(r["volume"], "/storage/ABCD-1234")
        self.assertEqual(sum("sm partition" in c.args[0] for c in m.command.await_args_list), 1)

    async def test_conversion_failed_dispatch_not_replayed(self):
        from fcm_test.usb import usb_provision
        m, uuid = self.conversion_manager(activation="error")
        with self.assertRaises(RuntimeError):
            await usb_provision(m, create=True, confirm_uuid=uuid, accept_data_loss=True)
        self.assertEqual(sum("sm partition" in c.args[0] for c in m.command.await_args_list), 1)


    def xiaomi_mount_report(self):
        uuid = "c9a252c2-385b-49cb-a609-07a96576ef4c"
        return {"virtual_enabled":"true", "disks":"disk:7,8",
                "private_uuids":[uuid],
                "volumes":"private mounted null\nemulated;0 mounted null\nprivate:7,10 mounted "+uuid+"\nemulated:7,10;0 unmounted null",
                "mount_details":("Disks:\n  DiskInfo{disk:7,8}:\n"
                    "    flags=ADOPTABLE|SD size=536870912 label=Virtual \n"
                    "    sysPath=/sys/virtual \n\nVolumes:\n"
                    "  VolumeInfo{emulated;0}:\n"
                    "    type=EMULATED diskId=null partGuid= mountFlags=PRIMARY|VISIBLE mountUserId=0 state=MOUNTED \n"
                    "    fsType=null fsUuid=null fsLabel=null \n"
                    "    path=/storage/emulated internalPath=/data/media \n"
                    "  VolumeInfo{private:7,10}:\n"
                    "    type=PRIVATE diskId=disk:7,8 partGuid=CD7E47FD-B95E-4CD8-A7F8-93B87621BA90 mountFlags=0 mountUserId=-1 state=MOUNTED \n"
                    "    fsType=f2fs fsUuid="+uuid+" fsLabel= \n"
                    "    path=/mnt/expand/"+uuid+" internalPath=null \n"
                    "  VolumeInfo{emulated:7,10;0}:\n"
                    "    type=EMULATED diskId=null partGuid= mountFlags=0 mountUserId=0 state=UNMOUNTED \n"
                    "    fsType=null fsUuid=null fsLabel=null \n"
                    "    path=null internalPath=null \n\nRecords:\n"
                    "  VolumeRecord:\n    type=PUBLIC fsUuid=FBEB-1A16 partGuid= \n"
                    "\nPrimary storage UUID: null")}

    def test_xiaomi_virtual_mount_identity_actual_layout(self):
        from fcm_test.usb import virtual_mount_identity
        self.assertTrue(virtual_mount_identity(self.xiaomi_mount_report()))

    def test_xiaomi_virtual_mount_identity_rejects_mismatch(self):
        from fcm_test.usb import virtual_mount_identity
        for old,new in (("label=Virtual","label=USB"),("size=536870912","size=536870913"),
                        ("sysPath=/sys/virtual","sysPath=/sys/physical"),
                        ("type=PRIVATE diskId=disk:7,8","type=PRIVATE diskId=disk:8,0"),
                        ("fsUuid=c9a252c2","fsUuid=00000000")):
            report = self.xiaomi_mount_report()
            report["mount_details"] = report["mount_details"].replace(old,new)
            self.assertFalse(virtual_mount_identity(report), old)
        report = self.xiaomi_mount_report()
        report["disks"] += "\ndisk:8,0"
        self.assertFalse(virtual_mount_identity(report))

    async def test_xiaomi_fallback_conversion_checks_live_dump(self):
        import asyncio
        from unittest.mock import AsyncMock, patch
        from fcm_test.usb import usb_provision
        report = self.xiaomi_mount_report()
        uuid = report["private_uuids"][0]
        converted = False
        async def command(cmd):
            nonlocal converted
            if cmd.startswith("getprop "):
                value = "true"
            elif cmd.startswith("sm list-disks"):
                value = report["disks"]
            elif cmd.startswith("sm list-volumes"):
                value = "private mounted null\npublic:7,9 mounted ABCD-1234" if converted else report["volumes"]
            elif cmd.startswith("sm get-primary"):
                value = "null"
            elif cmd.startswith("pm list packages"):
                value = "package:/data/app/example/base.apk=example"
            elif cmd.startswith("dumpsys mount"):
                value = report["mount_details"]
            elif cmd.startswith("cat /sys/dev/block/"):
                return "Permission denied"
            elif "sm partition" in cmd:
                self.assertIn("dumpsys mount",cmd)
                self.assertIn("sm list-volumes all",cmd)
                self.assertIn("sm partition disk:7,8 public",cmd)
                converted = True
                return "FCM_STORAGE_OK"
            elif cmd.startswith("test -d /storage/ABCD-1234"):
                return "FCM_STORAGE_OK"
            else:
                raise AssertionError(cmd)
            return value + "\nFCM_STORAGE_OK"
        m = types.SimpleNamespace(lock=asyncio.Lock(),command=AsyncMock(side_effect=command))
        with patch("fcm_test.usb.asyncio.sleep",new_callable=AsyncMock):
            result = await usb_provision(m,create=True,confirm_uuid=uuid,accept_data_loss=True)
        self.assertEqual(result["status"],"converted")
        self.assertEqual(sum("sm partition" in c.args[0] for c in m.command.await_args_list),1)


    async def test_xiaomi_guard_executes_in_shell_with_fake_storage_commands(self):
        import asyncio
        import os
        import subprocess
        import tempfile
        from unittest.mock import AsyncMock, patch
        from fcm_test.usb import usb_provision
        report = self.xiaomi_mount_report()
        uuid = report["private_uuids"][0]
        captured = []
        async def command(cmd):
            if "sm partition" in cmd:
                captured.append(cmd)
                return "FCM_STORAGE_OK"
            if cmd.startswith("getprop "):
                value = "true"
            elif cmd.startswith("sm list-disks"):
                value = report["disks"]
            elif cmd.startswith("sm list-volumes"):
                value = ("private mounted null\npublic:7,9 mounted ABCD-1234"
                         if captured else report["volumes"])
            elif cmd.startswith("sm get-primary"):
                value = "null"
            elif cmd.startswith("pm list packages"):
                value = "package:/data/app/example/base.apk=example"
            elif cmd.startswith("dumpsys mount"):
                value = report["mount_details"]
            elif cmd.startswith("cat /sys/dev/block/"):
                return "Permission denied"
            elif cmd.startswith("test -d /storage/ABCD-1234"):
                return "FCM_STORAGE_OK"
            else:
                raise AssertionError(cmd)
            return value + "\nFCM_STORAGE_OK"
        m = types.SimpleNamespace(lock=asyncio.Lock(),command=AsyncMock(side_effect=command))
        with patch("fcm_test.usb.asyncio.sleep",new_callable=AsyncMock):
            await usb_provision(m,create=True,confirm_uuid=uuid,accept_data_loss=True)
        self.assertEqual(len(captured),1)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/"mount").write_text(report["mount_details"])
            (root/"volumes").write_text(report["volumes"])
            (root/"disks").write_text(report["disks"])
            for name, script in {
                "dumpsys": '#!/bin/sh\ncat "$FCM_FIXTURE/mount"\n',
                "sm": '#!/bin/sh\ncase "$1" in\nlist-disks) cat "$FCM_FIXTURE/disks";;\nlist-volumes) cat "$FCM_FIXTURE/volumes";;\nget-primary-storage-uuid) echo null;;\npartition) test "$*" = "partition disk:7,8 public" && echo called >> "$FCM_FIXTURE/partition";;\n*) exit 1;;\nesac\n',
            }.items():
                file = root/name
                file.write_text(script)
                file.chmod(0o700)
            env = dict(os.environ, PATH=tmp+os.pathsep+os.environ["PATH"], FCM_FIXTURE=tmp)
            def run():
                return subprocess.run(["sh","-c",captured[0]],env=env,capture_output=True,text=True,timeout=5)
            good = run()
            self.assertEqual(good.returncode,0,good.stderr)
            self.assertEqual(good.stdout.strip(),"FCM_STORAGE_OK")
            self.assertEqual((root/"partition").read_text(),"called\n")
            for name, value in (("mount",report["mount_details"].replace("sysPath=/sys/virtual","sysPath=/sys/physical")),
                                ("volumes",report["volumes"]+"\npublic:8,1 mounted ABCD-1234"),
                                ("disks","disk:8,0")):
                file = root/name
                original = file.read_text()
                file.write_text(value)
                self.assertNotEqual(run().returncode,0)
                self.assertEqual((root/"partition").read_text(),"called\n")
                file.write_text(original)
