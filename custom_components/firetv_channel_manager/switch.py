import asyncio

from homeassistant.components.switch import SwitchEntity
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.core import callback
from .playback import publish_power
from .operations import control_access

DOMAIN = "firetv_channel_manager"

async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([TelevisionSwitch(entry, hass.data[DOMAIN][entry.entry_id])])

class TelevisionSwitch(SwitchEntity, RestoreEntity):
    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_name = "Fernseher"
    _attr_icon = "mdi:television"
    _attr_is_on = None
    _attr_available = False
    _attr_assumed_state = False

    def __init__(self, entry, manager):
        self.manager = manager
        self._power_task = None
        self._power_target = None
        self._power_confirmed = False
        self._attr_unique_id = f"{entry.entry_id}_power"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name="Smart TV Manager for Amazon Fire TV", manufacturer="Fire TV", model="Fire TV Smart TV")

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if self.manager.transport is not None:
            last = await self.async_get_last_state()
            self._attr_available = True
            self._power_confirmed = False
            if last is not None and last.state in ("on", "off"):
                self._attr_is_on = last.state == "on"
            self.manager.power_observed = self._apply_power
            # A concurrent startup sample takes priority over restored state.
            state = getattr(self.manager, "observed_power", None)
            if state in ("on", "off"):
                self._attr_is_on = state == "on"
                self._power_confirmed = getattr(self.manager, "power_confirmed", True)
            self.async_write_ha_state()
            return
        self.async_on_remove(async_track_state_change_event(
            self.hass, [self.manager.entity], self._source_changed
        ))
        self._apply_source(self.hass.states.get(self.manager.entity))

    async def async_will_remove_from_hass(self):
        if getattr(self.manager, "power_observed", None) == self._apply_power:
            self.manager.power_observed = None
        await super().async_will_remove_from_hass()

    @callback
    def _apply_power(self, state):
        if state not in ("on", "off"):
            # Retain the last observed value, not a guess that loss of ADB means off.
            # Expose stale status explicitly without changing the toggle presentation.
            if self._power_confirmed:
                self._power_confirmed = False
                self.async_write_ha_state()
            return
        value = state == "on"
        if not self._attr_available or self._attr_is_on != value or not self._power_confirmed:
            self._attr_available = True
            self._power_confirmed = True
            self._attr_is_on = value
            self.async_write_ha_state()

    @property
    def extra_state_attributes(self):
        return {"power_confirmed": self._power_confirmed}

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
        self._power_confirmed = self._attr_available
        self.async_write_ha_state()

    @callback
    def _source_changed(self, event):
        self._apply_source(event.data.get("new_state"))

    async def _change(self, expected):
        # Join duplicate switch requests instead of rejecting them as a busy TV.
        # Opposite requests are serialized; a failed/uncertain prior request is
        # not silently replayed. Maintenance and other controls retain their lock.
        while self._power_task is not None and not self._power_task.done():
            pending = self._power_task
            same_target = self._power_target == expected
            await asyncio.shield(pending)
            if same_target:
                return
        task = asyncio.create_task(self._execute_change(expected))
        self._power_task = task
        self._power_target = expected
        try:
            await task
            # One immediate refresh after confirmed direct power transition,
            # outside control_access: never wait for the standby timer.
            refresh = getattr(self.manager, "power_refresh", None)
            if self.manager.transport is not None and refresh is not None:
                refresh()
        finally:
            if self._power_task is task:
                self._power_task = None
                self._power_target = None

    async def _execute_change(self, expected):
        async with control_access(self.manager):
            self.manager.cancel = False
            set_power = getattr(self.manager, "set_remote_power", self.manager.set_power)
            if self.manager.transport is not None:
                started = getattr(self.manager, "power_control_started", None)
                if started is not None:
                    started()
                try:
                    await set_power(expected)
                except (Exception, asyncio.CancelledError):
                    publish_power(self.manager, None)
                    raise
                # Both direct power paths return only after confirmation.
                # Do not hold the lock for a redundant ADB read.
                publish_power(self.manager, expected)
                return
            try:
                await set_power(expected)
            finally:
                try:
                    state = await self.manager.power_state()
                except Exception:
                    state = "unknown"
                self._attr_available = state in ("on", "off")
                self._attr_is_on = state == "on" if state in ("on", "off") else None
                self._power_confirmed = self._attr_available
                self.async_write_ha_state()

    async def async_turn_on(self, **kwargs):
        await self._change("on")

    async def async_turn_off(self, **kwargs):
        await self._change("off")
