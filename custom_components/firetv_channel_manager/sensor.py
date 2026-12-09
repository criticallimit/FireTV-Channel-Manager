"""Current broadcast sensors sharing one read-only polling coordinator."""
import asyncio
import logging
from datetime import timedelta

from homeassistant.components.sensor import SensorEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.core import callback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator, UpdateFailed

from .playback import PlaybackReader
from .programme import CurrentProgrammeReader, ProgrammeSchedule
from .followup import ControlFollowup
from .event_policy import EventPolicy, EventRefresh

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
        self.programme_schedule = ProgrammeSchedule(
            self.programme_reader,
            schedule_at=self._schedule_programme,
            spawn=lambda coro: entry.async_create_background_task(
                hass, coro, name=f"{self.name}_epg"),
        )
        entry.async_on_unload(self.programme_schedule.close)
        self.snapshot_attempts = 0
        self.snapshot_busy = 0
        self.snapshot_failures = 0
        self.snapshot_off = 0
        self.snapshot_non_live = 0
        self.event_policy = EventPolicy()
        self.event_closed = False
        self.event_attach_task = None
        self.event_confirmation_task = None
        self.event_control_lock = asyncio.Lock()
        self.snapshot_finished = asyncio.Event()
        self.snapshot_finished.set()
        self.event_refresh = EventRefresh(
            policy=self.event_policy, refresh=self._refresh_from_event,
            idle=self._wait_for_manager, spawn=lambda coro: entry.async_create_background_task(
                hass, coro, name=f"{self.name}_event_refresh"),
        )
        if manager.transport is not None:
            manager.transport.events_enabled = True
        entry.async_on_unload(self.close_events)
        self.manager.traffic_coordinator = self
        self.manager.power_refresh = self.request_power_refresh
        self.control_followup = ControlFollowup(
            refresh=self.async_refresh,
            refresh_if=self._refresh_control_if_needed,
            observed=lambda: self.manager.playback_report,
            spawn=lambda coro: entry.async_create_background_task(
                hass, coro, name=f"{self.name}_control_followup"),
        )
        self.manager.channel_followup = self.control_followup.request
        entry.async_on_unload(self.control_followup.close)

    async def _refresh_from_event(self):
        async with self.event_control_lock:
            self.event_confirmation_task = asyncio.current_task()
            try:
                await self.async_refresh()
            finally:
                self.event_confirmation_task = None

    async def _refresh_control_if_needed(self, needs_read):
        # Both event and control workers can queue a confirmation at once.
        # Recheck after the event refresh finishes, not just before queuing.
        # Never discard pending native events or cancel an active device read.
        async with self.event_control_lock:
            # A regular coordinator read may already be running outside this lock.
            # Reuse its confirmed result, but never suppress a later native event.
            await self.snapshot_finished.wait()
            if self.event_closed or not needs_read():
                return False
            await self.async_refresh()
            return True

    async def _wait_for_manager(self):
        async with self.manager.lock:
            pass

    def close_events(self):
        self.event_closed = True
        self.event_refresh.close()
        if self.manager.transport is not None:
            self.manager.transport.events_enabled = False

    def suspend_for_maintenance(self):
        """An intentional stream stop is not a transport failure."""
        self.event_policy.stream_lost()
        self.event_policy.take_request()
        self.update_interval = playback_interval(getattr(self.manager, "playback_report", {}))

    def resume_after_maintenance(self):
        if not self.event_closed:
            # The worker waits until run_operation releases the manager lock.
            self.event_policy.pending = True
            self.event_refresh.request()

    def _event_ready(self, epoch):
        if not self.event_closed:
            self.event_policy.stream_ready(epoch)
            self.event_refresh.request()

    def _event_line(self, line):
        if not self.event_closed and self.event_policy.event(line):
            self.event_refresh.request()

    def _event_lost(self):
        if self.event_closed:
            return
        self.event_policy.stream_lost()
        self.update_interval = playback_interval(getattr(self.manager, "playback_report", {}))
        # Never reconnect solely to revive a stream during standby.
        if (self.event_policy.mode == "off" or
                getattr(self.manager, "observed_power", None) == "off"):
            self.event_policy.take_request()
        else:
            self.event_refresh.request()

    async def _attach_events_when_idle(self):
        # An upgrade can replace the TCP socket. Do not do that between
        # steps of a multi-command tune or sender-list maintenance operation.
        async with self.manager.lock:
            if self.event_closed or getattr(self.manager, "playback_report", {}).get("status") not in (
                    "live_tv", "unknown_channel", "not_live_tv", "not_broadcast"):
                return
            await self.manager.transport.start_events(
                self._event_ready, self._event_line, self._event_lost)

    def _ensure_events(self, report):
        transport = self.manager.transport
        if (self.event_closed or transport is None or report.get("status") not in
                ("live_tv", "unknown_channel", "not_live_tv", "not_broadcast")):
            return
        if self.event_attach_task is None or self.event_attach_task.done():
            self.event_attach_task = self.config_entry.async_create_background_task(
                self.hass, self._attach_events_when_idle(),
                name=f"{self.name}_event_attach")

    def _schedule_programme(self, when, fire):
        @callback
        def at_deadline(_now):
            fire()
        return async_track_point_in_utc_time(self.hass, at_deadline, when)

    def request_power_refresh(self):
        # Called only after an explicit confirmed power operation released its
        # manager lock. HA owns the task lifetime, and async_refresh serializes
        # coordinator refreshes and replaces the previous scheduled interval.
        self.config_entry.async_create_background_task(
            self.hass, self.async_refresh(), name=f"{self.name}_power_refresh")

    async def _async_update_data(self):
        self.snapshot_finished.clear()
        try:
            return await self._read_snapshot()
        finally:
            self.snapshot_finished.set()

    async def _read_snapshot(self):
        self.snapshot_attempts += 1
        try:
            standby_only = (
                self.manager.transport is not None
                and getattr(self.manager, "playback_report", {}).get("status") == "off"
                and getattr(self.manager, "observed_power", None) == "off"
                and asyncio.current_task() is not self.event_confirmation_task)
            report = await self.reader.read(standby_only=standby_only)
            if report.get("status") == "busy":
                self.snapshot_busy += 1
            if report.get("status") != "busy":
                clock = self.reader.last_device_clock
                if clock is not None:
                    self.event_policy.snapshot(report, self.reader.tracker.last_event, clock)
                else:
                    self.event_policy.invalidate()
                self.update_interval = timedelta(seconds=self.event_policy.interval) if clock is not None else playback_interval(report)
            else:
                self.update_interval = playback_interval(report)
                # A control can acquire the manager lock between the event
                # worker's idle check and the coordinator read. Don't lose
                # the pending event in that race.
                if self.event_policy.ready:
                    self.event_policy.pending = True
                    self.event_refresh.request()
            if report.get("status") == "off":
                self.snapshot_off += 1
            elif report.get("status") in ("not_live_tv", "not_broadcast"):
                self.snapshot_non_live += 1
            self._publish_position(report)
            # ConfigEntry tasks default to eager_start=True: publish the new
            # report before the attachment task checks the manager's state.
            self._ensure_events(report)
            self.programme_schedule.observe(report)
            return report
        except (HomeAssistantError, OSError, ValueError) as exc:
            self.snapshot_failures += 1
            self.event_policy.invalidate()
            # If last confirmed off, retain the slow retry cadence on loss of
            # ADB, without reporting the failed read as a confirmed off state.
            self.update_interval = (STANDBY_INTERVAL
                                    if getattr(self.manager, "observed_power", None) == "off"
                                    else SCAN_INTERVAL)
            self._publish_position({})
            self.programme_schedule.observe({})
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

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        schedule = self.coordinator.programme_schedule
        schedule.notify = self.async_write_ha_state
        self.async_on_remove(lambda: setattr(schedule, "notify", None))

    @property
    def native_value(self):
        programme = self.coordinator.programme_schedule.current()
        return programme["title"][:255] if self.available and programme else None

    @property
    def extra_state_attributes(self):
        if not self.available:
            return super().extra_state_attributes
        report = self.coordinator.data or {}
        programme = self.coordinator.programme_schedule.current()
        return {"channel": report.get("name"), "number": report.get("number"),
                "source": "tv_guide_epg", **(programme or {})}
