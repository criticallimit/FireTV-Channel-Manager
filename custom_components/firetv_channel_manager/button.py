import asyncio
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from homeassistant.components.button import ButtonEntity
from homeassistant.components import persistent_notification
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.storage import Store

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

class Manager:
    def __init__(self, hass, entry):
        self.hass = hass
        self.entity = entry.data["entity_id"]
        self.store = Store(hass, 1, DOMAIN + "." + entry.entry_id)
        self.lock = asyncio.Lock()
        self.notification_id = DOMAIN + "_" + entry.entry_id
        self.cancel = False

    def notify(self, message):
        persistent_notification.async_create(self.hass, message, title="Fire TV Channel Manager", notification_id=self.notification_id)

    async def command(self, command):
        result = await self.hass.services.async_call("androidtv", "adb_command", {"entity_id": self.entity, "command": command}, blocking=True, return_response=True)
        for value in (result or {}).values():
            if isinstance(value, dict) and value.get("adb_response") is not None:
                return str(value["adb_response"])
        return ""

    async def key(self, *keys):
        await self.command("; ".join("input keyevent " + str(k) for k in keys))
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

    async def expect_focus(self, label):
        root = ET.fromstring(await self.xml())
        if label not in self.focus_label(root):
            raise HomeAssistantError("Navigation gestoppt: erwartet " + label + ", gefunden " + self.focus_label(root))

    async def open_hdplus(self):
        # If already on the right screen, do not navigate blindly.
        try:
            xml = await self.xml()
            parse_page(xml)
            return
        except ValueError:
            pass
        await self.command("am start -a android.settings.SETTINGS")
        await asyncio.sleep(2)
        await self.expect_focus("Einstellungen durchsuchen")
        await self.key(20, 20, 22, 22, 22)
        await self.expect_focus("Live-TV")
        await self.key(23)
        await self.expect_focus("Sendersuche")
        await self.key(20, 20, 20)
        await self.expect_focus("Sender hinzufügen und verwalten")
        await self.key(23)
        await self.expect_focus("Lieblingssender")
        await self.key(20)
        await self.expect_focus("HD+")
        await self.key(23)
        await asyncio.sleep(2)
        parse_page(await self.xml())

    async def backup(self):
        self.cancel = False
        self.notify("Sicherung startet. Fernseher eingeschaltet lassen und nicht bedienen.")
        await self.open_hdplus()
        xml = await self.xml()
        root, total, rows, focus = parse_page(xml)
        if 1 not in rows:
            raise HomeAssistantError("Bitte HD+-Liste am Anfang öffnen; keine Sicherung überschrieben.")
        # From initial filter pill move down into list; verify focus before further navigation.
        if focus is not None and "pill_root" in focus.get("resource-id", ""):
            await self.key(20)
        gathered = {}
        last_max = 0
        stalls = 0
        for step in range(total * 2 + 20):
            if self.cancel:
                raise HomeAssistantError("Sicherung abgebrochen")
            root, reported, rows, focus = parse_page(await self.xml())
            if reported != total:
                raise HomeAssistantError("Senderanzahl hat sich während der Sicherung geändert")
            for number, row in rows.items():
                if number in gathered and gathered[number] != row:
                    raise HomeAssistantError("Senderliste hat sich während der Sicherung geändert")
                gathered[number] = row
            self.notify(f"HD+-Sicherung: {len(gathered)} von {total} Sendern erfasst.")
            if len(gathered) == total:
                if sorted(gathered) != list(range(1, total + 1)):
                    raise HomeAssistantError("Programmplätze nicht lückenlos; keine Sicherung überschrieben")
                current = {"source": "HD+", "created": datetime.now(timezone.utc).isoformat(), "count": total, "channels": [gathered[i] for i in sorted(gathered)]}
                existing = await self.store.async_load() or {}
                await self.store.async_save({"original": existing.get("original") or current, "latest": current})
                self.notify(f"Sicherung vollständig: {total} HD+-Sender. Originalsicherung bleibt erhalten.")
                return
            # Verify focus belongs to a channel row, never press OK or operate edit buttons.
            if focus is None:
                raise HomeAssistantError("Kein fokussierter Sender erkannt")
            labels = [n.get("text", "") for n in focus.iter("node")]
            if not any(ROW.fullmatch(v) for v in labels):
                # Some firmware focuses a child instead of the row; require its enclosing row.
                parent = {child: node for node in root.iter("node") for child in node}
                node = focus
                found = False
                while node in parent:
                    node = parent[node]
                    matches = [v for n in node.iter("node") if ROW.fullmatch(v := n.get("text", ""))]
                    if len(matches) == 1:
                        found = True
                        break
                    if len(matches) > 1:
                        break
                if not found:
                    raise HomeAssistantError("Fokus liegt nicht auf einer Senderzeile; keine Tasten gesendet")
            maximum = max(gathered)
            stalls = stalls + 1 if maximum == last_max else 0
            last_max = maximum
            if stalls >= 5:
                raise HomeAssistantError("Liste bewegt sich nicht weiter; keine Sicherung überschrieben")
            await self.key(20, 20, 20, 20)
        raise HomeAssistantError("Sicherung nicht vollständig; keine Sicherung überschrieben")

    async def status(self):
        data = await self.store.async_load() or {}
        latest = data.get("latest")
        if not latest:
            self.notify("Noch keine vollständige Sicherung vorhanden.")
        else:
            self.notify(f"Letzte Sicherung: {latest['count']} Sender, {latest['created']}. Original: {data['original']['created']}.")

async def async_setup_entry(hass, entry, async_add_entities):
    manager = Manager(hass, entry)
    async_add_entities([ManagerButton(entry, manager, kind) for kind in ("backup", "cancel", "status")])

class ManagerButton(ButtonEntity):
    _attr_has_entity_name = True
    def __init__(self, entry, manager, kind):
        self.manager, self.kind = manager, kind
        self._attr_unique_id = f"{entry.entry_id}_{kind}"
        self._attr_name = {"backup": "HD+ Senderliste sichern", "cancel": "Sicherung abbrechen", "status": "Sicherungsstatus anzeigen"}[kind]
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name="Fire TV Channel Manager", manufacturer="Fire TV", model="HD+ Senderverwaltung")
    async def async_press(self):
        m = self.manager
        if self.kind == "cancel":
            m.cancel = True
            return
        if self.kind == "status":
            await m.status()
            return
        if m.lock.locked():
            raise HomeAssistantError("Sicherung läuft bereits")
        async with m.lock:
            try:
                await m.backup()
            except Exception as exc:
                m.notify("Sicherung gestoppt: " + str(exc))
                raise HomeAssistantError(str(exc)) from exc
