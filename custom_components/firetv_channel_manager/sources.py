"""Read-only Fire TV source discovery. A registered input is not a scanned list."""
import re
from homeassistant.exceptions import HomeAssistantError

DISCOVERY_COMMAND = (
    "echo FCM_DEVICE_BEGIN; "
    "echo manufacturer=$(getprop ro.product.manufacturer); "
    "echo model=$(getprop ro.product.model); "
    "echo android_release=$(getprop ro.build.version.release); "
    "echo fire_os=$(getprop ro.build.version.fireos); "
    "echo build=$(getprop ro.build.display.id); "
    "echo FCM_INPUTS_BEGIN; "
    "dumpsys tv_input | sed -n '/inputMap: inputId -> TvInputState/,/packageSet:/p'; "
    "echo FCM_END"
)
INPUT = re.compile(r"^\s+(\S+): info: TvInputInfo\{.*?\}; state: (\d+)\s*$")

def classify_input(input_id):
    """Classify known interface names, not providers or subscription status."""
    name = input_id.casefold()
    if "satellite" in name:
        return "satellite"
    if "terrestrial" in name:
        return "terrestrial"
    if "cable" in name:
        return "cable"
    if "hdmi" in name:
        return "hdmi"
    if "composite" in name or "analoginput" in name:
        return "analog"
    # Preserve all other input IDs; do not assume every app is IPTV.
    return "other"

def parse_discovery(raw):
    lines = raw.splitlines()
    markers = ("FCM_DEVICE_BEGIN", "FCM_INPUTS_BEGIN", "FCM_END")
    if any(lines.count(marker) != 1 for marker in markers):
        raise HomeAssistantError("Quellendiagnose unvollständig.")
    a, b, c = [lines.index(marker) for marker in markers]
    if not a < b < c or not any("inputMap: inputId -> TvInputState" in line for line in lines[b:c]):
        raise HomeAssistantError("TV-Eingangsliste nicht lesbar.")
    device = {}
    for line in lines[a+1:b]:
        key, sep, value = line.partition("=")
        if sep and key in ("manufacturer", "model", "android_release", "fire_os", "build"):
            device[key] = value.strip() or None
    inputs = {}
    for line in lines[b+1:c]:
        match = INPUT.fullmatch(line)
        if not match:
            continue
        input_id, state = match.groups()
        record = {"input_id": input_id, "package": input_id.split("/", 1)[0],
                  "type": classify_input(input_id), "reported_state": int(state),
                  "channel_count": None, "import_export": "unverified"}
        if input_id in inputs and inputs[input_id] != record:
            raise HomeAssistantError("Widersprüchliche TV-Eingangsdaten.")
        inputs[input_id] = record
    if not inputs:
        raise HomeAssistantError("Keine auswertbaren TV-Eingänge erkannt.")
    return {"device": device, "inputs": list(inputs.values()),
            "scope": "registered_inputs_only"}

async def discover_sources(manager):
    if manager.lock.locked():
        raise HomeAssistantError("Senderverwaltung läuft bereits.")
    async with manager.lock:
        # No navigation, tuning, import, provider writes or background polling.
        return parse_discovery(await manager.command(DISCOVERY_COMMAND))
