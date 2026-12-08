from homeassistant.components.switch import SwitchEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.core import callback

DOMAIN = "firetv_channel_manager"

async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([TelevisionSwitch(entry, hass.data[DOMAIN][entry.entry_id])])

class TelevisionSwitch(SwitchEntity):
    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_name = "Fernseher"
    _attr_icon = "mdi:television"
    _attr_is_on = None
    _attr_available = False

    def __init__(self, entry, manager):
        self.manager = manager
        self._attr_unique_id = f"{entry.entry_id}_power"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name="Smart TV Manager for Amazon Fire TV", manufacturer="Fire TV", model="Fire TV Smart TV")

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if self.manager.transport is not None:
            state = await self.manager.power_state()
            self._attr_available = True
            self._attr_is_on = state == "on" if state in ("on", "off") else None
            self.async_write_ha_state()
            return
        self.async_on_remove(async_track_state_change_event(
            self.hass, [self.manager.entity], self._source_changed
        ))
        self._apply_source(self.hass.states.get(self.manager.entity))

    @callback
    def _apply_source(self, state):
        value = state.state if state is not None else "unknown"
        if value in ("off", "standby"):
            self._attr_available = True
            self._attr_is_on = False
        elif value in ("on", "idle", "playing", "paused", "buffering"):
            self._attr_available = True
            self._attr_is_on = True
        else:
            self._attr_available = False
            self._attr_is_on = None
        self.async_write_ha_state()

    @callback
    def _source_changed(self, event):
        self._apply_source(event.data.get("new_state"))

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
                self._attr_available = self.manager.transport is not None or state in ("on", "off")
                self._attr_is_on = state == "on" if state in ("on", "off") else None
                self.async_write_ha_state()

    async def async_turn_on(self, **kwargs):
        await self._change("on")

    async def async_turn_off(self, **kwargs):
        await self._change("off")
