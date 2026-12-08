"""Read-only diagnostic for identifying the current native TV channel."""
import re
import unicodedata
from time import monotonic
from .command_gate import background_slot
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
        report = parse_probe(await manager.command(COMMAND))
        production = parse_probe(await manager.command(STARTUP_COMMAND))
        session, status = current_session(production)
        from .tuning import channel_snapshot
        data = await channel_snapshot(manager)
        cached = await read_saved_playback(manager, data)
        tracker = PlaybackTracker()
        restored = restore_session(tracker, production, cached)
        rows = data["rows"]
        observed = tracker.update(production, rows, startup=True)
        return {**report, "production_sample": production,
                "active_session": session, "session_status": status,
                "saved_session": cached, "saved_session_matches": restored,
                "parsed_result": mapped_programme(observed, rows, list_kind=verified_list_kind(data)),
                "device_properties": getattr(manager, "device_metadata_diagnostics", {}),
                "last_playback_query_seconds": getattr(manager, "last_playback_query_seconds", None),
                "last_tune_command_seconds": getattr(manager, "last_tune_command_seconds", None),
                "live_sensor_report": getattr(manager, "playback_report", {}),
                "performance": dict(getattr(manager, "playback_metrics", {}))}


# Do not read the entire log on every poll. Restrict to the known tuner tag,
# current process, and epoch timestamps. The initial result may be unknown.
# In standby only the power dump is needed; outside Live TV only power and
# foreground activity are needed. Markers stay identical for the parser.
CURRENT_COMMAND = (
    "echo FCM_POWER; P=$(dumpsys power | grep -E 'mWakefulness=' | head -n 4); printf '%s\\n' \"$P\"; "
    "echo FCM_ACTIVITY; L=0; case \"$P\" in *mWakefulness=Awake*) "
    "A=$(dumpsys activity activities | grep -E 'mResumedActivity|topResumedActivity' | head -n 8); "
    "printf '%s\\n' \"$A\"; case \"$A\" in *com.amazon.tv.livetv/.TvChannelsPlayerActivity*) L=1;; esac;; esac; "
    "echo FCM_TUNER; if [ \"$L\" = 1 ]; then "
    "dumpsys tv_input | sed -n '/sessionStateMap:/,/mainSessionToken:/p' | "
    "grep -E 'SessionState@|inputId:|sessionId:|callingPid:|sessionToken:|mainSessionToken:|currentChannel(Name|Number|Uri):' | head -n 60; fi; "
    "echo FCM_MEDIA; if [ \"$L\" = 1 ]; then date +%s; pidof com.amazon.tv.livetv; fi; "
    "echo FCM_TUNE_EVENTS; if [ \"$L\" = 1 ]; then "
    "logcat -d -t 3000 -v epoch 2>/dev/null | grep -E 'tvsdk_HbbTvTisSession.*onChannelChanged|StationTuner.*Tune to' | tail -n 80; fi; "
    "echo FCM_END"
)
STARTUP_COMMAND = CURRENT_COMMAND.replace(
    "logcat -d -t 3000 -v epoch",
    "logcat -d -v epoch"
)

def incremental_command(device_clock):
    """Read by device time, not total message count. Overlap for races."""
    if type(device_clock) is not int or device_clock < 1000000000:
        return STARTUP_COMMAND
    since = max(1000000000, device_clock - 3)
    return CURRENT_COMMAND.replace("logcat -d -t 3000 -v epoch",
                                   f"logcat -d -t '{since}.000' -v epoch")


def sample_clock(sections):
    lines = sections["media"].splitlines()
    return int(lines[0]) if lines and lines[0].isdigit() else None

LIVE = re.compile(r"com\.amazon\.tv\.livetv/\.TvChannelsPlayerActivity(?:Alias)?(?:[\s}]|$)")
EVENT = re.compile(r"^\s*(\d{9,}(?:\.\d+)?)\s+(\d+)\s+\d+\s+[VDIWEF]\s+StationTuner\s*:\s*Tune to\s+(.+?)\s*$")
INPUT_KIND = {"satellite": "satellite", "cable": "cable", "terrestrial": "terrestrial"}


# Verified on the Xiaomi/VEWD tuner: onChannelChanged is emitted by the
# tuner process, NOT the Amazon Live TV activity's callingPid.
NATIVE_EVENT = re.compile(
    r"^\s*(\d{9,}(?:\.\d+)?)\s+\d+\s+\d+\s+[VDIWEF]\s+"
    r"tvsdk_HbbTvTisSession\s*:\s*onChannelChanged\s+(.+)$")
NATIVE_TYPE = {"TYPE_DVB_S": "satellite", "TYPE_DVB_S2": "satellite",
               "TYPE_DVB_C": "cable", "TYPE_DVB_C2": "cable",
               "TYPE_DVB_T": "terrestrial", "TYPE_DVB_T2": "terrestrial"}


def native_channel_event(line, kind):
    match = NATIVE_EVENT.fullmatch(line)
    if not match:
        return None
    body = match[2]
    delivery = re.search(r"\btype=(TYPE_DVB_[A-Z0-9]+)\s", body)
    if not delivery or NATIVE_TYPE.get(delivery[1]) != kind:
        return None
    # The display name and programme number are independent fields.
    display = re.search(r"(?:^|\s)display_name=(.*?)(?=\s+display_number=|, quiet:|$)", body)
    number = re.search(r"(?:^|\s)display_number=(\d+)(?:,|\s|$)", body)
    name = display[1].strip() if display else None
    if name and name.lower() in ("null", "unknown", "none"):
        name = None
    slot = int(number[1]) if number and int(number[1]) > 0 else None
    if slot is None:
        return None
    if "service_type=SERVICE_TYPE_AUDIO_VIDEO" not in body:
        return None
    result = {"name": name or None, "number": slot,
              "source": "tuner_reported_selection", "number_source": "native_display_number"}
    # Capture the native provider ID without guessing its export format.
    provider = re.search(r"\binternal_provider_id=(\S+)", body)
    if provider:
        result["native_id"] = provider[1]
    # Optional native identity fields.
    for field in ("service_id", "original_network_id", "transport_stream_id"):
        value = re.search(r"\b" + field + r"=(\d+)(?:\s|$)", body)
        if value:
            result[field] = int(value[1])
    return float(match[1]), result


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
            "number": int(nums[0]) if len(nums) == 1 and int(nums[0]) > 0 else None}, "live_tv"


class PlaybackTracker:
    """Track only tuner-reported information for the currently active session.

    A tune log is a reported selection, not a decoded-video confirmation.
    Never reuse it across session changes or after leaving Live TV.
    """
    def __init__(self):
        self.session = None
        self.last = None
        self.last_event = None
        self.watermark = None

    def reset(self):
        if self.last_event is not None:
            self.watermark = max(self.watermark or 0, self.last_event)
        self.session = self.last = self.last_event = None

    def update(self, sections, rows=(), *, startup=False):
        session, status = current_session(sections)
        if session is None:
            # Missing/partial dumpsys during a short interruption is not a
            # confirmed session exit. Hide the value but preserve recovery.
            if status in ("off", "not_live_tv", "not_broadcast"):
                self.reset()
            return {"name": None, "status": status}
        identity = (session["id"], session["pid"], session["kind"])
        # Only the first acquisition (not a subsequent source/session change)
        # may infer an existing channel from retained native tuner history.
        initial_history = startup and self.session in (None, identity) and self.watermark is None
        new_session = identity != self.session
        if new_session:
            self.reset()
            self.session = identity
        if session["name"] or (session["number"] is not None and session["number"] > 0):
            self.last = {"name": session["name"], "number": session["number"],
                         "source": "active_session"}
        else:
            clock = sections["media"].splitlines()
            now = int(clock[0]) if clock and clock[0].isdigit() else None
            process_ids = set(clock[1].split()) if len(clock) > 1 else set()
            matches = []
            if now is not None:
                for line in sections["tune_events"].splitlines():
                    native = native_channel_event(line, session["kind"])
                    if native is not None:
                        matches.append(native)
                        continue
                    # An event with another delivery type or invalid service
                    # supersedes older candidates; never resurrect a prior TV channel.
                    unmatched = NATIVE_EVENT.fullmatch(line)
                    if unmatched is not None:
                        matches.append((float(unmatched[1]), None))
                        continue
                    match = EVENT.fullmatch(line)
                    if match and match[2] == session["pid"] and session["pid"] in process_ids:
                        name = match[3].strip()
                        exact = [row for row in rows if row[4] == name]
                        result = ({"name": name, "number": int(exact[0][1]),
                                   "source": "tuner_reported_selection", "number_source": "verified_channel_list"}
                                  if len(exact) == 1 else None)
                        matches.append((float(match[1]), result))
            if matches:
                stamp, result = max(matches, key=lambda x: x[0])
                # Old native events are useful at HA startup when the TV
                # is already playing. They are evidence of the last known
                # selection, not an independently queried current channel.
                native_history = initial_history and result is not None and "service_id" in result
                age = now - stamp
                newer_in_same_session = not new_session and self.last_event is not None
                if age >= -1 and (age <= 30 or native_history or newer_in_same_session) and (self.last_event is None or stamp > self.last_event) and (self.watermark is None or stamp > self.watermark):
                    self.last_event = stamp
                    self.last = result
                    if self.last is not None and native_history and age > 30:
                        self.last = dict(self.last, evidence="retained_tuner_event",
                                         event_age_seconds=int(age))
            if self.last and self.last.get("source") == "active_session":
                self.last = None
        result = dict(self.last or {"name": None})
        result.update(status="live_tv" if (result.get("name") or result.get("number") is not None) else "unknown_channel",
                      reception=session["kind"])
        return result



def mapped_programme(report, rows, *, list_kind=None):
    """Distinguish provider numbering from verified TV programme positions.

    Exact native ID wins, otherwise a unique exact station name (including
    quality and region). Do not use the provider number as a reordered slot.
    """
    result = dict(report)
    if result.get("status") != "live_tv":
        return result
    if result.get("number_source") != "native_display_number":
        return result
    result["native_display_number"] = result.pop("number", None)
    result["number"] = None
    result["number_source"] = "unresolved"
    if list_kind != result.get("reception"):
        return result
    native_id = result.get("native_id")
    exact = [row for row in rows if native_id and row[3] == native_id]
    if not exact and result.get("name"):
        normalize = lambda value: unicodedata.normalize("NFKC", value).strip().casefold()
        name = normalize(result["name"])
        exact = [row for row in rows if normalize(row[4]) == name]
    if len(exact) == 1:
        result["number"] = int(exact[0][1])
        result["number_source"] = "verified_channel_list"
        if not result.get("name"):
            result["name"] = exact[0][4]
    return result


def verified_list_kind(data):
    if not data.get("broadcast_experimental_active"):
        return "satellite"
    label = str((data.get("broadcast_tuning") or {}).get("group", "")).casefold()
    if any(word in label for word in ("terrestr", "antenne", "dvb-t")):
        return "terrestrial"
    if any(word in label for word in ("kabel", "cable", "dvb-c")):
        return "cable"
    if any(word in label for word in ("satellit", "hd+", "dvb-s")):
        return "satellite"
    return None


PLAYBACK_CACHE = "last_observed_playback"


def restore_session(tracker, sections, record):
    """Infer last known station only for the identical, still-active session."""
    session, _ = current_session(sections)
    if not session or not isinstance(record, dict):
        return False
    identity = (session["id"], session["pid"], session["kind"])
    stamp = record.get("event")
    raw = record.get("selection")
    if (record.get("session") != list(identity) or type(stamp) not in (int, float)
            or not isinstance(raw, dict) or raw.get("source") != "tuner_reported_selection"
            or not (raw.get("name") or raw.get("number") is not None)):
        return False
    clock = sections["media"].splitlines()
    if not clock or not clock[0].isdigit() or stamp > int(clock[0]) + 1:
        return False
    tracker.session = identity
    tracker.last_event = stamp
    tracker.last = {**raw, "evidence": "restored_same_session"}
    return True


def playback_record(tracker):
    if (tracker.session is None or tracker.last_event is None or not tracker.last
            or tracker.last.get("source") != "tuner_reported_selection"):
        return None
    if tracker.last.get("evidence") in ("restored_same_session", "retained_tuner_event"):
        return None
    return {"session": list(tracker.session), "event": tracker.last_event,
            "selection": dict(tracker.last)}



async def read_saved_playback(manager, snapshot):
    store = getattr(manager, "playback_store", None)
    if store is not None:
        value = await store.async_load()
        if isinstance(value, dict) and PLAYBACK_CACHE in value:
            return value[PLAYBACK_CACHE]
    return snapshot.get(PLAYBACK_CACHE)


async def write_saved_playback(manager, record):
    store = getattr(manager, "playback_store", None)
    if store is not None:
        await store.async_save({PLAYBACK_CACHE: record})
    else:
        # Compatibility with test managers / older internal callers.
        data = await manager.store.async_load() or {}
        if record is None:
            data.pop(PLAYBACK_CACHE, None)
        else:
            data[PLAYBACK_CACHE] = record
        await manager.store.async_save(data)


def poll_seconds(report):
    status = report.get("status")
    if status in ("off", "unavailable"):
        return 60
    if status in ("not_live_tv", "not_broadcast"):
        return 30
    return 15


class PlaybackReader:
    """One TV sample for every HA sensor and the programme input."""
    def __init__(self, manager):
        self.manager = manager
        self.tracker = PlaybackTracker()
        self.initial_sample = True
        self.recover_history = True
        self.last_full_history_at = None
        self.last_sample_clock = None
        self.saved_loaded = False
        self.saved_record = None
        self.metrics = {"samples": 0, "full_history": 0, "skipped_busy": 0,
                        "storage_writes": 0, "adb_seconds_total": 0.0, "incremental_samples": 0}
        manager.playback_metrics = self.metrics

    async def read(self):
        from .tuning import channel_snapshot
        async with background_slot(self.manager) as acquired:
            if not acquired:
                self.metrics["skipped_busy"] += 1
                return {"name": None, "number": None, "status": "busy"}
            try:
                startup = self.initial_sample
                started = monotonic()
                # Run full log recovery at startup or, while unresolved, at
                # most once every five minutes. Ordinary samples still track
                # recent tuner events every 15 seconds while watching.
                # Periodic bounded reconciliation even for a known station.
                # This also recovers if the firmware rejects time-based log reads.
                full = (self.last_sample_clock is None or
                        self.last_full_history_at is None or
                        started - self.last_full_history_at >= 300)
                command = STARTUP_COMMAND if full else incremental_command(self.last_sample_clock)
                self.metrics["samples"] += 1
                if not full:
                    self.metrics["incremental_samples"] += 1
                try:
                    raw = await self.manager.command(command)
                finally:
                    duration = monotonic() - started
                    self.manager.last_playback_query_seconds = round(duration, 3)
                    self.metrics["adb_seconds_total"] = round(self.metrics["adb_seconds_total"] + duration, 3)
                sections = parse_probe(raw)
                session, session_status = current_session(sections)
                clock = sample_clock(sections)
                if session is not None and clock is not None:
                    if full:
                        self.last_full_history_at = started
                        self.metrics["full_history"] += 1
                    if self.last_sample_clock is not None and clock < self.last_sample_clock:
                        # TV clock corrected backwards: reacquire on the next poll.
                        self.last_sample_clock = None
                        self.last_full_history_at = None
                        self.tracker = PlaybackTracker()
                        self.initial_sample = True
                    else:
                        self.last_sample_clock = clock
                elif session_status in ("off", "not_live_tv", "not_broadcast"):
                    self.last_sample_clock = None
                    self.last_full_history_at = None

                # The archive is only loaded/reparsed on a revision change.
                # All updates of the archive are serialized by manager.lock.
                data = await channel_snapshot(self.manager)
                rows = data["rows"]
                if not self.saved_loaded:
                    self.saved_record = await read_saved_playback(self.manager, data)
                    self.saved_loaded = True
                    # Migrate once without rewriting the existing archive.
                    if self.saved_record is not None and getattr(self.manager, "playback_store", None) is not None:
                        if data.get(PLAYBACK_CACHE) == self.saved_record:
                            await write_saved_playback(self.manager, self.saved_record)
                            self.metrics["storage_writes"] += 1
                if session is not None and self.tracker.session is None:
                    restore_session(self.tracker, sections, self.saved_record)
                report = self.tracker.update(sections, rows, startup=startup and session is not None)
                if report.get("status") == "live_tv" or session_status in ("off", "not_live_tv", "not_broadcast"):
                    self.initial_sample = False
                self.recover_history = report.get("status") == "unknown_channel" or session_status == "unknown"
                saved = playback_record(self.tracker)
                clear = (session_status in ("off", "not_live_tv", "not_broadcast") or
                         (session is not None and self.tracker.session is not None and
                          isinstance(self.saved_record, dict) and
                          self.saved_record.get("session") != list(self.tracker.session)) or
                         (session is not None and self.tracker.last_event is not None and self.tracker.last is None))
                if (saved is not None and saved != self.saved_record) or (saved is None and self.saved_record is not None and clear):
                    await write_saved_playback(self.manager, saved)
                    self.saved_record = saved
                    self.metrics["storage_writes"] += 1
                return mapped_programme(report, rows, list_kind=verified_list_kind(data))
            except (HomeAssistantError, OSError, ValueError):
                self.recover_history = True
                raise
