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

    async def test_off_and_wrong_activity(self):
        from unittest.mock import AsyncMock
        from fcm_test.tuning import tune_verified
        for response in ("TV_OFF", "NOT_LIVE_TV", ""):
            manager = types.SimpleNamespace(cancel=False, command=AsyncMock(return_value=response))
            with self.assertRaises(RuntimeError):
                await tune_verified(manager, 2, "ZDF HD", "zdf")
            manager.command.assert_awaited_once()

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
        from fcm_test.transport import interface_mac, magic_packet, validated_host
        data = ("2: eth0 inet 192.168.178.85/24 scope global eth0\n"
                "3: wlan0 inet 192.168.178.86/24 scope global wlan0\n"
                "2: eth0: <UP> mtu 1500 link/ether 02:11:22:33:44:55 brd ff:ff:ff:ff:ff:ff\n"
                "3: wlan0: <UP> mtu 1500 link/ether 04:11:22:33:44:66 brd ff:ff:ff:ff:ff:ff")
        self.assertEqual(interface_mac("192.168.178.85", data), "02:11:22:33:44:55")
        self.assertIsNone(interface_mac("192.168.178.99", data))
        self.assertEqual(magic_packet("02:11:22:33:44:55"),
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
    async def test_sync_restore_and_diagnose_share_operation_path(self):
        import asyncio
        from unittest.mock import AsyncMock, Mock
        from fcm_test.operations import run_operation
        manager = types.SimpleNamespace(lock=asyncio.Lock(), cancel=True,
            synchronize=AsyncMock(), programme_refresh=AsyncMock(),
            diagnosis=AsyncMock(), notify=Mock())
        await run_operation(manager, "transfer")
        manager.synchronize.assert_awaited_once_with(original=False)
        self.assertFalse(manager.cancel)
        await run_operation(manager, "original")
        manager.synchronize.assert_awaited_with(original=True)
        self.assertEqual(manager.programme_refresh.await_count, 2)
        await run_operation(manager, "diagnose_csv")
        manager.diagnosis.assert_awaited_once()
        async with manager.lock:
            await run_operation(manager, "cancel")
            self.assertTrue(manager.cancel)
            with self.assertRaises(RuntimeError):
                await run_operation(manager, "original")
        self.assertEqual(manager.synchronize.await_count, 2)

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
        for service in ("cancel_sync", "restore_original", "diagnose"):
            self.assertIn('"' + service + '"', init)
            self.assertIn(service + ":", (root / "services.yaml").read_text())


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
        boundary = datetime.fromisoformat("2026-12-08T19:00:00+01:00")
        self.assertEqual((await reader.read(report, now=boundary))["title"], "Das perfekte Dinner")
        self.assertEqual(services.async_call.await_count, 1)
        self.assertIsNone(await reader.read({"status":"off"}, now=boundary))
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


class DeviceMetadataTests(unittest.IsolatedAsyncioTestCase):
    def test_device_properties_and_firmware_fallback(self):
        from fcm_test.device_metadata import parse_device_info, COMMAND
        raw = ("manufacturer=Xiaomi\nbrand=Xiaomi\nmodel=L75MB-FPEU\n"
               "fire_os=7.7.1.7\nfire_os_alt=\nbuild=PS7717/5741\ndisplay=OTHER\n")
        self.assertEqual(parse_device_info(raw), {"manufacturer":"Xiaomi",
            "model":"L75MB-FPEU", "sw_version":"Fire OS 7.7.1.7 (PS7717/5741)"})
        self.assertEqual(parse_device_info("model=AFTTEST\nbuild=PS123/4\nfire_os=\n"),
                         {"model":"AFTTEST", "sw_version":"PS123/4"})
        self.assertEqual(parse_device_info("manufacturer=unknown\nmodel=\n"), {})
        self.assertIn("getprop ro.build.version.name", COMMAND)
        self.assertNotIn("input keyevent", COMMAND)

    async def test_updates_existing_device_only_and_skips_busy(self):
        import asyncio
        from unittest.mock import AsyncMock, Mock, patch
        from fcm_test.device_metadata import refresh_device_info
        device = types.SimpleNamespace(id="device", model="generic", manufacturer="generic", sw_version=None)
        registry = types.SimpleNamespace(async_get_device=Mock(return_value=device),
                                         async_update_device=Mock())
        helpers = types.ModuleType("homeassistant.helpers")
        helpers.device_registry = types.SimpleNamespace(async_get=lambda hass: registry)
        manager = types.SimpleNamespace(hass=object(), lock=asyncio.Lock(),
            command=AsyncMock(return_value="manufacturer=Xiaomi\nmodel=L75MB-FPEU\nbuild=PS123/4\n"))
        with patch.dict(sys.modules, {"homeassistant.helpers": helpers}):
            self.assertTrue(await refresh_device_info(manager, "entry"))
            registry.async_get_device.assert_called_once_with(identifiers={("firetv_channel_manager", "entry")})
            registry.async_update_device.assert_called_once_with("device", manufacturer="Xiaomi",
                model="L75MB-FPEU", sw_version="PS123/4")
            async with manager.lock:
                self.assertFalse(await refresh_device_info(manager, "entry"))
            manager.command.assert_awaited_once()


class RetailDeviceMetadataTests(unittest.TestCase):
    def test_xiaomi_build_family_and_clean_firmware(self):
        from fcm_test.device_metadata import parse_device_info, read_properties
        raw = ("manufacturer=Amazon\nmodel=AFTBR92D74\nvendor_manufacturer=MediaTek\n"
               "vendor_model=MT9026\nfire_os=Fire OS 8.1.8.6 (RS8186/3976)\n"
               "build=0033085687940\n")
        self.assertEqual(parse_device_info(raw), {"manufacturer":"Xiaomi",
            "model":"TV 4K HDR (2026)", "sw_version":"Fire OS 8.1.8.6 (RS8186/3976)"})
        self.assertEqual(read_properties(raw)["model"], "AFTBR92D74")
        self.assertEqual(read_properties(raw)["build"], "0033085687940")
        self.assertEqual(parse_device_info(raw + "odm_model=L75MB-FPEU\n")["model"], "L75MB-FPEU")

    def test_generic_and_unknown_devices_not_hardcoded_to_xiaomi(self):
        from fcm_test.device_metadata import parse_device_info
        result = parse_device_info("manufacturer=Amazon\nmodel=AFTTEST\nvendor_manufacturer=TCL\n"
                                   "vendor_model=55C645\nfire_os=8.1.8.6\nbuild=12345678901\n")
        self.assertEqual(result, {"manufacturer":"TCL", "model":"55C645", "sw_version":"Fire OS 8.1.8.6"})
        result = parse_device_info("manufacturer=Amazon\nmodel=AFTUNKNOWN\nfire_os=8.1.8.6\n")
        self.assertEqual(result["manufacturer"], "Amazon")
        self.assertEqual(result["model"], "AFTUNKNOWN")


class ForegroundPriorityTests(unittest.IsolatedAsyncioTestCase):
    async def test_control_waits_only_for_read_and_prevents_next_read(self):
        import asyncio
        from fcm_test.command_gate import background_slot, foreground_slot
        manager = types.SimpleNamespace(lock=asyncio.Lock())
        order = []
        entered = asyncio.Event()
        release = asyncio.Event()

        async def sample():
            async with background_slot(manager) as acquired:
                self.assertTrue(acquired)
                entered.set()
                await release.wait()
                order.append("read")

        async def command():
            async with foreground_slot(manager):
                order.append("control")

        reader = asyncio.create_task(sample())
        await entered.wait()
        control = asyncio.create_task(command())
        await asyncio.sleep(0)
        self.assertTrue(manager._foreground_waiting)
        async with background_slot(manager) as acquired:
            self.assertFalse(acquired)
        release.set()
        await asyncio.gather(reader, control)
        self.assertEqual(order, ["read", "control"])
        self.assertFalse(manager.lock.locked())
        async with manager.lock:
            with self.assertRaises(RuntimeError):
                async with foreground_slot(manager):
                    self.fail("must not queue behind a native import")

    async def test_numeric_command_not_dropped_during_status_read(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.command_gate import background_slot
        from fcm_test.tuning import tune_number
        manager = types.SimpleNamespace(lock=asyncio.Lock(), cancel=False,
            store=types.SimpleNamespace(async_load=AsyncMock(return_value=TuningTests().data())),
            command=AsyncMock(return_value="SENT"))
        async with background_slot(manager):
            control = asyncio.create_task(tune_number(manager, 2))
            await asyncio.sleep(0)
            manager.command.assert_not_awaited()
        result = await control
        self.assertEqual(result["number"], 2)
        manager.command.assert_awaited_once()

    async def test_unknown_channel_uses_same_proven_read(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.playback import PlaybackReader, CURRENT_COMMAND
        fixture = PlaybackReaderRecoveryTests()
        manager = types.SimpleNamespace(lock=asyncio.Lock(),
            command=AsyncMock(return_value=fixture.raw(fixture.sections())),
            store=types.SimpleNamespace(async_load=AsyncMock(return_value={})))
        reader = PlaybackReader(manager)
        self.assertEqual((await reader.read())["status"], "unknown_channel")
        self.assertEqual((await reader.read())["status"], "unknown_channel")
        self.assertEqual([call.args[0] for call in manager.command.await_args_list],
                         [CURRENT_COMMAND, CURRENT_COMMAND])


class ResourceEfficiencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_revision_cache_loads_and_validates_once_until_write(self):
        from unittest.mock import AsyncMock, patch
        from fcm_test.storage_cache import RevisionStore
        from fcm_test.tuning import channel_snapshot, verified_rows
        data = TuningTests().data()
        underlying = types.SimpleNamespace(async_load=AsyncMock(return_value=data),
                                           async_save=AsyncMock())
        manager = types.SimpleNamespace(store=RevisionStore(underlying))
        with patch("fcm_test.tuning.verified_rows", wraps=verified_rows) as validate:
            first = await channel_snapshot(manager)
            for _ in range(240):
                self.assertIs(await channel_snapshot(manager), first)
            self.assertEqual(validate.call_count, 1)
            underlying.async_load.assert_awaited_once()
            underlying.async_load.return_value = {}
            await manager.store.async_save({})
            second = await channel_snapshot(manager)
            self.assertIsNotNone(second["error"])
            self.assertEqual(validate.call_count, 2)
            self.assertEqual(underlying.async_load.await_count, 2)

    async def test_playback_cache_does_not_rewrite_channel_archive(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.playback import PlaybackReader, PLAYBACK_CACHE
        from fcm_test.storage_cache import RevisionStore
        fixture = PlaybackReaderRecoveryTests()
        native = NativeTunerEventTests().native()
        archive = types.SimpleNamespace(async_load=AsyncMock(return_value=TuningTests().data()),
                                        async_save=AsyncMock())
        small = types.SimpleNamespace(async_load=AsyncMock(return_value=None), async_save=AsyncMock())
        manager = types.SimpleNamespace(lock=asyncio.Lock(), store=RevisionStore(archive),
            playback_store=small, command=AsyncMock(return_value=fixture.raw(fixture.sections(native))))
        reader = PlaybackReader(manager)
        self.assertEqual((await reader.read())["name"], "ZDF HD")
        for _ in range(10):
            self.assertEqual((await reader.read())["name"], "ZDF HD")
        archive.async_load.assert_awaited_once()
        archive.async_save.assert_not_awaited()
        small.async_save.assert_awaited_once()
        self.assertIn(PLAYBACK_CACHE, small.async_save.await_args.args[0])
        self.assertEqual(reader.metrics["samples"], 11)
        self.assertEqual(reader.metrics["storage_writes"], 1)

    def test_idle_sampling_and_shell_syntax(self):
        import subprocess
        from fcm_test.playback import poll_seconds, CURRENT_COMMAND, STARTUP_COMMAND
        self.assertEqual(poll_seconds({"status": "live_tv"}), 15)
        self.assertEqual(poll_seconds({"status": "not_live_tv"}), 30)
        self.assertEqual(poll_seconds({"status": "off"}), 60)
        self.assertEqual(poll_seconds({"status": "unavailable"}), 60)
        for command in (CURRENT_COMMAND, STARTUP_COMMAND):
            subprocess.run(["sh", "-n"], input=command, text=True, check=True)
            self.assertEqual(command.count('if [ "$L" = 1 ]'), 3)



class RetainedLogRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_diagnostic_sequence_and_no_global_line_limit(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.playback import PlaybackReader, CURRENT_COMMAND
        fixture = PlaybackReaderRecoveryTests()
        native = NativeTunerEventTests()
        vox = native.native("1796759125.860", "VOX HD", 91).replace("service_id=11110", "service_id=61201")
        cable = native.native("1796759220.807", "kabel eins HD", 92).replace("service_id=11110", "service_id=61302")
        samples = [
            fixture.raw(fixture.sections(vox, clock="1796759128")),
            fixture.raw(fixture.sections("", clock="1796759210")),
            fixture.raw(fixture.sections(cable, clock="1796759231")),
        ]
        manager = types.SimpleNamespace(lock=asyncio.Lock(),
            command=AsyncMock(side_effect=samples),
            store=types.SimpleNamespace(async_load=AsyncMock(return_value={}), async_save=AsyncMock()))
        reader = PlaybackReader(manager)
        self.assertEqual((await reader.read())["name"], "VOX HD")
        self.assertEqual((await reader.read())["name"], "VOX HD")
        self.assertEqual((await reader.read())["name"], "kabel eins HD")
        self.assertEqual([call.args[0] for call in manager.command.await_args_list],
                         [CURRENT_COMMAND] * 3)
        self.assertEqual(reader.metrics["full_history"], 3)
        self.assertIn("logcat -d -v epoch", CURRENT_COMMAND)
        self.assertNotIn("logcat -d -t", CURRENT_COMMAND)

    def test_actual_shell_pipeline_retains_event_after_4000_unrelated_lines(self):
        import subprocess
        import os
        import tempfile
        from fcm_test.playback import CURRENT_COMMAND, parse_probe, PlaybackTracker
        fixture = NativeTunerEventTests()
        event = fixture.native("1796759220.807", "kabel eins HD", 92)
        sections = fixture.sections(event, clock="1796759231")
        with tempfile.TemporaryDirectory() as tmp:
            commands = {
                "dumpsys": "#!/bin/sh\ncase \"$1\" in\n"
                           "power) printf '%s\\n' 'mWakefulness=Awake';;\n"
                           "activity) printf '%s\\n' 'mResumedActivity: ActivityRecord{ com.amazon.tv.livetv/.TvChannelsPlayerActivity }';;\n"
                           "tv_input) printf '%s\\n' 'sessionStateMap:'; cat \"$FCM_TEST_TUNER\";;\nesac\n",
                "logcat": "#!/bin/sh\ncase \" $* \" in *' -t '*) exit 1;; esac\ncat \"$FCM_TEST_LOG\"\n",
                "date": "#!/bin/sh\nprintf '%s\\n' 1796759231\n",
                "pidof": "#!/bin/sh\nprintf '%s\\n' 123\n",
            }
            for name, script in commands.items():
                file = Path(tmp, name)
                file.write_text(script)
                file.chmod(0o755)
            log = Path(tmp, "log.txt")
            log.write_text(event + "\n" + "1796759221.000 1 1 I Other: unrelated\n" * 4000)
            tuner = Path(tmp, "tuner.txt")
            tuner.write_text(sections["tuner"] + "\n")
            env = {**os.environ, "PATH": tmp + os.pathsep + os.environ["PATH"],
                   "FCM_TEST_TUNER": str(tuner), "FCM_TEST_LOG": str(log)}
            raw = subprocess.check_output(["sh", "-c", CURRENT_COMMAND], env=env, text=True)
            result = PlaybackTracker().update(parse_probe(raw), startup=True)
            self.assertEqual(result["name"], "kabel eins HD")


class FollowupTests(unittest.TestCase):
    def test_numeric_target_must_be_observed(self):
        from fcm_test.followup import position, confirmed, immediate_report
        old = {"status": "live_tv", "name": "VOX HD", "number": 8, "programme": {"title": "Old"}}
        new = {"status": "live_tv", "name": "kabel eins HD", "number": 6}
        baseline = position(old)
        self.assertFalse(confirmed(old, baseline, 6))
        self.assertFalse(confirmed({"status": "busy"}, baseline, 6))
        self.assertFalse(confirmed({"status": "off"}, baseline, 6))
        self.assertTrue(confirmed(new, baseline, 6))
        self.assertTrue(confirmed(new, baseline))
        self.assertIsNone(immediate_report(old, old))
        self.assertEqual(immediate_report(old, new), {**new, "programme": None})

    def test_external_power_and_unknown_state(self):
        from fcm_test.followup import position, confirmed
        baseline = position({"status": "off"})
        self.assertFalse(confirmed({"status": "unknown_channel"}, baseline))
        self.assertTrue(confirmed({"status": "live_tv", "name": "ZDF HD", "number": 2}, baseline))

    def test_refresh_dispatch_is_not_debounced(self):
        import ast
        source = (Path(__file__).resolve().parents[1] / "custom_components" /
                  "firetv_channel_manager" / "sensor.py").read_text()
        tree = ast.parse(source)
        method = next(node for node in ast.walk(tree)
                      if isinstance(node, ast.AsyncFunctionDef) and node.name == "_after_control")
        attrs = {node.attr for node in ast.walk(method) if isinstance(node, ast.Attribute)}
        self.assertIn("async_refresh", attrs)
        self.assertNotIn("async_request_refresh", attrs)
        method = next(node for node in ast.walk(tree)
                      if isinstance(node, ast.AsyncFunctionDef) and node.name == "_async_update_data")
        self.assertLess(source.index("self.async_update_listeners()", source.index("async def _async_update_data")),
                        source.index("await self.programme_reader.read(report)"))


class PassiveEventTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_new_observed_event_enables_slow_poll(self):
        import asyncio
        from fcm_test.events import EventMonitor, live_poll_seconds, EVENT_COMMAND
        fixture = NativeTunerEventTests()
        old = fixture.native("1796759125.860", "VOX HD", 91)
        new = fixture.native("1796759220.807", "kabel eins HD", 92)
        events = []
        lost = []
        release = asyncio.Event()
        async def chunks(command):
            self.assertEqual(command, EVENT_COMMAND)
            yield (old + "\n").encode()
            data = (new + "\n" + new + "\n").encode()
            yield data[:30]
            yield data[30:]
            await release.wait()
        monitor = EventMonitor(types.SimpleNamespace(event_chunks=chunks),
                               lambda: events.append(1), lambda: lost.append(1), {})
        monitor.start(asyncio.create_task, 1796759126)
        await asyncio.sleep(0)
        self.assertEqual(events, [1])
        self.assertFalse(monitor.confirm(1796759125.860))
        self.assertEqual(live_poll_seconds(monitor.verified), 15)
        self.assertTrue(monitor.confirm(1796759220.807))
        self.assertEqual(live_poll_seconds(monitor.verified), 120)
        release.set()
        await monitor.task
        self.assertEqual(lost, [1])
        self.assertFalse(monitor.verified)

    def test_fragment_buffer_is_bounded(self):
        from fcm_test.events import EventLines
        reader = EventLines()
        self.assertEqual(reader.feed(b"first"), [])
        self.assertEqual(reader.feed(b" line\r\nnext\n"), ["first line", "next"])
        reader.feed(b"x" * 40000)
        self.assertEqual(reader.buffer, b"")


class LifecycleEventTests(unittest.IsolatedAsyncioTestCase):
    async def test_ready_and_power_events_after_startup(self):
        import asyncio
        from fcm_test.events import EventMonitor
        ready, events, lost = [], [], []
        release = asyncio.Event()
        async def chunks(command):
            yield b"FCM_STREAM_READY\n"
            yield b"1796759200.000 1 1 I power_screen_state: [0,1,0,0,0]\n"
            yield b"1796759230.000 1 1 I power_screen_state: [1,1,0,0,0]\n"
            yield b"1796759231.000 1 1 I wm_resume_activity: [0,1,2,com.example/.Other]\n"
            yield b"1796759232.000 1 1 I wm_resume_activity: [0,1,2,com.amazon.tv.livetv/.TvChannelsPlayerActivity]\n"
            await release.wait()
        monitor = EventMonitor(types.SimpleNamespace(event_chunks=chunks),
                               lambda: events.append(1), lambda: lost.append(1), {},
                               on_ready=lambda: ready.append(1))
        monitor.start(asyncio.create_task, 1796759220)
        await asyncio.sleep(0)
        self.assertEqual(ready, [1])
        self.assertEqual(events, [1, 1])
        self.assertTrue(monitor.ready)
        self.assertFalse(monitor.verified)
        release.set()
        await monitor.task
        self.assertEqual(lost, [1])
        self.assertFalse(monitor.ready)
        self.assertFalse(monitor.verified)

    def test_wake_can_recover_event_since_last_inactive_snapshot(self):
        from fcm_test.playback import PlaybackTracker
        fixture = NativeTunerEventTests()
        tracker = PlaybackTracker()
        tracker.update(fixture.sections("", power="mWakefulness=Asleep"))
        event = fixture.native("1796759220.807", "kabel eins HD", 92)
        sections = fixture.sections(event, clock="1796759260")
        self.assertEqual(tracker.update(sections, since=1796759210)["name"], "kabel eins HD")
        other = PlaybackTracker()
        self.assertEqual(other.update(sections, since=1796759230)["status"], "unknown_channel")

    def test_stream_command_includes_android_event_buffers(self):
        from fcm_test.events import EVENT_COMMAND
        import subprocess
        subprocess.run(["sh", "-n"], input=EVENT_COMMAND, text=True, check=True)
        self.assertIn("-b events", EVENT_COMMAND)
        self.assertIn("power_screen_state:I", EVENT_COMMAND)


class AutoBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_awake_tv_and_no_duplicate_setup(self):
        import asyncio
        from fcm_test.bridge import AutomaticBridge
        manager = types.SimpleNamespace(transport=types.SimpleNamespace(bridge_secret=None, event_source=None))
        calls = []
        async def run():
            calls.append("setup")
            await asyncio.sleep(0)
        auto = AutomaticBridge(manager, asyncio.create_task, clock=lambda: 100)
        auto.run = run
        for status in ("off", "unavailable", "busy"):
            auto.observe({"status": status})
        self.assertIsNone(auto.task)
        auto.observe({"status": "live_tv"})
        first = auto.task
        auto.observe({"status": "live_tv"})
        self.assertIs(auto.task, first)
        await first
        self.assertEqual(calls, ["setup"])
        auto.observe({"status": "live_tv"})
        self.assertIs(auto.task, first)
        auto.set_disabled(True)
        auto.observe({"status": "off"})
        auto.observe({"status": "live_tv"})
        self.assertIs(auto.task, first)
        auto.close()

    async def test_saved_pairing_wait_and_healthy_bridge_no_commands(self):
        import asyncio
        from fcm_test.bridge import AutomaticBridge
        manager = types.SimpleNamespace(transport=types.SimpleNamespace(bridge_secret="a"*64, event_source=None))
        now = [100]
        auto = AutomaticBridge(manager, asyncio.create_task, clock=lambda: now[0])
        calls = []
        async def run():
            calls.append("setup")
        auto.run = run
        auto.observe({"status": "live_tv"})
        self.assertIsNone(auto.task)
        now[0] = 200
        manager.transport.event_source = "bridge"
        auto.observe({"status": "live_tv"})
        self.assertIsNone(auto.task)
        self.assertEqual(auto.status, "connected")
        manager.transport.event_source = "adb"
        auto.observe({"status": "live_tv"})
        await auto.task
        self.assertEqual(calls, ["setup"])
        auto.close()

    async def test_existing_package_is_not_reinstalled(self):
        from unittest.mock import AsyncMock, patch
        from fcm_test.bridge import configure_bridge
        transport = types.SimpleNamespace(host="192.168.1.20", bridge_secret="a"*64,
            command=AsyncMock(side_effect=["package:/data/app/base.apk", "", "Broadcast completed: result=1"]),
            install_bridge=AsyncMock())
        manager = types.SimpleNamespace(transport=transport, bridge_store=types.SimpleNamespace(async_save=AsyncMock()))
        async def chunks(host, secret):
            yield b"FCM_STREAM_READY\\n"
        with patch("fcm_test.bridge.bridge_chunks", chunks):
            await configure_bridge(manager, install=True)
        transport.install_bridge.assert_not_awaited()
        manager.bridge_store.async_save.assert_awaited_once_with({"secret": "a"*64, "disabled": False})


class BridgeEvidenceTests(unittest.TestCase):
    def test_handshake_alone_never_disables_polling(self):
        from fcm_test.events import EventMonitor
        monitor = EventMonitor(types.SimpleNamespace(event_source="bridge"), lambda: None, lambda: None, {})
        monitor.ready = True
        self.assertEqual(monitor.polling_seconds({"status": "live_tv"}, 15), 15)
        self.assertEqual(monitor.polling_seconds({"status": "off"}, 60), 60)

    def test_event_only_requires_both_power_and_source_directions_and_two_tunes(self):
        from fcm_test.events import EventMonitor
        monitor = EventMonitor(types.SimpleNamespace(event_source="bridge"), lambda: None, lambda: None, {})
        monitor.ready = True
        evidence = monitor.evidence
        evidence.sample({"status": "live_tv"}, 100, 100)
        for t in (101, 102):
            evidence.tuner.append(t)
            evidence.sample({"status": "live_tv"}, t, t)
        self.assertFalse(evidence.proven)
        for status, event, t in (("off", "power", 103), ("live_tv", "power", 104),
                                 ("not_live_tv", "source", 105), ("live_tv", "source", 106)):
            evidence.lifecycle[event] = t
            evidence.sample({"status": status}, None, t)
        self.assertTrue(evidence.proven)
        self.assertIsNone(monitor.polling_seconds({"status": "live_tv"}, 15))
        self.assertIsNone(monitor.polling_seconds({"status": "off"}, 60))
        monitor.ready = False
        self.assertEqual(monitor.polling_seconds({"status": "off"}, 60), 60)
        monitor.ready = True
        monitor.transport.event_source = "adb"
        self.assertEqual(monitor.polling_seconds({"status": "live_tv"}, 15), 15)

    def test_missing_event_detected_after_grace_and_late_packet_accepted(self):
        from fcm_test.events import EventEvidence
        e = EventEvidence()
        e.sample({"status": "live_tv"}, 100, 100)
        e.sample({"status": "live_tv"}, 101, 101)
        self.assertEqual(e.misses, 0)
        e.tuner.append(101)
        e.sample({"status": "live_tv"}, 101, 105)
        self.assertEqual(e.misses, 0)
        e.sample({"status": "live_tv"}, 106, 106)
        e.sample({"status": "live_tv"}, 106, 110)
        self.assertEqual(e.misses, 1)
        self.assertFalse(e.proven)


class SingleConnectionBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_unpaired_monitor_does_not_open_adb_listener(self):
        import asyncio
        from fcm_test.events import EventMonitor
        monitor = EventMonitor(types.SimpleNamespace(can_stream=False), lambda: None, lambda: None, {})
        monitor.start(asyncio.create_task, 100)
        self.assertIsNone(monitor.task)
        self.assertEqual(monitor.polling_seconds({"status": "live_tv"}, 15), 15)

    async def test_auto_install_uses_existing_transport_and_shared_lock(self):
        import asyncio
        from unittest.mock import AsyncMock, patch
        from fcm_test.bridge import AutomaticBridge
        manager = types.SimpleNamespace(
            transport=types.SimpleNamespace(bridge_secret=None, event_source=None),
            lock=asyncio.Lock(), bridge_lock=asyncio.Lock(),
            request_playback_refresh=lambda **kw: None)
        auto = AutomaticBridge(manager, asyncio.create_task, clock=lambda: 100)
        async def configure(m, install):
            self.assertIs(m, manager)
            self.assertTrue(install)
            self.assertTrue(manager.lock.locked())
        with patch("fcm_test.bridge.configure_bridge", side_effect=configure) as call:
            auto.observe({"status": "live_tv"})
            await auto.task
            call.assert_awaited_once_with(manager, install=True)
        self.assertFalse(manager.lock.locked())
        auto.close()

    async def test_no_provision_while_user_operation_has_lock(self):
        import asyncio
        from unittest.mock import AsyncMock, patch
        from fcm_test.bridge import AutomaticBridge
        manager = types.SimpleNamespace(
            transport=types.SimpleNamespace(bridge_secret=None, event_source=None),
            lock=asyncio.Lock(), bridge_lock=asyncio.Lock())
        auto = AutomaticBridge(manager, asyncio.create_task, clock=lambda: 100)
        with patch("fcm_test.bridge.configure_bridge", new_callable=AsyncMock) as call:
            async with manager.lock:
                auto.observe({"status": "live_tv"})
                await auto.task
                call.assert_not_awaited()
                self.assertEqual(auto.status, "waiting_for_idle")
        auto.close()
