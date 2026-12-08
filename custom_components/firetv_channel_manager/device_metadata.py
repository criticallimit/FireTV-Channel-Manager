"""Read the television's real product and software metadata."""
from homeassistant.exceptions import HomeAssistantError

DOMAIN = "firetv_channel_manager"
PROPERTIES = {
    "manufacturer": "ro.product.manufacturer",
    "brand": "ro.product.brand",
    "model": "ro.product.model",
    "fire_os": "ro.build.version.name",
    "fire_os_alt": "ro.build.version.fireos",
    "build": "ro.build.version.incremental",
    "display": "ro.build.display.id",
}
COMMAND = "; ".join("printf '" + key + "='; getprop " + prop for key, prop in PROPERTIES.items())


def parse_device_info(raw):
    values = {}
    for line in raw.splitlines():
        key, sep, value = line.partition("=")
        value = value.strip()
        if sep and key in PROPERTIES and value and value.lower() not in ("unknown", "null", "none", "n/a"):
            if len(value) <= 160 and all(ch.isprintable() for ch in value):
                values[key] = value
    result = {}
    manufacturer = values.get("manufacturer") or values.get("brand")
    if manufacturer:
        result["manufacturer"] = manufacturer
    if values.get("model"):
        result["model"] = values["model"]
    version = values.get("fire_os") or values.get("fire_os_alt")
    build = values.get("build") or values.get("display")
    if version:
        result["sw_version"] = version if version.lower().startswith("fire os") else "Fire OS " + version
        if build and build not in result["sw_version"]:
            result["sw_version"] += " (" + build + ")"
    elif build:
        result["sw_version"] = build
    return result


async def refresh_device_info(manager, entry_id):
    """Update the existing registry entry without changing its identifiers/name."""
    from homeassistant.helpers import device_registry as dr
    registry = dr.async_get(manager.hass)
    device = registry.async_get_device(identifiers={(DOMAIN, entry_id)})
    if device is None or manager.lock.locked():
        return False
    async with manager.lock:
        try:
            values = parse_device_info(await manager.command(COMMAND))
        except (HomeAssistantError, OSError, ValueError):
            return False
    if not values:
        return False
    changes = {key: value for key, value in values.items()
               if getattr(device, key, None) != value}
    if changes:
        registry.async_update_device(device.id, **changes)
    # Retry a partial response until the model and firmware have been read.
    return "model" in values and "sw_version" in values
