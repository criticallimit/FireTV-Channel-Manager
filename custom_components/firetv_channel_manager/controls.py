"""Local remote keys; serialize with HD+ import and tuning."""
from homeassistant.exceptions import HomeAssistantError
from .operations import control_access

# Audio controls are HTTPS-only; the other keys retain native ADB codes.
REMOTE_KEYS = {
    "volume_up": (None, "Lautstärke +", "mdi:volume-plus"),
    "volume_down": (None, "Lautstärke −", "mdi:volume-minus"),
    "mute": (None, "Stumm umschalten", "mdi:volume-mute"),
    "channel_up": (166, "Programm +", "mdi:chevron-up"),
    "channel_down": (167, "Programm −", "mdi:chevron-down"),
    "live_tv": (170, "Live-TV", "mdi:television-classic"),
}

async def press_remote_key(manager, kind):
    if kind not in REMOTE_KEYS:
        raise HomeAssistantError("Unbekannte Fernbedienungstaste.")
    async with control_access(manager):
        if kind in ("volume_up", "volume_down", "mute"):
            https = getattr(manager, "remote_https", None)
            if https is None or not await https(kind):
                raise HomeAssistantError("HTTPS-Steuerung nicht verfügbar. Kopplung und TV-Verbindung prüfen. Kein ADB-Ersatzbefehl.")
            return
        if await manager.power_state() != "on":
            raise HomeAssistantError("Fernseher zuerst einschalten.")
        result = await manager.command(f"input keyevent {REMOTE_KEYS[kind][0]} && echo SENT")
        if "SENT" not in result.splitlines():
            raise HomeAssistantError("Fernbedienungsbefehl konnte nicht gesendet werden.")
    # Request a bounded read-only follow-up after releasing the command lock.
    followup = getattr(manager, "channel_followup", None)
    if followup is not None:
        followup(kind=kind)
