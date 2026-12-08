"""Read-only diagnostic for identifying the current native TV channel."""
import re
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


# Do not read the entire log on every poll. Restrict to the known tuner tag,
# current process, and epoch timestamps. The initial result may be unknown.
CURRENT_COMMAND = (
    "echo FCM_POWER; dumpsys power | grep -E 'mWakefulness=' | head -n 4; "
    "echo FCM_ACTIVITY; dumpsys activity activities | grep -E 'mResumedActivity|topResumedActivity' | head -n 8; "
    "echo FCM_TUNER; dumpsys tv_input | sed -n '/sessionStateMap:/,/mainSessionToken:/p' | "
    "grep -E 'SessionState@|inputId:|sessionId:|callingPid:|sessionToken:|mainSessionToken:|currentChannel(Name|Number|Uri):' | head -n 60; "
    "echo FCM_MEDIA; date +%s; pidof com.amazon.tv.livetv; "
    "echo FCM_TUNE_EVENTS; logcat -d -t 200 -v epoch -s StationTuner:V '*:S' 2>/dev/null; "
    "echo FCM_END"
)
LIVE = re.compile(r"com\.amazon\.tv\.livetv/\.TvChannelsPlayerActivity(?:Alias)?(?:[\s}]|$)")
EVENT = re.compile(r"^\s*(\d{9,}(?:\.\d+)?)\s+(\d+)\s+\d+\s+[VDIWEF]\s+StationTuner\s*:\s*Tune to\s+(.+?)\s*$")
INPUT_KIND = {"satellite": "satellite", "cable": "cable", "terrestrial": "terrestrial"}


def current_session(sections):
    power = set(re.findall(r"mWakefulness=(\w+)", sections["power"]))
    if power & {"Asleep", "Dozing"}:
        return None, "off"
    if power != {"Awake"}:
        return None, "unknown"
    if not any(LIVE.search(line) for line in sections["activity"].splitlines()
               if "mResumedActivity" in line or "topResumedActivity" in line):
        return None, "not_live_tv"
    tuner = sections["tuner"]
    tokens = re.findall(r"(?m)^\s*mainSessionToken:\s*(\S+)", tuner)
    if len(set(tokens)) != 1 or tokens[0] == "null":
        return None, "unknown"
    blocks = re.split(r"(?m)^\s*\S+:\s+\S*SessionState@\S+\s*$", tuner)
    matching = [b for b in blocks[1:] if re.search(
        r"(?m)^\s*sessionToken:\s*" + re.escape(tokens[0]) + r"\s*$", b)]
    if len(matching) != 1:
        return None, "unknown"
    block = matching[0]
    input_ids = re.findall(r"(?m)^\s*inputId:\s*(\S+)", block)
    pids = re.findall(r"(?m)^\s*callingPid:\s*(\d+)", block)
    ids = re.findall(r"(?m)^\s*sessionId:\s*(\S+)", block)
    if len(input_ids) != 1 or len(pids) != 1 or len(ids) != 1:
        return None, "unknown"
    kind = next((v for k, v in INPUT_KIND.items() if k in input_ids[0].lower()), None)
    if not kind:
        return None, "not_broadcast"
    names = re.findall(r"(?m)^\s*currentChannelName:\s*(.+?)\s*$", block)
    nums = re.findall(r"(?m)^\s*currentChannelNumber:\s*(\d+)\s*$", block)
    return {"id": ids[0], "pid": pids[0], "kind": kind,
            "name": names[0] if len(names) == 1 and names[0] not in ("null", "unknown") else None,
            "number": int(nums[0]) if len(nums) == 1 else None}, "live_tv"


class PlaybackTracker:
    """Track only tuner-reported information for the currently active session.

    A tune log is a reported selection, not a decoded-video confirmation.
    Never reuse it across session changes or after leaving Live TV.
    """
    def __init__(self):
        self.session = None
        self.last = None
        self.last_event = None

    def reset(self):
        self.session = self.last = self.last_event = None

    def update(self, sections, rows=()):
        session, status = current_session(sections)
        if session is None:
            self.reset()
            return {"name": None, "status": status}
        identity = (session["id"], session["pid"], session["kind"])
        new_session = identity != self.session
        if new_session:
            self.reset()
            self.session = identity
        if session["name"]:
            self.last = {"name": session["name"], "number": session["number"],
                         "source": "active_session"}
        else:
            clock = sections["media"].splitlines()
            now = int(clock[0]) if clock and clock[0].isdigit() else None
            process_ids = set(clock[1].split()) if len(clock) > 1 else set()
            matches = []
            if now is not None and session["pid"] in process_ids:
                for line in sections["tune_events"].splitlines():
                    match = EVENT.fullmatch(line)
                    if match and match[2] == session["pid"]:
                        matches.append((float(match[1]), match[3].strip()))
            if matches:
                stamp, name = max(matches, key=lambda x: x[0])
                # On initial acquisition only accept a recent event. While
                # tracking this session, accept newer events, not old logs.
                if 0 <= now - stamp <= 30 and (self.last_event is None or stamp > self.last_event):
                    self.last_event = stamp
                    exact = [row for row in rows if row[4] == name]
                    if len(exact) == 1:
                        self.last = {"name": name, "number": int(exact[0][1]),
                                     "source": "tuner_reported_selection"}
                    else:
                        self.last = None
            if self.last and self.last.get("source") == "active_session":
                self.last = None
        result = dict(self.last or {"name": None})
        result.update(status="live_tv" if result.get("name") else "unknown_channel",
                      reception=session["kind"])
        return result
