"""Read-only, separate ADB event connection; never shares the control lock."""
import asyncio
import re
from time import monotonic
from collections import deque
from .playback import NATIVE_EVENT

# The Android event tags are triggers, not authoritative power/source states.
# Do not assume that a vendor firmware emits all of them.
EVENT_COMMAND = (
    "echo FCM_STREAM_READY; exec logcat -b main -b system -b events -v epoch "
    "tvsdk_HbbTvTisSession:I power_screen_state:I power_screen_broadcast_done:I "
    "wm_resume_activity:I wm_pause_activity:I am_resume_activity:I am_pause_activity:I '*:S'"
)
LIFECYCLE_EVENT = re.compile(
    r"^\s*(\d{9,}(?:\.\d+)?)\s+\d+\s+\d+\s+[VDIWEF]\s+"
    r"(power_screen_state|power_screen_broadcast_done|wm_resume_activity|wm_pause_activity|"
    r"am_resume_activity|am_pause_activity)\s*:\s*(.*)$")


def lifecycle_stamp(line):
    match = LIFECYCLE_EVENT.fullmatch(line)
    if not match:
        return None
    if match[2].startswith(("wm_", "am_")) and "com.amazon.tv.livetv" not in match[3]:
        return None
    return float(match[1])


class EventLines:
    """ADB yields packet chunks, not necessarily complete UTF-8 lines."""
    def __init__(self):
        self.buffer = b""

    def feed(self, chunk):
        lines = (self.buffer + chunk).split(b"\n")
        self.buffer = lines.pop()
        if len(self.buffer) > 32768:
            self.buffer = b""
        return [line.decode("utf-8", errors="replace").strip()
                for line in lines if len(line) <= 32768]


def mode(report):
    status = (report or {}).get("status")
    if status in ("live_tv", "unknown_channel"):
        return "live"
    if status in ("not_live_tv", "not_broadcast"):
        return "other"
    if status == "off":
        return "off"
    return None


class EventEvidence:
    """Corroborate the actual bridge against independent playback snapshots."""
    REQUIRED = {"sleep", "wake", "leave_live", "enter_live"}

    def __init__(self):
        self.reset()

    def reset(self):
        self.tuner = deque(maxlen=32)
        self.lifecycle = {}
        self.confirmed_tuner = set()
        self.confirmed_lifecycle = set()
        self.misses = 0
        self.last_miss = None
        self.baseline_stamp = None
        self.previous_mode = None
        self.pending_miss = None

    def note(self, line, stamp):
        match = LIFECYCLE_EVENT.fullmatch(line)
        if match:
            kind = "power" if match[2].startswith("power_") else "source"
            self.lifecycle[kind] = stamp
        else:
            self.tuner.append(stamp)

    def sample(self, report, stamp, device_clock):
        current = mode(report)
        if current is None or device_clock is None:
            return
        before = self.previous_mode
        self.previous_mode = current
        # First snapshot after connection is a baseline, not a proof.
        if before is None:
            self.baseline_stamp = stamp
            return
        if before != current:
            if current == "off":
                kind, capability = "power", "sleep"
            elif before == "off":
                kind, capability = "power", "wake"
            elif current == "live":
                kind, capability = "source", "enter_live"
            else:
                kind, capability = "source", "leave_live"
            event = self.lifecycle.pop(kind, None)
            if event is not None and -1 <= device_clock - event <= 12:
                self.confirmed_lifecycle.add(capability)
            else:
                # A transition without corroboration invalidates previous proof.
                self.confirmed_lifecycle.discard(capability)
        if current == "live" and stamp is not None:
            if stamp in self.tuner and stamp != self.baseline_stamp:
                self.confirmed_tuner.add(stamp)
                self.pending_miss = None
            elif (self.baseline_stamp is not None and stamp > self.baseline_stamp
                  and stamp not in self.confirmed_tuner):
                # Allow a late packet to arrive before declaring a lost event.
                self.pending_miss = (stamp, device_clock)
            self.baseline_stamp = stamp
        if self.pending_miss is not None:
            missing, seen_at = self.pending_miss
            if missing in self.tuner:
                self.confirmed_tuner.add(missing)
                self.pending_miss = None
            elif device_clock - seen_at >= 3 and missing != self.last_miss:
                self.last_miss = missing
                self.misses += 1
                self.confirmed_tuner.clear()
                self.pending_miss = None

    @property
    def proven(self):
        return (len(self.confirmed_tuner) >= 2 and
                self.REQUIRED <= self.confirmed_lifecycle and self.misses == 0)


class EventMonitor:
    def __init__(self, transport, on_event, on_lost, metrics, on_ready=None):
        self.transport = transport
        self.on_event = on_event
        self.on_lost = on_lost
        self.on_ready = on_ready
        self.ready = False
        self.metrics = metrics
        self.task = None
        self.verified = False
        self.pending_stamp = None
        self.retry_after = 0
        self.evidence = EventEvidence()

    def start(self, create_task, baseline):
        if self.transport is None or baseline is None or not getattr(self.transport, 'can_stream', True):
            return
        if self.task is not None and not self.task.done():
            return
        if monotonic() < self.retry_after:
            return
        self.verified = False
        self.ready = False
        self.pending_stamp = None
        self.evidence.reset()
        self.task = create_task(self.run(baseline))

    def stop(self):
        if self.task is not None and not self.task.done():
            self.task.cancel()
        self.verified = False
        self.ready = False
        self.pending_stamp = None

    def confirm(self, stamp):
        # A connection or buffered historical line alone does not qualify.
        if (self.task is not None and not self.task.done()
                and self.pending_stamp is not None and stamp == self.pending_stamp):
            self.verified = True
        return self.verified

    def observe_snapshot(self, report, stamp, device_clock):
        source = getattr(self.transport, "event_source", None)
        if source != "bridge" or not self.ready:
            return
        self.evidence.sample(report, stamp, device_clock)
        self.metrics["bridge_confirmed_tuner"] = len(self.evidence.confirmed_tuner)
        self.metrics["bridge_confirmed_lifecycle"] = sorted(self.evidence.confirmed_lifecycle)
        self.metrics["bridge_missed_tuner"] = self.evidence.misses

    def polling_seconds(self, report, fallback):
        if (self.ready and getattr(self.transport, "event_source", None) == "bridge"
                and self.evidence.proven and mode(report) is not None):
            return None
        if mode(report) == "live":
            return live_poll_seconds(self.verified)
        return fallback

    async def run(self, baseline):
        lines = EventLines()
        seen = baseline
        lifecycle_seen = baseline
        try:
            async for chunk in self.transport.event_chunks(EVENT_COMMAND):
                for line in lines.feed(chunk):
                    if line == "FCM_STREAM_READY":
                        if not self.ready:
                            self.ready = True
                            self.metrics["stream_connections"] = self.metrics.get("stream_connections", 0) + 1
                            if self.on_ready is not None:
                                self.on_ready()
                        continue
                    match = NATIVE_EVENT.fullmatch(line)
                    if match is None:
                        stamp = lifecycle_stamp(line)
                        if stamp is not None and stamp > lifecycle_seen:
                            lifecycle_seen = stamp
                            self.evidence.note(line, stamp)
                            self.metrics["lifecycle_events"] = self.metrics.get("lifecycle_events", 0) + 1
                            self.on_event()
                        continue
                    stamp = float(match[1])
                    if stamp <= seen:
                        continue
                    seen = stamp
                    self.pending_stamp = stamp
                    self.evidence.note(line, stamp)
                    self.metrics["stream_events"] = self.metrics.get("stream_events", 0) + 1
                    self.on_event()
        except asyncio.CancelledError:
            raise
        except Exception:
            self.metrics["stream_failures"] = self.metrics.get("stream_failures", 0) + 1
        finally:
            self.verified = False
            self.ready = False
            self.pending_stamp = None
            self.retry_after = monotonic() + 60
            self.on_lost()


def live_poll_seconds(verified):
    # Source/power changes do not reliably emit tuner events; retain a
    # low-frequency safety check even when the stream is proven.
    return 120 if verified else 15
