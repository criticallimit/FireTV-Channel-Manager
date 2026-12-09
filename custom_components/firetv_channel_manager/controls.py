"""Local remote keys; serialize with HD+ import and tuning."""
from homeassistant.exceptions import HomeAssistantError

# Standard Android TV key codes. Device support is hardware dependent.
REMOTE_KEYS = {
    "volume_up": (24, "Lautstärke +", "mdi:volume-plus"),
    "volume_down": (25, "Lautstärke −", "mdi:volume-minus"),
    "mute": (164, "Stumm umschalten", "mdi:volume-mute"),
    "channel_up": (166, "Programm +", "mdi:chevron-up"),
    "channel_down": (167, "Programm −", "mdi:chevron-down"),
    "live_tv": (170, "Live-TV", "mdi:television-classic"),
}

async def press_remote_key(manager, kind):
    if kind not in REMOTE_KEYS:
        raise HomeAssistantError("Unbekannte Fernbedienungstaste.")
    if manager.lock.locked():
        raise HomeAssistantError("Senderverwaltung läuft bereits. TV-Steuerung vorübergehend gesperrt.")
    async with manager.lock:
        https = getattr(manager, "remote_https", None)
        if kind in ("volume_up", "volume_down", "mute") and https is not None:
            if await https(kind):
                return
        if await manager.power_state() != "on":
            raise HomeAssistantError("Fernseher zuerst einschalten.")
        result = await manager.command(f"input keyevent {REMOTE_KEYS[kind][0]} && echo SENT")
        if "SENT" not in result.splitlines():
            raise HomeAssistantError("Fernbedienungsbefehl konnte nicht gesendet werden.")
