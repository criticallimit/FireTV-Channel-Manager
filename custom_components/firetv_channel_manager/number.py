"""Native numeric programme input with integer stepper."""
import math
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from .tuning import tune_number, verified_rows

DOMAIN = "firetv_channel_manager"


async def async_setup_entry(hass, entry, async_add_entities):
    entity = ProgrammeNumber(entry, hass.data[DOMAIN][entry.entry_id])
    await entity.refresh(write=False)
    async_add_entities([entity])


class ProgrammeNumber(NumberEntity):
    _attr_has_entity_name = True
    _attr_name = "Programmplatz einstellen"
    _attr_icon = "mdi:numeric"
    _attr_should_poll = False
    _attr_mode = NumberMode.BOX
    _attr_native_step = 1

    def __init__(self, entry, manager):
        self.manager = manager
        self._attr_unique_id = f"{entry.entry_id}_programme_number"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name="Smart TV Manager for Amazon Fire TV", manufacturer="Fire TV", model="Fire TV Smart TV")
        self._attr_native_value = None
        self._attr_native_min_value = 1
        self._attr_native_max_value = 1
        self._attr_available = False
        self._slots = set()

    async def refresh(self, write=True):
        """Read HA storage only. Refresh must never tune the television."""
        try:
            rows = verified_rows(await self.manager.store.async_load() or {})
            slots = {int(row[1]) for row in rows if 1 <= int(row[1]) <= 99999}
        except HomeAssistantError:
            slots = set()
        self._slots = slots
        self._attr_available = bool(slots)
        self._attr_native_min_value = min(slots, default=1)
        self._attr_native_max_value = max(slots, default=1)
        self.apply_playback(getattr(self.manager, "playback_report", {}), write=False)
        if write:
            self.async_write_ha_state()

    def apply_playback(self, report, write=True):
        """Reflect observed TV position without calling the tune action."""
        report = report or {}
        value = report.get("number") if report.get("status") == "live_tv" else None
        value = value if type(value) is int and value in self._slots else None
        if self._attr_native_value != value:
            self._attr_native_value = value
            if write:
                self.async_write_ha_state()

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.manager.programme_refresh = self.refresh
        self.manager.programme_observed = self.apply_playback
        self.apply_playback(getattr(self.manager, "playback_report", {}))

    async def async_will_remove_from_hass(self):
        if getattr(self.manager, "programme_refresh", None) == self.refresh:
            self.manager.programme_refresh = None
        if getattr(self.manager, "programme_observed", None) == self.apply_playback:
            self.manager.programme_observed = None
        await super().async_will_remove_from_hass()

    async def async_set_native_value(self, value):
        if (type(value) not in (int, float) or not math.isfinite(value)
                or value != int(value) or not self._attr_available
                or int(value) not in self._slots):
            raise HomeAssistantError("Programmplatz nicht in der geprüften Senderliste.")
        await tune_number(self.manager, int(value))
        # The next playback sample, not the command acknowledgement, sets the value.
