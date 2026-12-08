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


class SourceDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def fixture(self):
        return """FCM_DEVICE_BEGIN
manufacturer=Xiaomi
model=L75MB-FPEU
android_release=9
fire_os=
build=test
FCM_INPUTS_BEGIN
  inputMap: inputId -> TvInputState
    com.vewd.core.tis/.SatelliteHbbTvInputService: info: TvInputInfo{id=com.vewd.core.tis/.SatelliteHbbTvInputService, pkg=com.vewd.core.tis}; state: 0
    com.vewd.core.tis/.CableHbbTvInputService: info: TvInputInfo{id=com.vewd.core.tis/.CableHbbTvInputService, pkg=com.vewd.core.tis}; state: 0
    com.vewd.core.tis/.TerrestrialHbbTvInputService: info: TvInputInfo{id=com.vewd.core.tis/.TerrestrialHbbTvInputService, pkg=com.vewd.core.tis}; state: 0
    com.mediatek.tis/.HdmiInputService/HW2: info: TvInputInfo{id=com.mediatek.tis/.HdmiInputService/HW2, pkg=com.mediatek.tis}; state: 1
    de.exaring.waipu.firetv.live/example.TvInputService: info: TvInputInfo{id=de.exaring.waipu.firetv.live/example.TvInputService, pkg=de.exaring.waipu.firetv.live}; state: 0
  packageSet:
FCM_END"""

    def test_registered_inputs_are_not_verified_channel_lists(self):
        from fcm_test.sources import parse_discovery
        result = parse_discovery(self.fixture())
        self.assertEqual(result["device"]["model"], "L75MB-FPEU")
        self.assertIsNone(result["device"]["fire_os"])
        self.assertEqual({i["type"] for i in result["inputs"]},
                         {"satellite", "cable", "terrestrial", "hdmi", "other"})
        self.assertTrue(all(i["channel_count"] is None and i["import_export"] == "unverified"
                            for i in result["inputs"]))
        self.assertEqual(result["scope"], "registered_inputs_only")

    def test_incomplete_or_empty_output_rejected(self):
        from fcm_test.sources import parse_discovery
        for raw in ("", self.fixture().replace("FCM_END", ""), "FCM_DEVICE_BEGIN\nFCM_INPUTS_BEGIN\nFCM_END"):
            with self.assertRaises(RuntimeError):
                parse_discovery(raw)

    async def test_no_write_or_navigation(self):
        import asyncio
        from unittest.mock import AsyncMock
        from fcm_test.sources import discover_sources
        manager = types.SimpleNamespace(lock=asyncio.Lock(), command=AsyncMock(return_value=self.fixture()))
        self.assertEqual(len((await discover_sources(manager))["inputs"]), 5)
        manager.command.assert_awaited_once()
        cmd = manager.command.await_args.args[0]
        for forbidden in ("input keyevent", "am start", "content insert", "content update", "content delete"):
            self.assertNotIn(forbidden, cmd)
        async with manager.lock:
            with self.assertRaises(RuntimeError):
                await discover_sources(manager)
        manager.command.assert_awaited_once()


class ChannelOverviewTests(unittest.IsolatedAsyncioTestCase):
    # Synthetic XML based on observed labels; not a new device test.
    def overview(self):
        return """<hierarchy><node package="com.amazon.tv.livetv">
        <node text="Live-TV-Quellen"/>
        <node text="Meine Listen"/>
        <node enabled="true" focusable="true"><node text="Lieblingssender"/><node text="19 Sender"/></node>
        <node text="Broadcast-Sender"/>
        <node enabled="true" focusable="true"><node text="HD+"/><node text="1.049 Sender"/></node>
        <node enabled="true" focusable="true"><node text="Terrestrische Sender"/></node>
        <node enabled="true" focusable="true"><node text="Kabelsender"/></node>
        <node enabled="true" focusable="true"><node text="Prime Video"/><node text="136 Sender"/></node>
        <node enabled="true" focusable="true"><node text="Unbekannter Anbieter"/><node text="17 Sender"/></node>
        </node></hierarchy>"""

    def settings(self):
        return """<hierarchy><node package="com.amazon.tv.livetv">
        <node focusable="true" enabled="true"><node text="Sender hinzufügen und verwalten"/><node text="1.535 Sender"/></node>
        </node></hierarchy>"""

    def test_total_and_arbitrary_groups_without_assuming_complete_inventory(self):
        from fcm_test.inventory import manage_count, parse_channel_overview
        result = parse_channel_overview(self.overview(), manage_count(self.settings()))
        self.assertEqual(result["displayed_total"], 1535)
        self.assertIn({"label": "HD+ 1.049 Sender", "displayed_count": 1049}, result["visible_entries"])
        self.assertIn({"label": "Unbekannter Anbieter 17 Sender", "displayed_count": 17}, result["visible_entries"])
        self.assertIn({"label": "Kabelsender", "displayed_count": None}, result["visible_entries"])
        self.assertFalse(result["complete_inventory"])
        self.assertEqual(result["scope"], "visible_overview_only")

    def test_unknown_overview_rejected(self):
        from fcm_test.inventory import parse_channel_overview
        with self.assertRaises(RuntimeError):
            parse_channel_overview('<hierarchy><node package="com.amazon.tv.livetv" text="Live-TV"/></hierarchy>')

    async def test_navigation_stops_before_selecting_provider(self):
        import asyncio
        from unittest.mock import AsyncMock, patch
        from fcm_test.inventory import inspect_channel_overview
        manager = types.SimpleNamespace(lock=asyncio.Lock(), cancel=False,
            power_state=AsyncMock(return_value="on"), dismiss_screensaver=AsyncMock(),
            command=AsyncMock(), select=AsyncMock(),
            xml=AsyncMock(side_effect=[self.settings(), self.overview()]))
        with patch("fcm_test.inventory.asyncio.sleep", new_callable=AsyncMock):
            result = await inspect_channel_overview(manager)
        self.assertEqual(result["displayed_total"], 1535)
        self.assertEqual([call.args[0] for call in manager.select.await_args_list],
                         ["Live-TV", "Sender hinzufügen und verwalten"])
        manager.command.assert_awaited_once_with("am start -a android.settings.SETTINGS")


    def test_real_resource_ids_nonfocusable_rows(self):
        from fcm_test.inventory import parse_channel_overview
        # Reduced from actual Xiaomi overview; ARD is clipped at bottom.
        prefix = "com.amazon.tv.livetv:id/"
        def n(text, ident, selected=False):
            return f'<node package="com.amazon.tv.livetv" resource-id="{prefix}{ident}" text="{text}" focusable="false" selected="{str(selected).lower()}"/>'
        parts = [
            n("Live-TV-Quellen", "channel_management_screen_title"),
            n("Meine Listen", "pinned_list_header_text"),
            n("Lieblingssender", "orderable_row_title", True),
            n("50 Sender", "orderable_row_subtitle"),
            n("Broadcast-Sender", "channel_management_station_group_category_title"),
            n("HD+", "orderable_row_title"),
            n("1049 Sender", "orderable_row_subtitle"),
            n("Terrestrische Sender", "orderable_row_title"),
            n("Zum Hinzufügen auswählen", "orderable_row_subtitle"),
            n("Kabelsender", "orderable_row_title"),
            n("Zum Hinzufügen auswählen", "orderable_row_subtitle"),
            n("Streaming-Sender", "channel_management_station_group_category_title"),
            n("Prime Video", "orderable_row_title"),
            n("136 Sender", "orderable_row_subtitle"),
            n("ARD Mediathek", "orderable_row_title"),
            n("Favoriten bearbeiten", "remote_hint_heading"),
        ]
        result = parse_channel_overview("<hierarchy>" + "".join(parts) + "</hierarchy>")
        rows = {r["label"]: r for r in result["visible_entries"]}
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows["Lieblingssender"]["displayed_count"], 50)
        self.assertTrue(rows["Lieblingssender"]["selected"])
        self.assertEqual(rows["HD+"]["displayed_count"], 1049)
        self.assertEqual(rows["HD+"]["category"], "Broadcast-Sender")
        self.assertEqual(rows["Prime Video"]["displayed_count"], 136)
        self.assertEqual(rows["Prime Video"]["category"], "Streaming-Sender")
        self.assertIsNone(rows["Kabelsender"]["displayed_count"])
        self.assertIsNone(rows["ARD Mediathek"]["subtitle"])
        self.assertIsNone(result["displayed_total"])
        self.assertFalse(result["complete_inventory"])


    def test_shared_favorites_editor_keeps_provider_and_display_number(self):
        from fcm_test.inventory import parse_favorites_editor
        prefix = "com.amazon.tv.livetv:id/"
        def n(text, ident, selected=False):
            return f'<node resource-id="{prefix}{ident}" text="{text}" selected="{str(selected).lower()}"/>'
        parts = [
            n("", "layout_channel_management_custom_station_editor_root"),
            n("Alle Favoriten (50)", "favorite_manager_tab_text", True),
            n("HD+", "favorite_manager_tab_text"),
            n("Prime Video", "favorite_manager_tab_text"),
            n("ARD Mediathek", "favorite_manager_tab_text"),
            n("Alle Favoriten (50)", "select_all_row_title"),
            n("", "change_order_button"),
            f'<node resource-id="{prefix}layout_channel_management_station_row_root" text="2, ZDF HD • 2, Kontrollkästchen ausgewählt, Zu Favoriten hinzugefügt">',
            n("2", "station_row_number"), n("ZDF HD • 2", "station_row_title"),
            n("HD+", "station_row_provider_name_title"), "</node>",
            f'<node resource-id="{prefix}layout_channel_management_station_row_root" text="Kontrollkästchen nicht ausgewählt">',
            n("", "station_row_number"), n("Example stream", "station_row_title"),
            n("Prime Video", "station_row_provider_name_title"), "</node>",
        ]
        result = parse_favorites_editor("<hierarchy>" + "".join(parts) + "</hierarchy>")
        self.assertEqual(result["favorite_total"], 50)
        self.assertTrue(result["can_reorder_visible"])
        self.assertEqual(result["rows"][0]["display_title"], "ZDF HD • 2")
        self.assertEqual(result["rows"][0]["display_number"], "2")
        self.assertTrue(result["rows"][0]["favorite"])
        self.assertIsNone(result["rows"][1]["display_number"])
        self.assertFalse(result["rows"][1]["favorite"])
        self.assertFalse(result["complete_inventory"])


    def test_streaming_editor_has_no_numeric_tuning_identifier(self):
        from fcm_test.inventory import parse_provider_editor
        p = "com.amazon.tv.livetv:id/"
        def n(text, ident):
            return f'<node resource-id="{p}{ident}" text="{text}"/>'
        parts = [
            n("", "layout_channel_management_station_list_editor_root"),
            n("Prime Video", "station_list_editor_station_group_name"),
            n("Alle auswählen (0 von 136)", "select_all_row_title"),
            n("Sortierung: Nummer", "select_all_row_sorting_method"),
            n("Erweiterte Optionen", "advanced_option_hint"),
            f'<node resource-id="{p}layout_channel_management_station_row_root" text="ZDF HD, Kontrollkästchen nicht ausgewählt">',
            n("", "station_row_number"), n("ZDF HD", "station_row_title"), "</node>",
            n("NOW 80s, Kontrollkästchen nicht ausgewählt", "layout_channel_management_station_row_root"),
        ]
        result = parse_provider_editor("<hierarchy>" + "".join(parts) + "</hierarchy>")
        self.assertEqual(result["displayed_count"], 136)
        self.assertEqual(result["selected_for_edit_count"], 0)
        self.assertTrue(result["advanced_options_visible"])
        self.assertEqual(result["rows"][0]["provider"], "Prime Video")
        self.assertEqual(result["rows"][0]["display_title"], "ZDF HD")
        self.assertIsNone(result["rows"][0]["display_number"])
        self.assertIsNone(result["rows"][0]["tuning_id"])
        self.assertFalse(result["rows"][0]["selected_for_edit"])
        self.assertEqual(result["clipped_rows"], 1)
        self.assertFalse(result["complete_inventory"])
