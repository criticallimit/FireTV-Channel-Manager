"""Scrollable programme selection from the locally verified channel list."""
from homeassistant.components.select import SelectEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from .tuning import tune_number, verified_rows

DOMAIN = "firetv_channel_manager"


async def async_setup_entry(hass, entry, async_add_entities):
    entity = ProgrammeSelect(entry, hass.data[DOMAIN][entry.entry_id])
    await entity.refresh(write=False)
    async_add_entities([entity])


class ProgrammeSelect(SelectEntity):
    _attr_has_entity_name = True
    _attr_name = "Programmplatz einstellen"
    _attr_icon = "mdi:numeric"
    _attr_should_poll = False

    def __init__(self, entry, manager):
        self.manager = manager
        self._attr_unique_id = f"{entry.entry_id}_programme_number"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name="Fire TV Channel Manager", manufacturer="Fire TV", model="HD+ Senderverwaltung")
        self._attr_options = ["1"]
        self._attr_current_option = "1"
        self._attr_available = False

    async def refresh(self, write=True):
        """Read HA storage only; never send a command on startup/refresh."""
        try:
            rows = verified_rows(await self.manager.store.async_load() or {})
            options = [str(n) for n in sorted({int(row[1]) for row in rows if 1 <= int(row[1]) <= 99999})]
        except HomeAssistantError:
            options = []
        self._attr_available = bool(options)
        self._attr_options = options or ["1"]
        if self._attr_current_option not in self._attr_options:
            self._attr_current_option = self._attr_options[0]
        if write:
            self.async_write_ha_state()

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.manager.programme_refresh = self.refresh

    async def async_will_remove_from_hass(self):
        if getattr(self.manager, "programme_refresh", None) == self.refresh:
            self.manager.programme_refresh = None
        await super().async_will_remove_from_hass()

    async def async_select_option(self, option):
        if not self._attr_available or option not in self._attr_options:
            raise HomeAssistantError("Programmplatz nicht in der geprüften Senderliste.")
        result = await tune_number(self.manager, int(option))
        self._attr_current_option = str(result["number"])
        self.async_write_ha_state()
