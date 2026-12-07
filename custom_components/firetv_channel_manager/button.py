import asyncio
from pathlib import Path
import tempfile
import shutil
import re
from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.components import persistent_notification

DOMAIN = "firetv_channel_manager"
PACKAGE = "de.criticallimit.channelprobe.v012"

async def async_setup_entry(hass, entry, async_add_entities):
    lock = asyncio.Lock()
    async_add_entities([ProbeButton(entry, lock, kind) for kind in ("install", "diagnose", "result")])

class ProbeButton(ButtonEntity):
    _attr_has_entity_name = True
    def __init__(self, entry, lock, kind):
        self.entry, self.lock, self.kind = entry, lock, kind
        self.entity = entry.data["entity_id"]
        self._attr_unique_id = f"{entry.entry_id}_{kind}"
        self._attr_name = {"install":"Diagnose-App installieren","diagnose":"Senderzugriff prüfen","result":"Diagnoseergebnis anzeigen"}[kind]
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name="Fire TV Channel Manager", manufacturer="Fire TV", model="Senderdiagnose")
    async def command(self, command):
        result = await self.hass.services.async_call("androidtv", "adb_command", {"entity_id": self.entity, "command": command}, blocking=True, return_response=True)
        return str((result or {}).get(self.entity, {}).get("adb_response", ""))
    async def async_press(self):
        async with self.lock:
            if self.hass.states.get(self.entity) is None:
                raise HomeAssistantError("ADB-Gerät nicht verfügbar")
            if self.kind == "install":
                apk = Path(__file__).with_name("channelprobe.apk")
                def stage():
                    if not apk.is_file():
                        raise HomeAssistantError("APK fehlt. Marketplace-Release installieren.")
                    folder = Path(self.hass.config.path("www"))
                    folder.mkdir(exist_ok=True)
                    with tempfile.NamedTemporaryFile(dir=folder, suffix=".apk", delete=False) as out:
                        try:
                            with apk.open("rb") as src:
                                shutil.copyfileobj(src, out)
                        except BaseException:
                            Path(out.name).unlink(missing_ok=True)
                            raise
                        return out.name
                path = await self.hass.async_add_executor_job(stage)
                try:
                    remote = "/data/local/tmp/firetv_channelprobe.apk"
                    await self.hass.services.async_call("androidtv", "upload", {"entity_id":self.entity, "local_path":path, "device_path":remote}, blocking=True)
                    result = await self.command("pm install -r " + remote)
                    if not re.search(r"(?m)^Success\s*$", result):
                        raise HomeAssistantError("Installation nicht bestätigt: " + result)
                    persistent_notification.async_create(self.hass, "Diagnose-App installiert. Jetzt Senderzugriff prüfen.", title="Fire TV Channel Manager")
                finally:
                    await self.hass.async_add_executor_job(Path(path).unlink, True)
            elif self.kind == "diagnose":
                result = await self.command("am start -S -n " + PACKAGE + "/de.criticallimit.channelprobe.MainActivity --ez auto_close true")
                if "Error" in result or "Exception" in result:
                    raise HomeAssistantError(result)
                for _ in range(15):
                    await asyncio.sleep(2)
                    report = await self.command("logcat -d --pid=$(pidof " + PACKAGE + ") -s ChannelProbe:I")
                    if "DIAGNOSE_012_COMPLETE" in report:
                        persistent_notification.async_create(self.hass, report[-12000:], title="Fire TV Channel Manager")
                        break
                else:
                    persistent_notification.async_create(self.hass, "Diagnose noch nicht bestätigt. Ergebnis später über den Ergebnis-Button abrufen.", title="Fire TV Channel Manager")
            else:
                result = await self.command("logcat -d -s ChannelProbe:I")
                persistent_notification.async_create(self.hass, result[-12000:] or "Keine Diagnose vorhanden", title="Fire TV Channel Manager")
