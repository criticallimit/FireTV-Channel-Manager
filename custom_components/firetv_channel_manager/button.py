import asyncio
import json
import re
import shlex
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.components import persistent_notification
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.storage import Store
from .guide_sync import prepare, stage, export_paths, read_verified, compare_exports, diagnose_saved
from .controls import REMOTE_KEYS, press_remote_key
from .operations import run_operation
from .transport import DirectADB
from .apk_export import export_turnstile
from .turnstile import inspect as inspect_turnstile
from .usb import cleanup_after_verified_sync, usb_action, format_usb_report
from .broadcast_plan import save_broadcast_preview, plan_broadcast_restore
from .broadcast_experimental import run_experimental
from .inventory import (read_broadcast_overview, require_verified_sync_groups,
                        verify_broadcast_export, configured_broadcast_groups, backup_broadcast_groups,
                        broadcast_diagnostic)
import hashlib
import base64

DOMAIN = "firetv_channel_manager"
ROW = re.compile(r"^(\d+), (.+?), Kontrollkästchen (?:nicht ausgewählt|ausgewählt)(?:,.*)?$")
COUNT = re.compile(r"Alle auswählen \(\d+ von (\d+)\)")
PATH = "/sdcard/firetv_channel_manager_ui.xml"

def parse_page(xml):
    root = ET.fromstring(xml)
    texts = [n.get("text", "") for n in root.iter("node")]
    rows = {}
    total = None
    for value in texts:
        m = COUNT.fullmatch(value)
        if m:
            total = int(m.group(1))
        m = ROW.fullmatch(value)
        if m:
            number, name = int(m.group(1)), m.group(2)
            row = {"number": number, "name": name, "favorite": "Zu Favoriten hinzugefügt" in value, "encrypted": "Verschlüsselt" in value}
            if number in rows and rows[number] != row:
                raise ValueError("Mehrdeutige Programmplatznummer")
            rows[number] = row
    if "HD+" not in texts or "Sortierung: Nummer" not in texts or total is None or not rows:
        raise ValueError("HD+-Liste in Nummernsortierung nicht erkannt")
    focused = next((n for n in root.iter("node") if n.get("focused") == "true"), None)
    return root, total, rows, focused

def import_completed(labels, filename, count):
    return {"Importieren der Sender abgeschlossen", "Datei:", filename, "Importierte Sender:", str(count), "Fertig"}.issubset(set(labels))

class Manager:
    def __init__(self, hass, entry):
        self.hass = hass
        self.entity = entry.data.get("entity_id")
        self.host = entry.data.get("host")
        self.transport = DirectADB(hass, self.host, entry.data.get("mac")) if self.host else None
        self.store = Store(hass, 1, DOMAIN + "." + entry.entry_id)
        self.lock = asyncio.Lock()
        self.notification_id = DOMAIN + "_" + entry.entry_id
        self.cancel = False

    def notify(self, message):
        persistent_notification.async_create(self.hass, message, title="Smart TV Manager for Amazon Fire TV", notification_id=self.notification_id)

    async def command(self, command):
        if self.transport is not None:
            return await self.transport.command(command)
        try:
            result = await asyncio.wait_for(self.hass.services.async_call("androidtv", "adb_command", {"entity_id": self.entity, "command": command}, blocking=True, return_response=True), timeout=45)
        except TimeoutError as exc:
            raise HomeAssistantError("ADB-Zeitlimit überschritten.") from exc
        for value in (result or {}).values():
            if isinstance(value, dict) and value.get("adb_response") is not None:
                return str(value["adb_response"])
        return ""

    async def power_state(self):
        # Prefer actual Android wakefulness to possibly stale HA state.
        try:
            raw = await self.command("dumpsys power")
            match = re.search(r"(?m)^\s*mWakefulness=(Awake|Asleep|Dozing|Dreaming)\b", raw)
            if match:
                return "off" if match.group(1) in ("Asleep", "Dozing") else "on"
        except Exception:
            pass
        if getattr(self, "transport", None) is not None:
            return "unknown"
        state = self.hass.states.get(self.entity)
        if state is not None:
            if state.state in ("off", "standby"):
                return "off"
            if state.state in ("on", "idle", "playing", "paused", "buffering"):
                return "on"
        return "unknown"

    async def wait_power(self, expected, timeout=60, cancellable=True):
        for _ in range(timeout // 2):
            if cancellable and self.cancel:
                raise HomeAssistantError("Vorgang abgebrochen.")
            if await self.power_state() == expected:
                return
            await asyncio.sleep(2)
        raise HomeAssistantError("TV-Betriebszustand nicht bestätigt: " + expected)

    async def set_power(self, expected):
        if expected not in ("on", "off"):
            raise ValueError("Invalid power state")
        if await self.power_state() == expected:
            return
        if expected == "on" and getattr(self, "transport", None) is not None:
            await self.transport.wake()
            await self.wait_power("on", timeout=40)
            return
        if expected == "on":
            try:
                await self.hass.services.async_call("media_player", "turn_on", {"entity_id": self.entity}, blocking=True)
            except Exception:
                await self.command("input keyevent 224")
            try:
                await self.wait_power("on", timeout=20)
            except HomeAssistantError:
                if self.cancel:
                    raise
                await self.command("input keyevent 224")
                await self.wait_power("on")
        else:
            await self.command("input keyevent 223")
            await self.wait_power("off", timeout=30, cancellable=False)

    async def with_power(self, operation, restore=True):
        initial = await self.power_state()
        if initial == "unknown":
            raise HomeAssistantError("TV-Betriebszustand unbekannt. Kein automatischer Tastendruck.")
        woke = initial == "off"
        complete = False
        try:
            if woke:
                self.notify("Fernseher wird automatisch eingeschaltet.")
                if getattr(self, "transport", None) is not None:
                    await self.set_power("on")
                else:
                    try:
                        await self.hass.services.async_call("media_player", "turn_on", {"entity_id": self.entity}, blocking=True)
                    except Exception:
                        await self.command("input keyevent 224")
                    try:
                        await self.wait_power("on", timeout=20)
                    except HomeAssistantError:
                        if self.cancel:
                            raise
                        await self.command("input keyevent 224")
                        await self.wait_power("on")
                await asyncio.sleep(3)
            await operation()
            complete = True
        finally:
            if woke and (restore or not complete):
                try:
                    if await self.power_state() != "off":
                        await self.command("input keyevent 223")
                        await self.wait_power("off", timeout=30, cancellable=False)
                except Exception as exc:
                    self.notify("Automatische Standby-Wiederherstellung fehlgeschlagen: " + str(exc))
                    raise HomeAssistantError("Standby nicht bestätigt.") from exc

    async def key(self, *keys):
        if self.cancel:
            raise HomeAssistantError("Sicherung abgebrochen")
        await self.command("; sleep 0.15; ".join("input keyevent " + str(k) for k in keys))
        await asyncio.sleep(.35)

    async def xml(self):
        for _ in range(3):
            if self.cancel:
                raise HomeAssistantError("Sicherung abgebrochen")
            try:
                # Delete stale dump first; never accept an earlier screen after a failed dump.
                await self.command("rm -f " + PATH + "; uiautomator dump " + PATH + " 2>&1")
                raw = await self.command("cat " + PATH)
                start, end = raw.find("<?xml"), raw.rfind("</hierarchy>")
                if start >= 0 and end >= 0:
                    xml = raw[start:end + len("</hierarchy>")]
                    ET.fromstring(xml)
                    return xml
            except (ET.ParseError, TimeoutError, HomeAssistantError):
                pass
            await asyncio.sleep(1)
        raise HomeAssistantError("TV-Menü konnte nicht vollständig gelesen werden")

    @staticmethod
    def focus_label(root):
        for n in root.iter("node"):
            if n.get("focused") == "true":
                return " ".join(v for child in n.iter("node") for v in (child.get("text", ""), child.get("content-desc", "")) if v)
        return ""

    @staticmethod
    def label(node):
        return " ".join(dict.fromkeys(v for child in node.iter("node") for v in (child.get("text", ""), child.get("content-desc", "")) if v))

    @staticmethod
    def center(node):
        coords = re.findall(r"-?\d+", node.get("bounds", ""))
        if len(coords) != 4:
            return None
        x1, y1, x2, y2 = map(int, coords)
        return ((x1+x2)/2, (y1+y2)/2)

    async def select(self, label):
        # Only confirm a freshly verified focused item. No touch coordinates.
        for attempt in range(24):
            root = ET.fromstring(await self.xml())
            nodes = list(root.iter("node"))
            focused = next((n for n in nodes if n.get("focused") == "true"), None)
            targets = [n for n in nodes if n.get("focusable") == "true" and (n.get("content-desc") == label or any(c.get("text") == label for c in n.iter("node"))) and n.get("enabled") == "true"]
            # Prefer the smallest matching focusable container, not the whole RecyclerView.
            targets.sort(key=lambda n: len(list(n.iter("node"))))
            if not targets:
                await asyncio.sleep(.8)
                continue
            target = targets[0]
            if focused is target or (focused is not None and focused in list(target.iter("node"))):
                await self.key(23)
                return
            if focused is None:
                # The launcher sometimes has no focus until a D-pad event.
                await self.key(20)
                continue
            a, b = self.center(focused), self.center(target)
            if a is None or b is None:
                raise HomeAssistantError("Menüposition nicht bestimmbar: " + label)
            dx, dy = b[0]-a[0], b[1]-a[1]
            # Move one key at a time; reread the actual focus after each move.
            if abs(dy) > 85:
                key = 20 if dy > 0 else 19
            elif abs(dx) > 20:
                key = 22 if dx > 0 else 21
            elif abs(dy) > 10:
                key = 20 if dy > 0 else 19
            else:
                raise HomeAssistantError("Fokus mehrdeutig: " + label)
            await self.key(key)
        raise HomeAssistantError("Menüpunkt nicht sicher erreichbar: " + label)

    async def dismiss_screensaver(self):
        root = ET.fromstring(await self.xml())
        for _ in range(3):
            if not any(n.get("package") == "com.amazon.ftv.screensaver" for n in root.iter("node")):
                return
            await self.key(4)
            await asyncio.sleep(.5)
            root = ET.fromstring(await self.xml())
        raise HomeAssistantError("Bildschirmschoner konnte nicht beendet werden.")

    async def open_hdplus(self):
        await self.dismiss_screensaver()
        try:
            parse_page(await self.xml())
            return
        except ValueError:
            pass
        await self.command("am start -a android.settings.SETTINGS")
        await asyncio.sleep(3)
        await self.select("Live-TV")
        await self.select("Sender hinzufügen und verwalten")
        await self.select("HD+")
        for _ in range(5):
            try:
                parse_page(await self.xml())
                return
            except ValueError:
                await asyncio.sleep(1)
        raise HomeAssistantError("HD+-Senderliste nach Navigation nicht erkannt")

    async def start_import_trace(self, staged):
        stamp = (await self.command("date '+%m-%d %H:%M:%S.000'")).strip()
        if not re.fullmatch(r"\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}", stamp):
            raise HomeAssistantError("TV-Zeit für Importprotokoll nicht verfügbar.")
        data = await self.store.async_load() or {}
        data["import_trace"] = {"start": stamp, "path": staged["path"], "sha256": staged["sha256"], "created": datetime.now(timezone.utc).isoformat(), "dialog": [], "status": "started"}
        await self.store.async_save(data)

    async def capture_import_trace(self, dialog=None, status=None):
        data = await self.store.async_load() or {}
        trace = data.get("import_trace")
        if not trace:
            return None
        stamp = trace.get("start", "")
        if not re.fullmatch(r"\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}", stamp):
            return trace
        if dialog is not None:
            trace["dialog"] = dialog
        if status is not None:
            trace["status"] = status
        pattern = "Importing file|Import successful|Import failed|importCsv|importStationPreferences|Failed to parse line|No valid data to import|No selected stationGroup|ChannelListImport|ImportStationList|hasDuplicateNumber"
        try:
            raw = await self.command("logcat -d -v threadtime -T " + shlex.quote(stamp) + " 2>/dev/null | grep -iE " + shlex.quote(pattern) + " | tail -n 100; echo TRACE_END")
            if not raw.rstrip().endswith("TRACE_END"):
                trace["log_error"] = "Keine vollständige ADB-Antwort."
            else:
                trace["logs"] = raw.rstrip().rsplit("TRACE_END", 1)[0].strip()
                trace.pop("log_error", None)
        except Exception as exc:
            trace["log_error"] = str(exc)
        trace["captured"] = datetime.now(timezone.utc).isoformat()
        await self.store.async_save(data)
        return trace

    @staticmethod
    def trace_text(trace):
        if not trace:
            return "Noch kein Importprotokoll vorhanden."
        lines = ["Importprotokoll", "Soll-Datei: " + trace["path"], "Status: " + trace["status"], "Dialog nach Dateiauswahl:", *trace.get("dialog", []), "Amazon-Protokoll:", trace.get("logs") or "Keine passenden Meldungen vorhanden."]
        if trace.get("log_error"):
            lines.append("Protokollfehler: " + trace["log_error"])
        return "\n".join(lines)[:10000]

    async def diagnosis(self):
        try:
            await diagnose_saved(self, notify=False)
        except HomeAssistantError as exc:
            csv_text = "CSV-Diagnose: " + str(exc)
        else:
            data = await self.store.async_load() or {}
            csv_text = data.get("csv_diagnosis_text", "")
        data = await self.store.async_load() or {}
        original = data.get("native_original") or {}
        staged = data.get("staged") or {}
        broadcast = broadcast_diagnostic(data)
        legacy = "Original: " + original.get("name", "nicht vorhanden") + "\nSoll-Datei: " + staged.get("path", "nicht vorhanden") + "\n\n" + csv_text + "\n\n" + self.trace_text(data.get("import_trace"))
        self.notify((broadcast + "\n\n" if broadcast else "") + legacy)

    async def open_import(self):
        data = await self.store.async_load() or {}
        staged = data.get("staged")
        if not staged:
            raise HomeAssistantError("Zuerst CSV übertragen.")
        if not staged.get("original") and not staged.get("native_format"):
            raise HomeAssistantError("Altes CSV-Format. Bitte TV Guide CSV erneut übertragen.")
        path = staged.get("path", "")
        if not re.fullmatch(r"/storage/[A-Fa-f0-9]{4}-[A-Fa-f0-9]{4}/(?:FireTVChannelManager/)?HD\+_channel_order_\d{14}(?:_TVGuide)?\.csv", path):
            raise HomeAssistantError("Ungültiger Importpfad.")
        checksum = await self.command("sha256sum " + shlex.quote(path))
        if not checksum.split() or checksum.split()[0].lower() != staged.get("sha256"):
            raise HomeAssistantError("Importdatei fehlt oder wurde verändert.")
        self.notify("Importdialog wird geöffnet. Fernseher bitte nicht bedienen.")
        await self.open_hdplus()
        root = ET.fromstring(await self.xml())
        if not any(n.get("text") == "Sender importieren" for n in root.iter("node")):
            await self.key(82)
        await self.select("Sender importieren")
        root = ET.fromstring(await self.xml())
        labels = list(dict.fromkeys(v for node in root.iter("node") for v in (node.get("text", ""), node.get("content-desc", "")) if v))
        filename = path.rsplit("/", 1)[-1]
        if filename not in labels:
            self.notify("Importdatei wird vom Fernseher nicht angezeigt. Kein Import ausgelöst.\nDatei: " + filename + "\nMenü:\n" + "\n".join(labels)[:10000])
            raise HomeAssistantError("Importdatei nicht sichtbar: " + filename)
        await self.start_import_trace(staged)
        await self.select(filename)
        self.notify("Import läuft – warte auf bestätigten Abschluss.")
        for _ in range(15):
            root = ET.fromstring(await self.xml())
            labels = list(dict.fromkeys(v for node in root.iter("node") for v in (node.get("text", ""), node.get("content-desc", "")) if v))
            if import_completed(labels, filename, staged["count"]):
                await self.capture_import_trace(dialog=labels, status="completed")
                await self.select("Fertig")
                return
            await asyncio.sleep(1)
        await self.capture_import_trace(dialog=labels, status="unconfirmed")
        raise HomeAssistantError("Importabschluss nicht eindeutig bestätigt. Kein weiterer automatischer Tastendruck.")

    async def verify_order(self):
        data = await self.store.async_load() or {}
        staged = data.get("staged") or {}
        path = staged.get("path", "")
        if not re.fullmatch(r"/storage/[A-Fa-f0-9]{4}-[A-Fa-f0-9]{4}/(?:FireTVChannelManager/)?HD\+_channel_order_\d{14}(?:_TVGuide)?\.csv", path):
            raise HomeAssistantError("Zuerst CSV übertragen und importieren.")
        expected = await read_verified(self, path)
        if hashlib.sha256(expected).hexdigest() != staged.get("sha256"):
            raise HomeAssistantError("Importdatei verändert.")
        trace = data.get("import_trace")
        if trace and trace.get("sha256") == staged.get("sha256") and trace.get("status") == "file_selected":
            await self.capture_import_trace(status="checked_before_export")
            data = await self.store.async_load() or {}
        fresh_path, actual = await self.export_current()
        report = compare_exports(expected, actual)
        data["last_verification"] = {**report, "path": fresh_path, "sha256": hashlib.sha256(actual).hexdigest(), "actual_base64": base64.b64encode(actual).decode("ascii"), "expected_base64": base64.b64encode(expected).decode("ascii"), "expected_sha256": hashlib.sha256(expected).hexdigest(), "created": datetime.now(timezone.utc).isoformat()}
        await self.store.async_save(data)
        diffs = report["differences"]
        self.notify(f"Frischer TV-Export: {fresh_path}\nSoll: {report['expected_count']} Sender; Ist: {report['actual_count']} Sender.\nDVB-Bestand identisch: {report['same_inventory']}; eindeutige Programmplätze: {report['unique_slots']}.\nAbweichende Plätze: {len(diffs)}.\n" + ("\n".join(diffs[:60]) if diffs else ("Reihenfolge verifiziert." if report["verified"] else "Bestand nicht verifiziert.")) + ("\nWeitere Abweichungen lokal gespeichert." if len(diffs)>60 else ""))
        return report

    async def open_broadcast_group(self, group):
        """Open only a freshly confirmed, configured native broadcast group."""
        overview = await read_broadcast_overview(self)
        matches = [g for g in configured_broadcast_groups(overview)
                   if g["label"] == group["label"] and g["channel_count"] == group["channel_count"]]
        if len(matches) != 1:
            raise HomeAssistantError("Broadcast-Senderliste hat sich geändert.")
        await self.select(group["label"])
        for _ in range(5):
            root = ET.fromstring(await self.xml())
            names = [n.get("text") for n in root.iter("node")
                     if n.get("resource-id") == "com.amazon.tv.livetv:id/station_list_editor_station_group_name"]
            counts = [COUNT.fullmatch(n.get("text", "")) for n in root.iter("node")]
            totals = {int(m.group(1)) for m in counts if m}
            if names == [group["label"]] and totals == {group["channel_count"]}:
                return
            await asyncio.sleep(1)
        raise HomeAssistantError("Native Broadcast-Senderliste nicht eindeutig erkannt.")

    async def export_current(self, group=None):
        generic = group is not None and group["label"] != "HD+"
        before = await export_paths(self, all_broadcast=generic)
        self.notify("Aktuelle Senderliste wird exportiert. Fernseher bitte nicht bedienen.")
        if generic:
            await self.open_broadcast_group(group)
        else:
            await self.open_hdplus()
        root = ET.fromstring(await self.xml())
        labels = {n.get("text", "") for n in root.iter("node")}
        if "Sender exportieren" not in labels:
            await self.key(82)
        if generic:
            root = ET.fromstring(await self.xml())
            if not any(n.get("text") == "Sender exportieren" for n in root.iter("node")):
                raise HomeAssistantError("Kein nativer Senderexport für " + group["label"] + " sichtbar.")
        await self.select("Sender exportieren")
        # Only confirm the known export dialog; never confirm an unknown screen.
        root = ET.fromstring(await self.xml())
        labels = [v for n in root.iter("node") for v in (n.get("text", ""), n.get("content-desc", "")) if v]
        joined = " ".join(labels).casefold()
        if "weiter" in [v.casefold() for v in labels] and ("usb" in joined or "export" in joined):
            await self.select("Weiter")
        elif "weiter" in [v.casefold() for v in labels]:
            raise HomeAssistantError("Unbekannter Exportdialog: " + " | ".join(labels)[:1500])
        for _ in range(20):
            if self.cancel:
                raise HomeAssistantError("Prüfung abgebrochen.")
            fresh = await export_paths(self, all_broadcast=generic) - before
            if len(fresh) > 1:
                raise HomeAssistantError("Mehrere neue Exporte; Prüfung nicht eindeutig.")
            if fresh:
                fresh_path = next(iter(fresh))
                await asyncio.sleep(2)
                actual = await read_verified(self, fresh_path)
                return fresh_path, actual
            await asyncio.sleep(2)
        raise HomeAssistantError("Kein neuer nativer Export gefunden; keine Reihenfolge bestätigt.")

    async def synchronize(self, original=False):
        if await self.power_state() != "on":
            raise HomeAssistantError("Fernseher zuerst einschalten (Wake-on-LAN bleibt separat).")
        self.notify("1/4 – Broadcast-Senderbestand prüfen und sichern.")
        overview = await read_broadcast_overview(self)
        active = configured_broadcast_groups(overview)
        # Invalidate old tuning maps before a different or incomplete broadcast workflow.
        if len(active) != 1 or active[0]["label"] != "HD+":
            data = await self.store.async_load() or {}
            data["broadcast_experimental_active"] = True
            data.pop("broadcast_tuning", None)
            await self.store.async_save(data)
        if len(active) == 1 and active[0]["label"] != "HD+":
            group = active[0]
            data = await self.store.async_load() or {}
            saved = data.get("broadcast_original") if original else None
            if original and not saved:
                raise HomeAssistantError("Broadcast-Originalsicherung fehlt.")
            archive = await backup_broadcast_groups(self, overview)
            if not archive["complete"]:
                raise HomeAssistantError("Broadcast-Sicherung unvollständig. Keine Sender verändert.")
            guide = None
            if not original:
                preview = await save_broadcast_preview(self, archive)
                guide = [{"id": e["guide_id"], "name": e["name"]} for e in preview["entries"]]
            self.notify("Experimenteller Broadcast-Import – Originalsicherung vorhanden.")
            report = await run_experimental(self, group, archive, original=saved, guide=guide)
            self.notify(f"Experimentelle Broadcast-Senderliste geprüft: {report['count']} Sender." +
                        (" Import verifiziert." if report["changed"] else " Keine Änderung erforderlich."))
            return
        if len(active) != 1 or active[0]["native_export"] != "verified_hdplus":
            if original:
                data = await self.store.async_load() or {}
                saved = data.get("broadcast_original")
                if not saved:
                    raise HomeAssistantError("Vollständige Broadcast-Originalsicherung fehlt. Keine Sender verändert.")
                archive = await backup_broadcast_groups(self, overview)
                if not archive["complete"]:
                    raise HomeAssistantError("Aktueller Broadcast-Export unvollständig. Keine Sender verändert.")
                report = plan_broadcast_restore(saved, archive)
                data = await self.store.async_load() or {}
                data["broadcast_restore_preview"] = report
                await self.store.async_save(data)
                if not report["same_inventory"]:
                    raise HomeAssistantError("Broadcast-Senderbestand hat sich geändert. Wiederherstellung gestoppt.")
                raise HomeAssistantError(f"Original und aktueller Broadcast-Bestand geprüft: {report['current_count']} Sender. "
                                         "Nativer Import noch nicht verifiziert. Keine Sender verändert.")
            archive = await backup_broadcast_groups(self, overview)
            count = sum(e["verified_count"] or 0 for e in archive["groups"])
            message = f"Broadcast-Sicherung: {count} von {archive['expected_count']} Sendern geprüft."
            if archive["complete"]:
                preview = await save_broadcast_preview(self, archive)
                message += f" TV Guide: {preview['matched']} von {preview['requested']} zugeordnet."
                if preview["duplicate_slots"]:
                    message += f" {len(preview['duplicate_slots'])} gruppenübergreifend doppelte Programmplätze."
            raise HomeAssistantError(message +
                                     " Import für diese Empfangsarten noch nicht verifiziert. Keine Sender verändert.")
        group = require_verified_sync_groups(overview)
        fresh_path, current = await self.export_current()
        verify_broadcast_export(group, current)
        if original:
            data = await self.store.async_load() or {}
            saved = data.get("native_original") or {}
            if not saved.get("base64"):
                raise HomeAssistantError("Originalsicherung fehlt.")
            previous = base64.b64decode(saved["base64"], validate=True)
            if not compare_exports(previous, current)["same_inventory"]:
                raise HomeAssistantError("Aktueller Senderbestand unterscheidet sich von der Originalsicherung. Wiederherstellung gestoppt.")
        else:
            await prepare(self, notify=False, source_path=fresh_path, source_raw=current)
        await stage(self, original=original)
        self.notify("2/4 – Native Importdatei öffnen.")
        await self.open_import()
        self.notify("3/4 – Import abgeschlossen. Senderreihenfolge überprüfen.")
        report = await self.verify_order()
        if not report["verified"]:
            raise HomeAssistantError(f"Import nicht verifiziert: {len(report['differences'])} abweichende Plätze. Diagnose anzeigen.")
        data = await self.store.async_load() or {}
        data.pop("broadcast_experimental_active", None)
        data.pop("broadcast_tuning", None)
        await self.store.async_save(data)
        try:
            removed = await cleanup_after_verified_sync(self)
            cleanup = f" USB: {removed} alte HD+-Dateien entfernt."
        except Exception as exc:
            cleanup = f" USB-Bereinigung nicht vollständig: {exc}"
        self.notify(f"4/4 – {'Original wiederhergestellt' if original else 'TV Guide synchronisiert'}. {report['actual_count']} Sender; keine abweichenden Programmplätze." + cleanup)


async def async_setup_entry(hass, entry, async_add_entities):
    manager = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([ManagerButton(entry, manager, "transfer")])
    async_add_entities([RemoteButton(entry, manager, kind) for kind in REMOTE_KEYS])
    async_add_entities([USBButton(entry, manager, kind) for kind in ("list", "cleanup")])
    async_add_entities([TurnstileExportButton(entry, manager), TurnstileInspectButton(entry, manager)])


class ManagerButton(ButtonEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_name = "TV Guide synchronisieren"

    def __init__(self, entry, manager, kind):
        self.manager, self.kind = manager, kind
        self._attr_unique_id = f"{entry.entry_id}_{kind}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name="Smart TV Manager for Amazon Fire TV", manufacturer="Fire TV", model="Fire TV Smart TV")

    async def async_press(self):
        await run_operation(self.manager, self.kind)


class RemoteButton(ButtonEntity):
    """Expose remote commands as ordinary Home Assistant buttons."""
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, entry, manager, kind):
        self.manager, self.kind = manager, kind
        _, self._attr_name, self._attr_icon = REMOTE_KEYS[kind]
        self._attr_unique_id = f"{entry.entry_id}_remote_{kind}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name="Smart TV Manager for Amazon Fire TV", manufacturer="Fire TV", model="Fire TV Smart TV")

    async def async_press(self):
        await press_remote_key(self.manager, self.kind)


class USBButton(ButtonEntity):
    """Device configuration controls; run only on explicit press."""
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry, manager, kind):
        self.manager, self.kind = manager, kind
        self._attr_unique_id = f"{entry.entry_id}_usb_{kind}"
        self._attr_name, self._attr_icon = (
            ("USB – Dateien anzeigen", "mdi:folder-open")
            if kind == "list" else ("USB – Alte Senderlisten löschen", "mdi:delete-sweep"))
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name="Smart TV Manager for Amazon Fire TV", manufacturer="Fire TV", model="Fire TV Smart TV")

    async def async_press(self):
        try:
            report = await usb_action(self.manager, self.kind, confirm=self.kind == "cleanup")
            message = format_usb_report(report)
        except HomeAssistantError as exc:
            message = str(exc)
            raise
        finally:
            if "message" in locals():
                persistent_notification.async_create(self.manager.hass, message,
                    title="Fire TV – USB-Dateien",
                    notification_id=self.manager.notification_id + "_usb")


class TurnstileExportButton(ButtonEntity):
    """Temporary diagnostic, no automatic device action."""
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "TV-System-APKs exportieren"
    _attr_icon = "mdi:package-down"

    def __init__(self, entry, manager):
        self.manager = manager
        self._attr_unique_id = f"{entry.entry_id}_turnstile_export"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name="Smart TV Manager for Amazon Fire TV", manufacturer="Fire TV", model="Fire TV Smart TV")

    async def async_press(self):
        try:
            link = await export_turnstile(self.manager, system=True)
            message = "[TV-System-APKs herunterladen](" + link + ")\n\nEinmaliger Download, 10 Minuten gültig. APK-Dateien, Prüfsummen und eventuell fehlende Pakete im ZIP. Nichts auf dem Fernseher installiert. Bei Bedarf Link in neuem Tab öffnen (Rechtsklick)."
        except Exception as exc:
            message = "Export fehlgeschlagen: " + str(exc)
            raise HomeAssistantError(message) from exc
        finally:
            persistent_notification.async_create(self.manager.hass, message,
                title="Fire TV – System-Export",
                notification_id=self.manager.notification_id + "_turnstile")


class TurnstileInspectButton(ButtonEntity):
    """Read only documented REST responses after optional pairing."""
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "HTTPS-Gerätestatus abfragen"
    _attr_icon = "mdi:lan-connect"

    def __init__(self, entry, manager):
        self.entry, self.manager = entry, manager
        self._attr_unique_id = f"{entry.entry_id}_https_inspect"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name="Smart TV Manager for Amazon Fire TV", manufacturer="Fire TV", model="Fire TV Smart TV")

    async def async_press(self):
        try:
            entry = self.manager.hass.config_entries.async_get_entry(self.entry.entry_id)
            report = await inspect_turnstile(self.manager.hass, entry)
            message = json.dumps(report, ensure_ascii=False, indent=2)
            message = "HTTPS – GET-Antworten:\n\n" + "\n".join("    " + line for line in message[:30000].splitlines())
        except HomeAssistantError as exc:
            message = str(exc)
            raise
        finally:
            if "message" in locals():
                persistent_notification.async_create(self.manager.hass, message,
                    title="Fire TV – HTTPS-Diagnose",
                    notification_id=self.manager.notification_id + "_https")
