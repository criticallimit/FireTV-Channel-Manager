from homeassistant.const import Platform
from homeassistant.helpers import entity_registry as er
from .button import Manager

DOMAIN = "firetv_channel_manager"
PLATFORMS = [Platform.BUTTON, Platform.SWITCH]

async def async_setup_entry(hass, entry):
    registry = er.async_get(hass)
    obsolete = {f'{entry.entry_id}_{kind}' for kind in ('install', 'diagnose', 'result', 'backup', 'status', 'guide', 'import', 'verify')}
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.platform == DOMAIN and item.unique_id in obsolete:
            registry.async_remove(item.entity_id)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = Manager(hass, entry)
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        raise
    return True

async def async_unload_entry(hass, entry):
    if await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[DOMAIN].pop(entry.entry_id, None)
        return True
    return False
