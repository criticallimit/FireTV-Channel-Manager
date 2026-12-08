"""Read-only, separate ADB event connection; never shares the control lock."""
import asyncio
import re
from time import monotonic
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

    def start(self, create_task, baseline):
        if self.transport is None or baseline is None:
            return
        if self.task is not None and not self.task.done():
            return
        if monotonic() < self.retry_after:
            return
        self.verified = False
        self.ready = False
        self.pending_stamp = None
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
                            self.metrics["lifecycle_events"] = self.metrics.get("lifecycle_events", 0) + 1
                            self.on_event()
                        continue
                    stamp = float(match[1])
                    if stamp <= seen:
                        continue
                    seen = stamp
                    self.pending_stamp = stamp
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
