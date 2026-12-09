"""Local remote keys; serialize with HD+ import and tuning."""
from homeassistant.exceptions import HomeAssistantError
from .operations import control_access

# Standard Android TV key codes. Device support is hardware dependent.
REMOTE_KEYS = {
    "volume_up": (24, "Lautstärke +", "mdi:volume-plus"),
    "volume_down": (25, "Lautstärke −", "mdi:volume-minus"),
    "mute": (164, "Stumm umschalten", "mdi:volume-mute"),
    "channel_up": (166, "Programm +", "mdi:chevron-up"),
    "channel_down": (167, "Programm −", "mdi:chevron-down"),
    "live_tv": (170, "Live-TV", "mdi:television-classic"),
}

# The Xiaomi opens a navigation overlay on D-pad Up/Down. Use a
# verified adjacent programme number instead of those navigation keys.
HTTPS_KEYS = {"volume_up": "volume_up", "volume_down": "volume_down", "mute": "mute"}


def direct_remote_command(kind):
    """Match the existing power_state guard, then dispatch a single key."""
    if kind != "live_tv":
        raise HomeAssistantError("Unbekannte direkte TV-Taste.")
    code = REMOTE_KEYS[kind][0]
    return (
        "if dumpsys power | grep -E '^[[:space:]]*mWakefulness=(Awake|Asleep|Dozing|Dreaming)([^[:alnum:]_]|$)' "
        "| head -n 1 | grep -qE 'mWakefulness=(Awake|Dreaming)([^[:alnum:]_]|$)'; "
        f"then input keyevent {code} && echo SENT; else echo TV_OFF; fi"
    )


async def press_remote_key(manager, kind):
    if kind not in REMOTE_KEYS:
        raise HomeAssistantError("Unbekannte Fernbedienungstaste.")
    async with control_access(manager):
        if kind in ("channel_up", "channel_down"):
            from .tuning import step_programme
            await step_programme(manager, 1 if kind == "channel_up" else -1)
            return
        https = getattr(manager, "remote_https", None)
        if kind in HTTPS_KEYS:
            if https is None or not await https(HTTPS_KEYS[kind]):
                raise HomeAssistantError("HTTPS-Steuerung nicht verfügbar. Kein ADB-Ersatzbefehl.")
            return
        # The explicit Live-TV launch is not a fallback for an HTTPS command.
        if kind == "live_tv" and getattr(manager, "transport", None) is not None:
            result = await manager.command(direct_remote_command(kind))
            if "TV_OFF" in result.splitlines():
                raise HomeAssistantError("Fernseher zuerst einschalten.")
        else:
            if await manager.power_state() != "on":
                raise HomeAssistantError("Fernseher zuerst einschalten.")
            result = await manager.command(f"input keyevent {REMOTE_KEYS[kind][0]} && echo SENT")
        if "SENT" not in result.splitlines():
            raise HomeAssistantError("Fernbedienungsbefehl konnte nicht gesendet werden.")
