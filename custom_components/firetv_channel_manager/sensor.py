"""Current broadcast channel sensor; read-only and no key dispatch."""
from datetime import timedelta
from homeassistant.components.sensor import SensorEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from .playback import CURRENT_COMMAND, STARTUP_COMMAND, parse_probe, PlaybackTracker
from .tuning import verified_rows

DOMAIN = "firetv_channel_manager"
SCAN_INTERVAL = timedelta(seconds=15)


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([CurrentChannel(entry, hass.data[DOMAIN][entry.entry_id])], True)


class CurrentChannel(SensorEntity):
    _attr_has_entity_name = True
    _attr_name = "Aktueller TV-Sender"
    _attr_icon = "mdi:television"
    _attr_native_value = None
    _attr_available = False

    def __init__(self, entry, manager):
        self.manager = manager
        self.tracker = PlaybackTracker()
        self._initial_sample = True
        self._attr_unique_id = f"{entry.entry_id}_current_channel"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)},
                                            name="Smart TV Manager for Amazon Fire TV",
                                            manufacturer="Fire TV", model="Fire TV Smart TV")
        self._attr_extra_state_attributes = {}

    async def async_update(self):
        # Never contend with native import/export or remote controls.
        if self.manager.lock.locked():
            self.tracker.reset()
            self._attr_native_value = None
            self._attr_available = False
            self._attr_extra_state_attributes = {"status": "busy"}
            return
        async with self.manager.lock:
            try:
                startup = self._initial_sample
                command = STARTUP_COMMAND if startup else CURRENT_COMMAND
                sections = parse_probe(await self.manager.command(command))
                try:
                    rows = verified_rows(await self.manager.store.async_load() or {})
                except HomeAssistantError:
                    rows = ()
                report = self.tracker.update(sections, rows, startup=startup)
                self._initial_sample = False
            except (HomeAssistantError, OSError, ValueError):
                self.tracker.reset()
                self._attr_native_value = None
                self._attr_available = False
                self._attr_extra_state_attributes = {"status": "unavailable"}
                return
            self._attr_available = True
            self._attr_native_value = report.pop("name")
            self._attr_extra_state_attributes = report
