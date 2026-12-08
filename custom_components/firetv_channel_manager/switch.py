from datetime import timedelta

from homeassistant.components.switch import SwitchEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo

DOMAIN = "firetv_channel_manager"
SCAN_INTERVAL = timedelta(seconds=15)

async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([TelevisionSwitch(entry, hass.data[DOMAIN][entry.entry_id])], True)

class TelevisionSwitch(SwitchEntity):
    _attr_has_entity_name = True
    _attr_name = "Fernseher"
    _attr_icon = "mdi:television"
    _attr_is_on = None
    _attr_available = False

    def __init__(self, entry, manager):
        self.manager = manager
        self._attr_unique_id = f"{entry.entry_id}_power"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name="Fire TV Channel Manager", manufacturer="Fire TV", model="HD+ Senderverwaltung")

    async def async_update(self):
        if self.manager.lock.locked():
            return
        async with self.manager.lock:
            try:
                state = await self.manager.power_state()
            except Exception:
                state = "unknown"
            self._attr_available = state in ("on", "off")
            self._attr_is_on = state == "on" if self._attr_available else None

    async def _change(self, expected):
        if self.manager.lock.locked():
            raise HomeAssistantError("Senderverwaltung läuft bereits. TV-Steuerung vorübergehend gesperrt.")
        async with self.manager.lock:
            self.manager.cancel = False
            try:
                await self.manager.set_power(expected)
            finally:
                try:
                    state = await self.manager.power_state()
                except Exception:
                    state = "unknown"
                self._attr_available = state in ("on", "off")
                self._attr_is_on = state == "on" if self._attr_available else None
                self.async_write_ha_state()

    async def async_turn_on(self, **kwargs):
        await self._change("on")

    async def async_turn_off(self, **kwargs):
        await self._change("off")
