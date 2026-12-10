import logging
import voluptuous as vol
from homeassistant.const import Platform
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from .tuning import tune_channel
from .inventory import inspect_channel_overview
from .operations import run_operation
from .playback import inspect_playback
from homeassistant.helpers import entity_registry as er
from .button import Manager
from .usb import usb_action, usb_provision

_LOGGER = logging.getLogger(__name__)
DOMAIN = "firetv_channel_manager"
PLATFORMS = [Platform.BUTTON, Platform.SWITCH, Platform.NUMBER, Platform.SENSOR]

def _register_tune_service(hass):
    if hass.services.has_service(DOMAIN, "tune_channel"):
        return

    def get_manager(call):
        managers = list(hass.data.get(DOMAIN, {}).values())
        entry_id = call.data.get("entry_id")
        if entry_id:
            managers = [m for m in managers if m.entry_id == entry_id]
        host = call.data.get("host")
        if host:
            managers = [m for m in managers if m.host == host]
        entity_id = call.data.get("entity_id")
        if entity_id:
            managers = [m for m in managers if m.entity == entity_id]
        if len(managers) != 1:
            raise HomeAssistantError("Fire TV nicht eindeutig konfiguriert.")
        return managers[0]

    async def handle_operation_status(call):
        return get_manager(call).operation_status.snapshot()

    hass.services.async_register(
        DOMAIN, "operation_status", handle_operation_status,
        schema=vol.Schema({vol.Optional("host"): str, vol.Optional("entry_id"): str, vol.Optional("entity_id"): str}),
        supports_response=SupportsResponse.ONLY,
    )

    async def handle_tune(call):
        return await tune_channel(get_manager(call), call.data["channel_id"])

    async def handle_overview(call):
        return await inspect_channel_overview(get_manager(call))

    async def handle_playback(call):
        return await inspect_playback(get_manager(call))

    async def handle_inspect_traffic(call):
        manager = get_manager(call)
        if manager.transport is None:
            raise HomeAssistantError("Verkehrsdiagnose erfordert direkte ADB-Verbindung.")
        report = manager.transport.traffic.snapshot()
        coordinator = getattr(manager, "traffic_coordinator", None)
        if coordinator is not None:
            report["coordinator"] = {
                "snapshot_attempts": coordinator.snapshot_attempts,
                "snapshot_busy": coordinator.snapshot_busy,
                "snapshot_failures": coordinator.snapshot_failures,
                "epg_service_requests": coordinator.programme_reader.requests,
                "epg_timer_fires": coordinator.programme_schedule.timer_fires,
                "epg_next_update_utc": (coordinator.programme_schedule.next_at.isoformat()
                                        if coordinator.programme_schedule.next_at else None),
                "configured_poll_interval_seconds": coordinator.update_interval.total_seconds(),
                "control_followup_requests": coordinator.control_followup.requests,
                "control_followup_reads": coordinator.control_followup.reads,
                "control_followup_confirmed": coordinator.control_followup.confirmed,
                "control_followup_expired": coordinator.control_followup.expired,
                "snapshot_off": coordinator.snapshot_off,
                "snapshot_non_live": coordinator.snapshot_non_live,
                "event_stream_ready": coordinator.event_policy.ready,
                "event_confirmed_tuner": len(coordinator.event_policy.confirmed),
                "event_confirmed_lifecycle": sorted(coordinator.event_policy.transitions),
                "event_misses": coordinator.event_policy.misses,
                "event_stream_failures": manager.transport.event_failures,
                "event_stream_response_bytes": (manager.transport.event_bytes +
                    (manager.transport.event_stream.bytes if manager.transport.event_stream else 0)),
                "active_poll_interval_seconds": 15,
                "standby_poll_interval_seconds": 60,
            }
        return report

    async def handle_wake_packet(call):
        manager = get_manager(call)
        if manager.transport is None:
            raise HomeAssistantError("Direkte Fire-TV-Verbindung erforderlich.")
        # Explicit wake only; no ADB query, no background polling.
        return await manager.transport.send_wake_packet()

    async def handle_sync(call):
        await run_operation(get_manager(call), "transfer")

    async def handle_cancel(call):
        await run_operation(get_manager(call), "cancel")

    async def handle_restore(call):
        await run_operation(get_manager(call), "original")

    async def handle_diagnose(call):
        await run_operation(get_manager(call), "diagnose_csv")

    async def handle_usb_list(call):
        return await usb_action(get_manager(call), "list")

    async def handle_usb_delete(call):
        return await usb_action(get_manager(call), "delete", path=call.data["path"], confirm=call.data.get("confirm", False))

    async def handle_usb_cleanup(call):
        return await usb_action(get_manager(call), "cleanup", confirm=call.data.get("confirm", False))

    async def handle_usb_status(call):
        return await usb_provision(get_manager(call))

    async def handle_usb_create(call):
        return await usb_provision(get_manager(call), create=True,
                                   confirm_uuid=call.data.get("confirm_uuid"),
                                   accept_data_loss=call.data.get("accept_data_loss", False))

    usb_target = {vol.Optional("entity_id"): str, vol.Optional("host"): str, vol.Optional("entry_id"): str}
    for service, handler, fields in (
        ("usb_status", handle_usb_status, {}),
        ("usb_create", handle_usb_create, {
            vol.Optional("confirm_uuid"): vol.All(str, vol.Match(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")),
            vol.Optional("accept_data_loss", default=False): bool}),
        ("usb_list", handle_usb_list, {}),
        ("usb_delete", handle_usb_delete, {vol.Required("path"): str, vol.Optional("confirm", default=False): bool}),
        ("usb_cleanup", handle_usb_cleanup, {vol.Optional("confirm", default=False): bool}),
    ):
        hass.services.async_register(DOMAIN, service, handler,
            schema=vol.Schema({**usb_target, **fields}), supports_response=SupportsResponse.OPTIONAL)

    for service, handler in (
        ("synchronize", handle_sync),
        ("cancel_sync", handle_cancel),
        ("restore_original", handle_restore),
        ("diagnose", handle_diagnose),
    ):
        hass.services.async_register(
            DOMAIN, service, handler,
            schema=vol.Schema({vol.Optional("entity_id"): str, vol.Optional("host"): str, vol.Optional("entry_id"): str}),
        )

    hass.services.async_register(
        DOMAIN, "tune_channel", handle_tune,
        schema=vol.Schema({vol.Required("channel_id"): vol.All(str, vol.Length(min=1, max=512)),
                           vol.Optional("entity_id"): str, vol.Optional("host"): str, vol.Optional("entry_id"): str}),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN, "inspect_traffic", handle_inspect_traffic,
        schema=vol.Schema({vol.Optional("host"): str, vol.Optional("entry_id"): str}),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, "wake_packet", handle_wake_packet,
        schema=vol.Schema({vol.Optional("host"): str, vol.Optional("entry_id"): str}),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, "inspect_playback", handle_playback,
        schema=vol.Schema({vol.Optional("entity_id"): str, vol.Optional("host"): str, vol.Optional("entry_id"): str}),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, "inspect_channel_overview", handle_overview,
        schema=vol.Schema({vol.Optional("entity_id"): str, vol.Optional("host"): str, vol.Optional("entry_id"): str}),
        supports_response=SupportsResponse.ONLY,
    )
    

async def async_setup_entry(hass, entry):
    registry = er.async_get(hass)
    obsolete = {f'{entry.entry_id}_{kind}' for kind in ('install', 'diagnose', 'result', 'backup', 'status', 'guide', 'import', 'verify', 'cancel', 'original', 'diagnose_csv', 'turnstile_export', 'https_inspect')}
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.platform == DOMAIN and item.unique_id in obsolete:
            registry.async_remove(item.entity_id)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = Manager(hass, entry)
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        manager = hass.data[DOMAIN].pop(entry.entry_id, None)
        if manager and manager.transport is not None:
            await manager.transport.close()
        raise
    # Remove only the replaced text/select control, not other user entities.
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (item.platform == DOMAIN and item.domain in ("text", "select")
                and item.unique_id == f"{entry.entry_id}_programme_number"):
            registry.async_remove(item.entity_id)
    if entry.title == "Fire TV Channel Manager":
        hass.config_entries.async_update_entry(entry, title="Smart TV Manager for Amazon Fire TV")
    _register_tune_service(hass)
    # Optional frontend: a failed UI registration must not break TV control.
    if hass.http is not None and "frontend" in hass.config.components:
        try:
            from .management_panel import async_register_management_panel
            await async_register_management_panel(hass)
        except Exception:
            _LOGGER.exception("Fire TV management panel registration failed")
    return True

async def async_unload_entry(hass, entry):
    if await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        manager = hass.data[DOMAIN].pop(entry.entry_id, None)
        if manager:
            coordinator = getattr(manager, "traffic_coordinator", None)
            if coordinator is not None:
                coordinator.close_events()
            if manager.transport is not None:
                await manager.transport.close()
        if not hass.data[DOMAIN]:
            from .management_panel import async_remove_management_panel
            async_remove_management_panel(hass)
            hass.services.async_remove(DOMAIN, "operation_status")
            hass.services.async_remove(DOMAIN, "tune_channel")
            hass.services.async_remove(DOMAIN, "inspect_channel_overview")
            hass.services.async_remove(DOMAIN, "inspect_playback")
            hass.services.async_remove(DOMAIN, "wake_packet")
            hass.services.async_remove(DOMAIN, "inspect_traffic")
            for service in ("synchronize", "cancel_sync", "restore_original", "diagnose", "usb_list", "usb_delete", "usb_cleanup", "usb_status", "usb_create"):
                hass.services.async_remove(DOMAIN, service)
        return True
    return False
