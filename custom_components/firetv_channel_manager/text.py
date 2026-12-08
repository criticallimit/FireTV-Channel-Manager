"""Direct programme number entry, not a sensor for the current channel."""
import re
from homeassistant.components.text import TextEntity, TextMode
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from .tuning import tune_number

DOMAIN = "firetv_channel_manager"

async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([ProgrammeNumber(entry, hass.data[DOMAIN][entry.entry_id])])

class ProgrammeNumber(TextEntity):
    _attr_has_entity_name = True
    _attr_name = "Programmplatz einstellen"
    _attr_icon = "mdi:numeric"
    _attr_mode = TextMode.TEXT
    _attr_native_min = 1
    _attr_native_max = 5
    _attr_pattern = r"[0-9]{1,5}"
    _attr_should_poll = False
    _attr_native_value = None

    def __init__(self, entry, manager):
        self.manager = manager
        self._attr_unique_id = f"{entry.entry_id}_programme_number"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name="Fire TV Channel Manager", manufacturer="Fire TV", model="HD+ Senderverwaltung")

    async def async_set_value(self, value):
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,5}", value):
            raise HomeAssistantError("Bitte eine gültige Programmplatznummer eingeben.")
        result = await tune_number(self.manager, int(value))
        self._attr_native_value = str(result["number"])
        self.async_write_ha_state()
