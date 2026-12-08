"""Read the television's real product and software metadata."""
import re
from homeassistant.exceptions import HomeAssistantError
from .command_gate import background_slot

DOMAIN = "firetv_channel_manager"
PROPERTIES = {
    "manufacturer": "ro.product.manufacturer",
    "brand": "ro.product.brand",
    "model": "ro.product.model",
    "vendor_manufacturer": "ro.product.vendor.manufacturer",
    "vendor_brand": "ro.product.vendor.brand",
    "vendor_model": "ro.product.vendor.model",
    "odm_manufacturer": "ro.product.odm.manufacturer",
    "odm_brand": "ro.product.odm.brand",
    "odm_model": "ro.product.odm.model",
    "product_manufacturer": "ro.product.product.manufacturer",
    "product_model": "ro.product.product.model",
    "vendor_product_model": "ro.vendor.product.model",
    "market_name": "ro.product.marketname",
    "vendor_market_name": "ro.product.vendor.marketname",
    "fire_os": "ro.build.version.name",
    "fire_os_alt": "ro.build.version.fireos",
    "build": "ro.build.version.incremental",
    "display": "ro.build.display.id",
}
COMMAND = "; ".join("printf '" + key + "='; getprop " + prop for key, prop in PROPERTIES.items())


# Amazon's published Fire TV device specifications identify this build
# model as a Xiaomi product family, not a specific screen size or SKU.
# https://developer.amazon.com/docs/fire-tv/device-specifications-fire-tv-edition-smart-tv-emea
KNOWN_BUILD_MODELS = {
    "AFTBR92D74": ("Xiaomi", "TV 4K HDR (2026)"),
}


def read_properties(raw):
    values = {}
    for line in raw.splitlines():
        key, sep, value = line.partition("=")
        value = value.strip()
        if sep and key in PROPERTIES and value and value.lower() not in ("unknown", "null", "none", "n/a"):
            if len(value) <= 160 and all(ch.isprintable() for ch in value):
                values[key] = value
    return values


def retail_model(value):
    if not value:
        return False
    return not re.fullmatch(r"(?i)(?:AFT[A-Z0-9_]+|Fire TV(?: Smart TV)?|Android TV|Smart TV|"
                            r"generic(?:_.*)?|MTK|MT\d{4,}|MediaTek|AOSP|Amazon|TV|"
                            r"full[_-].*|[0-9]+)", value)


def firmware_version(values):
    version = values.get("fire_os") or values.get("fire_os_alt")
    build = values.get("build") or values.get("display")
    if not version:
        return build
    text = version if version.lower().startswith("fire os") else "Fire OS " + version
    # Keep the familiar Fire OS version/build pair, not a long internal numeric
    # build counter. The unabridged strings remain in the diagnostic response.
    text = re.sub(r"\s*\(\d{8,}\)\s*$", "", text)
    if not re.search(r"\b[A-Z]{2,}\d+/\d+\b", text, re.I):
        for candidate in (values.get("build"), values.get("display")):
            match = re.search(r"\b[A-Z]{2,}\d+/\d+\b", candidate or "", re.I)
            if match:
                text += " (" + match[0] + ")"
                break
    return text


def parse_device_info(raw):
    values = read_properties(raw)
    result = {}
    internal = values.get("model", "")
    known = KNOWN_BUILD_MODELS.get(internal.upper())
    makers = [values.get(key) for key in ("odm_manufacturer", "vendor_manufacturer",
              "product_manufacturer", "odm_brand", "vendor_brand", "manufacturer", "brand")]
    generic = {"amazon", "fire tv", "android", "google", "mediatek", "mtk", "aosp", "generic"}
    if known:
        # A board vendor is not necessarily the television manufacturer.
        manufacturer = known[0]
    else:
        manufacturer = next((name for name in makers if name and name.casefold() not in generic),
                            values.get("manufacturer") or values.get("brand"))
    if manufacturer:
        result["manufacturer"] = manufacturer

    candidates = [values.get(key) for key in ("market_name", "vendor_market_name",
                  "odm_model", "vendor_model", "vendor_product_model", "product_model", "model")]
    model = next((candidate for candidate in candidates if retail_model(candidate)), None)
    if model:
        result["model"] = model
    elif known:
        result["model"] = known[1]
    elif internal:
        result["model"] = internal
    version = firmware_version(values)
    if version:
        result["sw_version"] = version
    return result


async def refresh_device_info(manager, entry_id):
    """Update the existing registry entry without changing its identifiers/name."""
    from homeassistant.helpers import device_registry as dr
    registry = dr.async_get(manager.hass)
    device = registry.async_get_device(identifiers={(DOMAIN, entry_id)})
    if device is None:
        return False
    async with background_slot(manager) as acquired:
        if not acquired:
            return False
        try:
            raw = await manager.command(COMMAND)
            values = parse_device_info(raw)
            manager.device_metadata_diagnostics = read_properties(raw)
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
