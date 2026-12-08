"""Current broadcast sensors sharing one read-only polling coordinator."""
import logging
from datetime import timedelta
from time import monotonic

from homeassistant.components.sensor import SensorEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator, UpdateFailed

from .playback import PlaybackReader, poll_seconds
from .programme import CurrentProgrammeReader
from .device_metadata import refresh_device_info

DOMAIN = "firetv_channel_manager"
SCAN_INTERVAL = timedelta(seconds=15)
_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add_entities):
    manager = hass.data[DOMAIN][entry.entry_id]
    coordinator = PlaybackCoordinator(hass, entry, manager)
    manager.request_playback_refresh = coordinator.request_after_control
    entry.async_on_unload(coordinator.cancel_control_refresh)
    # A powered-off/unreachable TV must not prevent integration setup.
    await coordinator.async_refresh()
    async_add_entities([
        CurrentBroadcast(coordinator, entry, "current_channel", "Aktueller TV-Sender", "name", "mdi:television"),
        CurrentBroadcast(coordinator, entry, "current_programme", "Aktueller Programmplatz", "number", "mdi:numeric"),
        CurrentProgramme(coordinator, entry),
    ])


class PlaybackCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, entry, manager):
        super().__init__(hass, _LOGGER, config_entry=entry,
                         name=f"{DOMAIN}_{entry.entry_id}_playback",
                         update_interval=SCAN_INTERVAL, always_update=False)
        self.manager = manager
        self.entry_id = entry.entry_id
        self.entry = entry
        self._control_refresh_cancel = None
        self._metadata_ready = False
        self._metadata_attempt_at = None
        self.reader = PlaybackReader(manager)
        self.programme_reader = CurrentProgrammeReader(hass)

    async def _async_update_data(self):
        try:
            report = await self.reader.read()
            self.update_interval = timedelta(seconds=poll_seconds(report))
            self._publish_position(report)
            programme = await self.programme_reader.read(report)
            if not self._metadata_ready and report.get("status") in ("live_tv", "unknown_channel", "not_live_tv", "not_broadcast"):
                now = monotonic()
                if self._metadata_attempt_at is None or now - self._metadata_attempt_at >= 600:
                    self._metadata_attempt_at = now
                    try:
                        self._metadata_ready = await refresh_device_info(self.manager, self.entry_id)
                    except Exception:
                        _LOGGER.debug("Could not refresh television metadata", exc_info=True)
            self.reader.metrics["epg_requests"] = self.programme_reader.requests
            return {**report, "programme": programme}
        except (HomeAssistantError, OSError, ValueError) as exc:
            self.update_interval = timedelta(seconds=60)
            self._publish_position({})
            self.programme_reader.clear()
            raise UpdateFailed(str(exc)) from exc

    @callback
    def request_after_control(self):
        self.cancel_control_refresh()
        self._control_refresh_cancel = async_call_later(
            self.hass, 1.5, self._after_control)

    @callback
    def cancel_control_refresh(self):
        if self._control_refresh_cancel is not None:
            self._control_refresh_cancel()
            self._control_refresh_cancel = None

    @callback
    def _after_control(self, _now):
        self._control_refresh_cancel = None
        self.entry.async_create_background_task(
            self.hass, self.async_request_refresh(),
            name=f"{DOMAIN}_{self.entry_id}_control_refresh")

    def _publish_position(self, report):
        self.manager.playback_report = report
        callback = getattr(self.manager, "programme_observed", None)
        if callback is not None:
            callback(report)


class CurrentBroadcast(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator, entry, suffix, name, field, icon):
        super().__init__(coordinator)
        self.field = field
        self._attr_name = name
        self._attr_icon = icon
        self._attr_unique_id = f"{entry.entry_id}_{suffix}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)},
                                            name="Smart TV Manager for Amazon Fire TV")

    @property
    def available(self):
        return super().available and self.coordinator.data is not None and self.coordinator.data.get("status") != "busy"

    @property
    def native_value(self):
        return (self.coordinator.data or {}).get(self.field) if self.available else None

    @property
    def extra_state_attributes(self):
        if not self.available:
            return {"status": "busy" if (self.coordinator.data or {}).get("status") == "busy" and self.coordinator.last_update_success else "unavailable"}
        # Preserve the existing name sensor's number/source attributes for TV Guide.
        return {key: value for key, value in self.coordinator.data.items() if key not in (self.field, "programme")}


class CurrentProgramme(CurrentBroadcast):
    """Scheduled EPG title, not a decoded broadcast metadata claim."""
    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "current_show", "Aktuelle Sendung", "programme", "mdi:television-guide")

    @property
    def native_value(self):
        programme = (self.coordinator.data or {}).get("programme")
        return programme["title"][:255] if self.available and programme else None

    @property
    def extra_state_attributes(self):
        if not self.available:
            return super().extra_state_attributes
        report = self.coordinator.data or {}
        programme = report.get("programme")
        return {"channel": report.get("name"), "number": report.get("number"),
                "source": "tv_guide_epg", **(programme or {})}
