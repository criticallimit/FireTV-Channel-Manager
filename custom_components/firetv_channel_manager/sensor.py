"""Current broadcast sensors sharing one read-only polling coordinator."""
import logging
from datetime import timedelta

from homeassistant.components.sensor import SensorEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator, UpdateFailed

from .playback import PlaybackReader
from .programme import CurrentProgrammeReader

DOMAIN = "firetv_channel_manager"
SCAN_INTERVAL = timedelta(seconds=15)
STANDBY_INTERVAL = timedelta(seconds=60)

def playback_interval(report):
    """Slow only positively identified standby; never infer off from loss of ADB."""
    return STANDBY_INTERVAL if report.get("status") == "off" else SCAN_INTERVAL
_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add_entities):
    manager = hass.data[DOMAIN][entry.entry_id]
    coordinator = PlaybackCoordinator(hass, entry, manager)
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
                         update_interval=SCAN_INTERVAL)
        self.manager = manager
        self.reader = PlaybackReader(manager)
        self.programme_reader = CurrentProgrammeReader(hass)
        self.snapshot_attempts = 0
        self.snapshot_busy = 0
        self.snapshot_failures = 0
        self.snapshot_off = 0
        self.snapshot_non_live = 0
        self.manager.traffic_coordinator = self
        self.manager.power_refresh = self.request_power_refresh

    def request_power_refresh(self):
        # Called only after an explicit confirmed power operation released its
        # manager lock. HA owns the task lifetime, and async_refresh serializes
        # coordinator refreshes and replaces the previous scheduled interval.
        self.config_entry.async_create_background_task(
            self.hass, self.async_refresh(), name=f"{self.name}_power_refresh")

    async def _async_update_data(self):
        self.snapshot_attempts += 1
        try:
            report = await self.reader.read()
            if report.get("status") == "busy":
                self.snapshot_busy += 1
            self.update_interval = playback_interval(report)
            if report.get("status") == "off":
                self.snapshot_off += 1
            elif report.get("status") in ("not_live_tv", "not_broadcast"):
                self.snapshot_non_live += 1
            self._publish_position(report)
            programme = await self.programme_reader.read(report)
            return {**report, "programme": programme}
        except (HomeAssistantError, OSError, ValueError) as exc:
            self.snapshot_failures += 1
            # If last confirmed off, retain the slow retry cadence on loss of
            # ADB, without reporting the failed read as a confirmed off state.
            self.update_interval = (STANDBY_INTERVAL
                                    if getattr(self.manager, "observed_power", None) == "off"
                                    else SCAN_INTERVAL)
            self._publish_position({})
            self.programme_reader.clear()
            raise UpdateFailed(str(exc)) from exc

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
                                            name="Smart TV Manager for Amazon Fire TV",
                                            manufacturer="Fire TV", model="Fire TV Smart TV")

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
