"""Current broadcast sensors sharing one read-only polling coordinator."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

from homeassistant.components.sensor import SensorEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator, UpdateFailed

from .playback import PlaybackReader, poll_seconds
from .programme import CurrentProgrammeReader
from .followup import position, confirmed, immediate_report
from .command_gate import background_slot

DOMAIN = "firetv_channel_manager"
SCAN_INTERVAL = timedelta(seconds=15)
_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add_entities):
    manager = hass.data[DOMAIN][entry.entry_id]
    coordinator = PlaybackCoordinator(hass, entry, manager)
    manager.request_playback_refresh = coordinator.request_after_control
    entry.async_on_unload(coordinator.close_control_refresh)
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
        self._control_generation = 0
        self._control_closed = False
        self._bridge_cleanup_task = None
        self._bridge_cleanup_done = False
        self.reader = PlaybackReader(manager)
        self.programme_reader = CurrentProgrammeReader(hass)
        self._programme_task = None
        self._programme_target = None
        self._programme_generation = 0

    async def _async_update_data(self):
        try:
            report = await self.reader.read()
            if report.get("status") == "busy" and self.data is not None:
                return self.data
            self.update_interval = timedelta(seconds=poll_seconds(report))
            self._publish_position(report)
            # Sender/slot and TV Guide highlight must not wait for EPG or
            # metadata. Publish only verified observations, never a key press.
            early = immediate_report(self.data, report)
            if early is not None:
                self.data = early
                self.last_update_success = True
                self.async_update_listeners()
            if (getattr(self.manager, "transport", None) is not None
                    and report.get("status") in ("live_tv", "unknown_channel", "not_live_tv", "not_broadcast")
                    and not self._bridge_cleanup_done
                    and (self._bridge_cleanup_task is None or self._bridge_cleanup_task.done())):
                self._bridge_cleanup_task = self.entry.async_create_background_task(
                    self.hass, self._stop_experimental_bridge(),
                    name=f"{DOMAIN}_{self.entry_id}_stop_old_bridge")
            # Do not keep the coordinator's refresh lock while waiting for
            # the optional EPG service. The worker only updates matching data.
            programme = self._cached_programme(report)
            self._schedule_programme_lookup(report)
            return {**report, "programme": programme}
        except (HomeAssistantError, OSError, ValueError) as exc:
            # A single failed read during active playback must not impose the
            # offline interval. Only repeated failures use the 60 s backoff.
            was_live = self.last_update_success and (self.data or {}).get("status") in ("live_tv", "unknown_channel")
            self.update_interval = SCAN_INTERVAL if was_live else timedelta(seconds=60)
            self._publish_position({"status": "unavailable"})
            self._schedule_programme_lookup({"status": "unavailable"})
            stage = self.reader.metrics.get("last_failed_stage") or "coordinator"
            raise UpdateFailed(f"{stage}: {exc}") from exc

    def _cached_programme(self, report):
        previous = self.data or {}
        if (report.get("status") != "live_tv" or position(previous) != position(report)
                or previous.get("reception") != report.get("reception")):
            return None
        programme = previous.get("programme")
        if programme:
            try:
                now = datetime.now(timezone.utc)
                if datetime.fromisoformat(programme["programme_start"]) <= now < datetime.fromisoformat(programme["programme_end"]):
                    return programme
            except (KeyError, TypeError, ValueError):
                pass
        return None

    @callback
    def _schedule_programme_lookup(self, report):
        if self._control_closed:
            return
        target = self._programme_target
        if target is None or position(target) != position(report) or target.get("reception") != report.get("reception"):
            self._programme_generation += 1
        self._programme_target = dict(report)
        if self._programme_task is None or self._programme_task.done():
            self._programme_task = self.entry.async_create_background_task(
                self.hass, self._programme_lookup_worker(),
                name=f"{DOMAIN}_{self.entry_id}_programme_lookup")

    async def _programme_lookup_worker(self):
        # Even with eager task scheduling, let the current coordinator refresh
        # publish its report before the worker can update listeners.
        await asyncio.sleep(0)
        while not self._control_closed:
            target = self._programme_target
            generation = self._programme_generation
            if target is None:
                return
            try:
                programme = await self.programme_reader.read(target)
            except Exception:
                _LOGGER.debug("Optional EPG lookup failed", exc_info=True)
                programme = None
            self.reader.metrics["epg_requests"] = self.programme_reader.requests
            if self._control_closed:
                return
            if generation != self._programme_generation:
                # Coalesce rapid channel changes into the newest observation.
                continue
            if (self.last_update_success and self.data is not None
                    and position(self.data) == position(target)
                    and self.data.get("reception") == target.get("reception")
                    and self.data.get("programme") != programme):
                self.data = {**self.data, "programme": programme}
                self.async_update_listeners()
            return

    async def _stop_experimental_bridge(self):
        # Rollback migration: stop only our own experimental app, never
        # uninstall it or alter any other TV settings. Use the existing gate.
        async with background_slot(self.manager) as acquired:
            if not acquired or self._control_closed:
                return
            try:
                await self.manager.command(
                    "if pm path de.criticallimit.firetvbridge >/dev/null 2>&1; "
                    "then am force-stop de.criticallimit.firetvbridge; fi")
                self._bridge_cleanup_done = True
                self.reader.metrics["experimental_bridge_stopped"] = True
            except (HomeAssistantError, OSError, ValueError):
                # No repeated maintenance commands during normal TV usage.
                self._bridge_cleanup_done = True
                self.reader.metrics["experimental_bridge_stopped"] = False

    @callback
    def request_after_control(self, expected_number=None):
        if self._control_closed:
            return
        self.cancel_control_refresh()
        baseline = position(self.manager.playback_report if hasattr(self.manager, "playback_report") else {})
        self._schedule_control_refresh(self._control_generation, baseline, expected_number, 0, 1.0)

    @callback
    def cancel_control_refresh(self):
        self._control_generation += 1
        if self._control_refresh_cancel is not None:
            self._control_refresh_cancel()
            self._control_refresh_cancel = None

    @callback
    def close_control_refresh(self):
        self._control_closed = True
        self.cancel_control_refresh()
        if self._programme_task is not None and not self._programme_task.done():
            self._programme_task.cancel()
        if self._bridge_cleanup_task is not None and not self._bridge_cleanup_task.done():
            self._bridge_cleanup_task.cancel()

    @callback
    def _schedule_control_refresh(self, generation, baseline, expected_number, attempt, delay):
        if self._control_closed or generation != self._control_generation:
            return
        @callback
        def fire(_now):
            if self._control_closed or generation != self._control_generation:
                return
            self._control_refresh_cancel = None
            self.entry.async_create_background_task(
                self.hass, self._after_control(generation, baseline, expected_number, attempt),
                name=f"{DOMAIN}_{self.entry_id}_control_refresh")
        self._control_refresh_cancel = async_call_later(self.hass, delay, fire)

    async def _after_control(self, generation, baseline, expected_number, attempt):
        if self._control_closed or generation != self._control_generation:
            return
        # The public async_refresh method serializes with normal polling,
        # but bypasses the default 10-second request debounce.
        if not confirmed(self.manager.playback_report if hasattr(self.manager, "playback_report") else {},
                         baseline, expected_number):
            await self.async_refresh()
        if self._control_closed or generation != self._control_generation:
            return
        report = getattr(self.manager, "playback_report", {})
        # Stop on actual tuner confirmation. A channel can take a few seconds
        # to settle; make at most two further reads for this control request.
        if not confirmed(report, baseline, expected_number) and attempt < 2:
            self._schedule_control_refresh(generation, baseline, expected_number, attempt + 1, 1.5)

    def _publish_position(self, report):
        self.manager.playback_report = report
        power_callback = getattr(self.manager, "power_observed", None)
        if power_callback is not None:
            power_callback(report)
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
            attributes = {"status": "busy" if (self.coordinator.data or {}).get("status") == "busy" and self.coordinator.last_update_success else "unavailable"}
            metrics = self.coordinator.reader.metrics
            if metrics.get("last_failed_stage"):
                attributes["last_failed_stage"] = metrics["last_failed_stage"]
                attributes["last_failed_error"] = metrics["last_failed_error"]
            return attributes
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
