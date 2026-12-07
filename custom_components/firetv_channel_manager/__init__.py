from homeassistant.const import Platform
from homeassistant.helpers import entity_registry as er
async def async_setup_entry(hass, entry):
    registry = er.async_get(hass)
    obsolete = {f'{entry.entry_id}_{kind}' for kind in ('install', 'diagnose', 'result', 'backup')}
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.platform == 'firetv_channel_manager' and item.unique_id in obsolete:
            registry.async_remove(item.entity_id)
    await hass.config_entries.async_forward_entry_setups(entry, [Platform.BUTTON])
    return True
async def async_unload_entry(hass, entry):
    return await hass.config_entries.async_unload_platforms(entry, [Platform.BUTTON])
