"""Read-only diagnostic for identifying the current native TV channel."""
from homeassistant.exceptions import HomeAssistantError

COMMAND = (
    "echo FCM_POWER; dumpsys power | grep -E 'mWakefulness=' | head -n 4; "
    "echo FCM_ACTIVITY; dumpsys activity activities | grep -E 'mResumedActivity|topResumedActivity' | head -n 8; "
    "echo FCM_TUNER; dumpsys tv_input | sed -n '/sessionStateMap:/,/mCallbacks:/p' | head -n 100; "
    "dumpsys tv_input | grep -E 'mainSessionToken:' | head -n 4; "
    "echo FCM_MEDIA; dumpsys media_session | grep -E 'com\\.amazon\\.tv\\.livetv|metadata:|active=|state=|description=' | head -n 50; "
    "echo FCM_TUNE_EVENTS; logcat -d -t 3000 -v threadtime 2>/dev/null | "
    "grep -E 'StationTuner|TunedPlayback|currentChannelUri|TvView\\.tune|display_name=|display_number=' | tail -n 35; "
    "echo FCM_END"
)
SECTIONS = ("POWER", "ACTIVITY", "TUNER", "MEDIA", "TUNE_EVENTS")


def parse_probe(raw):
    lines = raw.splitlines()
    markers = ["FCM_" + section for section in SECTIONS] + ["FCM_END"]
    if any(lines.count(marker) != 1 for marker in markers):
        raise HomeAssistantError("Wiedergabediagnose unvollständig.")
    indices = [lines.index(marker) for marker in markers]
    if indices != sorted(indices):
        raise HomeAssistantError("Wiedergabediagnose nicht eindeutig.")
    return {section.lower(): "\n".join(lines[indices[j]+1:indices[j+1]])
            for j, section in enumerate(SECTIONS)}


async def inspect_playback(manager):
    if manager.lock.locked():
        raise HomeAssistantError("Senderverwaltung läuft bereits.")
    async with manager.lock:
        return parse_probe(await manager.command(COMMAND))
