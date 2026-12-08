"""Current broadcast sensors sharing one read-only polling coordinator."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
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
from .followup import position, confirmed, immediate_report
from .events import EventMonitor

DOMAIN = "firetv_channel_manager"
SCAN_INTERVAL = timedelta(seconds=15)
_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add_entities):
    manager = hass.data[DOMAIN][entry.entry_id]
    coordinator = PlaybackCoordinator(hass, entry, manager)
    manager.request_playback_refresh = coordinator.request_after_control
    manager.restart_event_stream = coordinator.restart_event_stream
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
        self._stream_restart_task = None
        self._read_failures = 0
        self._metadata_ready = False
        self._metadata_attempt_at = None
        self.reader = PlaybackReader(manager)
        self.programme_reader = CurrentProgrammeReader(hass)
        self._epg_lock = asyncio.Lock()
        self._programme_cancel = None
        self._programme_generation = 0
        self.monitor = EventMonitor(getattr(manager, 'transport', None), self._event_received,
                                    self._event_lost, self.reader.metrics, on_ready=self._event_ready)

    async def _async_update_data(self):
        try:
            report = await self.reader.read()
            status = report.get("status")
            if status == "busy" and self.data is not None:
                # A concurrent command is not evidence that the TV changed.
                # Keep the last published report; explicit control will refresh.
                self.reader.metrics["stream_verified"] = self.monitor.verified
                return self.data
            self._read_failures = 0
            self.reader.metrics["last_playback_error"] = None
            if status in ("live_tv", "unknown_channel", "off", "not_live_tv", "not_broadcast"):
                self.monitor.start(self._start_stream, self.reader.last_device_clock)
            if status in ("live_tv", "unknown_channel"):
                self.monitor.confirm(self.reader.tracker.last_event)
            self.monitor.observe_snapshot(report, self.reader.tracker.last_event, self.reader.last_device_clock)
            seconds = self.monitor.polling_seconds(report, poll_seconds(report))
            self.update_interval = timedelta(seconds=seconds) if seconds is not None else None
            self.reader.metrics["event_only"] = seconds is None
            if self.monitor.evidence.misses >= 2 and getattr(self.manager.transport, "event_source", None) == "bridge":
                # A live socket without reliable tuner events is not a usable bridge.
                self.manager.transport.bridge_retry_after = monotonic() + 3600
                self.restart_event_stream()
            self.reader.metrics["stream_ready"] = self.monitor.ready
            self.reader.metrics["stream_verified"] = self.monitor.verified
            self._publish_position(report)
            # Sender/slot and TV Guide highlight must not wait for EPG or
            # metadata. Publish only verified observations, never a key press.
            early = immediate_report(self.data, report)
            if early is not None:
                self.data = early
                self.last_update_success = True
                self.async_update_listeners()
            async with self._epg_lock:
                programme = await self.programme_reader.read(report)
            self._schedule_programme(report, programme)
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
            self._read_failures += 1
            self.reader.metrics["last_playback_error"] = type(exc).__name__ + ": " + str(exc)[:160]
            self.reader.metrics["event_only"] = False
            # One short retry for a transient transport loss; then normal
            # offline backoff. Do not present an unconfirmed channel as live.
            self.update_interval = timedelta(seconds=5 if self._read_failures == 1 else 60)
            self.monitor.stop()
            self._cancel_programme()
            self._publish_position({"status": "unavailable"})
            self.programme_reader.clear()
            raise UpdateFailed(str(exc)) from exc

    def _start_stream(self, coroutine):
        return self.entry.async_create_background_task(
            self.hass, coroutine, name=f"{DOMAIN}_{self.entry_id}_event_stream")

    @callback
    def restart_event_stream(self):
        if self._control_closed or (self._stream_restart_task is not None and not self._stream_restart_task.done()):
            return
        self._stream_restart_task = self.entry.async_create_background_task(
            self.hass, self._restart_event_stream(), name=f"{DOMAIN}_{self.entry_id}_restart_stream")

    async def _restart_event_stream(self):
        task = self.monitor.task
        self.monitor.stop()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        if self._control_closed:
            return
        self.monitor.retry_after = 0
        self.update_interval = SCAN_INTERVAL
        self.request_after_control(reconcile=True)

    @callback
    def _event_received(self):
        if self._control_closed:
            return
        # Coalesce tuner signals with any already pending control follow-up.
        if self._control_refresh_cancel is None:
            self.request_after_control()

    @callback
    def _event_ready(self):
        # The stream's startup marker is not a tuner confirmation. Reconcile
        # retained history once to bridge startup/reconnect races.
        if not self._control_closed and self._control_refresh_cancel is None:
            self.request_after_control(reconcile=True)

    @callback
    def _event_lost(self):
        self.reader.metrics["stream_verified"] = False
        self.reader.metrics["stream_ready"] = False
        if self._control_closed:
            return
        self.reader.metrics["event_only"] = False
        report = getattr(self.manager, "playback_report", {}) or {}
        self.update_interval = timedelta(seconds=poll_seconds(report))
        # When polling was disabled, a fresh refresh is essential to re-arm it,
        # even if the last known state was standby or another app.
        if report.get("status") != "unavailable" and self._read_failures == 0 and self._control_refresh_cancel is None:
            self.request_after_control(reconcile=True)

    @callback
    def _cancel_programme(self):
        self._programme_generation += 1
        if self._programme_cancel is not None:
            self._programme_cancel()
            self._programme_cancel = None

    @callback
    def _schedule_programme(self, report, programme):
        self._cancel_programme()
        if self._control_closed or report.get("status") != "live_tv":
            return
        # Missing EPG is retried locally; never query the TV for programme data.
        delay = (max(1.0, (datetime.fromisoformat(programme["programme_end"]) -
                           datetime.now(timezone.utc)).total_seconds() + 0.1)
                 if programme else 60.0)
        generation = self._programme_generation
        baseline = position(report)
        @callback
        def fire(_now):
            if self._control_closed or generation != self._programme_generation:
                return
            self._programme_cancel = None
            self.entry.async_create_background_task(
                self.hass, self._programme_boundary(generation, baseline),
                name=f"{DOMAIN}_{self.entry_id}_programme_boundary")
        self._programme_cancel = async_call_later(self.hass, delay, fire)

    async def _programme_boundary(self, generation, baseline):
        # EPG-only path: no ADB call, and no stale title applied to a new station.
        async with self._epg_lock:
            report = getattr(self.manager, "playback_report", {})
            if self._control_closed or generation != self._programme_generation or position(report) != baseline:
                return
            programme = await self.programme_reader.read(report)
            if self._control_closed or generation != self._programme_generation or position(
                    getattr(self.manager, "playback_report", {})) != baseline:
                return
            self.reader.metrics["epg_requests"] = self.programme_reader.requests
            if self.data is not None and self.last_update_success and position(self.data) == baseline:
                self.data = {**self.data, "programme": programme}
                self.async_update_listeners()
            self._schedule_programme(report, programme)

    @callback
    def request_after_control(self, expected_number=None, *, reconcile=False):
        if self._control_closed:
            return
        self.cancel_control_refresh()
        baseline = position(self.manager.playback_report if hasattr(self.manager, "playback_report") else {})
        self._schedule_control_refresh(self._control_generation, baseline, expected_number, 0, 0.3, reconcile)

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
        self._cancel_programme()
        self.monitor.stop()

    @callback
    def _schedule_control_refresh(self, generation, baseline, expected_number, attempt, delay, reconcile=False):
        if self._control_closed or generation != self._control_generation:
            return
        @callback
        def fire(_now):
            if self._control_closed or generation != self._control_generation:
                return
            self._control_refresh_cancel = None
            self.entry.async_create_background_task(
                self.hass, self._after_control(generation, baseline, expected_number, attempt, reconcile),
                name=f"{DOMAIN}_{self.entry_id}_control_refresh")
        self._control_refresh_cancel = async_call_later(self.hass, delay, fire)

    async def _after_control(self, generation, baseline, expected_number, attempt, reconcile=False):
        if self._control_closed or generation != self._control_generation:
            return
        # The public async_refresh method serializes with normal polling,
        # but bypasses the default 10-second request debounce.
        if reconcile or not confirmed(self.manager.playback_report if hasattr(self.manager, "playback_report") else {},
                         baseline, expected_number):
            await self.async_refresh()
        if self._control_closed or generation != self._control_generation:
            return
        report = getattr(self.manager, "playback_report", {})
        # Stop on actual tuner confirmation. A channel can take a few seconds
        # to settle; make at most two further reads for this control request.
        retry = (report.get("status") in ("busy", "unknown", "unknown_channel") if reconcile
                 else not confirmed(report, baseline, expected_number))
        if retry and attempt < 2:
            self._schedule_control_refresh(generation, baseline, expected_number, attempt + 1, 1.5, reconcile)

    def _publish_position(self, report):
        self.manager.playback_report = report
        auto_bridge = getattr(self.manager, "auto_bridge", None)
        if auto_bridge is not None:
            auto_bridge.observe(report)
            self.reader.metrics["bridge_status"] = auto_bridge.status
            self.reader.metrics["event_source"] = getattr(self.manager.transport, "event_source", None)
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
