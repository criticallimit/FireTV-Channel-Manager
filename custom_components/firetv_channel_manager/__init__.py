import asyncio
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
from .bridge import configure_bridge, disable_bridge, AutomaticBridge
from .command_gate import foreground_slot
from homeassistant.helpers.storage import Store

DOMAIN = "firetv_channel_manager"
PLATFORMS = [Platform.BUTTON, Platform.SWITCH, Platform.NUMBER, Platform.SENSOR]

def _register_tune_service(hass):
    if hass.services.has_service(DOMAIN, "tune_channel"):
        return

    def get_manager(call):
        managers = list(hass.data.get(DOMAIN, {}).values())
        host = call.data.get("host")
        if host:
            managers = [m for m in managers if m.host == host]
        entity_id = call.data.get("entity_id")
        if entity_id:
            managers = [m for m in managers if m.entity == entity_id]
        if len(managers) != 1:
            raise HomeAssistantError("Fire TV nicht eindeutig konfiguriert.")
        return managers[0]

    async def handle_tune(call):
        return await tune_channel(get_manager(call), call.data["channel_id"])

    async def handle_overview(call):
        return await inspect_channel_overview(get_manager(call))

    async def handle_playback(call):
        return await inspect_playback(get_manager(call))

    async def handle_bridge(call):
        manager = get_manager(call)
        async with manager.bridge_lock:
            async with foreground_slot(manager):
                result = await configure_bridge(manager, install=call.data.get('install', True))
                manager.auto_bridge.set_disabled(False)
        restart = getattr(manager, 'restart_event_stream', None)
        if restart:
            restart()
        return result

    async def handle_bridge_disable(call):
        manager = get_manager(call)
        manager.auto_bridge.set_disabled(True)
        async with manager.bridge_lock:
            async with foreground_slot(manager):
                result = await disable_bridge(manager)
        restart = getattr(manager, 'restart_event_stream', None)
        if restart:
            restart()
        return result

    hass.services.async_register(DOMAIN, 'bridge_setup', handle_bridge,
        schema=vol.Schema({vol.Optional('host'): str, vol.Optional('entity_id'): str,
                           vol.Optional('install', default=True): bool}), supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, 'bridge_disable', handle_bridge_disable,
        schema=vol.Schema({vol.Optional('host'): str, vol.Optional('entity_id'): str}),
        supports_response=SupportsResponse.OPTIONAL)

    async def handle_cancel(call):
        await run_operation(get_manager(call), "cancel")

    async def handle_restore(call):
        await run_operation(get_manager(call), "original")

    async def handle_diagnose(call):
        await run_operation(get_manager(call), "diagnose_csv")

    for service, handler in (
        ("cancel_sync", handle_cancel),
        ("restore_original", handle_restore),
        ("diagnose", handle_diagnose),
    ):
        hass.services.async_register(
            DOMAIN, service, handler,
            schema=vol.Schema({vol.Optional("entity_id"): str, vol.Optional("host"): str}),
        )

    hass.services.async_register(
        DOMAIN, "tune_channel", handle_tune,
        schema=vol.Schema({vol.Required("channel_id"): vol.All(str, vol.Length(min=1, max=512)),
                           vol.Optional("entity_id"): str, vol.Optional("host"): str}),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN, "inspect_playback", handle_playback,
        schema=vol.Schema({vol.Optional("entity_id"): str, vol.Optional("host"): str}),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, "inspect_channel_overview", handle_overview,
        schema=vol.Schema({vol.Optional("entity_id"): str, vol.Optional("host"): str}),
        supports_response=SupportsResponse.ONLY,
    )
    

async def async_setup_entry(hass, entry):
    registry = er.async_get(hass)
    obsolete = {f'{entry.entry_id}_{kind}' for kind in ('install', 'diagnose', 'result', 'backup', 'status', 'guide', 'import', 'verify', 'cancel', 'original', 'diagnose_csv')}
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.platform == DOMAIN and item.unique_id in obsolete:
            registry.async_remove(item.entity_id)
    manager = Manager(hass, entry)
    manager.bridge_store = Store(hass, 1, DOMAIN + '.' + entry.entry_id + '.bridge', private=True)
    saved_bridge = await manager.bridge_store.async_load() or {}
    manager.bridge_lock = asyncio.Lock()
    if manager.transport is not None and not saved_bridge.get('disabled'):
        manager.transport.bridge_secret = saved_bridge.get('secret')
    manager.auto_bridge = AutomaticBridge(manager, lambda coro: entry.async_create_background_task(
        hass, coro, name=f"{DOMAIN}_{entry.entry_id}_bridge_setup"), disabled=bool(saved_bridge.get('disabled')))
    entry.async_on_unload(manager.auto_bridge.close)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = manager
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        manager = hass.data[DOMAIN].pop(entry.entry_id, None)
        if manager:
            manager.auto_bridge.close()
            if manager.transport is not None:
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
    return True

async def async_unload_entry(hass, entry):
    if await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        manager = hass.data[DOMAIN].pop(entry.entry_id, None)
        if manager and manager.transport is not None:
            await manager.transport.close()
        if not hass.data[DOMAIN]:
            hass.services.async_remove(DOMAIN, "tune_channel")
            hass.services.async_remove(DOMAIN, "inspect_channel_overview")
            hass.services.async_remove(DOMAIN, "inspect_playback")
            for service in ("cancel_sync", "restore_original", "diagnose", "bridge_setup", "bridge_disable"):
                hass.services.async_remove(DOMAIN, service)
        return True
    return False
