"""Corroborated tuner and lifecycle hints; never publish an unconfirmed state."""
import asyncio
import re
from collections import deque

from .playback import NATIVE_EVENT

ACTIVE_FALLBACK = 15
STANDBY_FALLBACK = 60
HEALTHY_ACTIVE_CHECK = 120
HEALTHY_STANDBY_CHECK = 120
POWER_CONFIRM_WINDOW = 5
REQUIRED_POWER_CYCLES = 2
LIFECYCLE = re.compile(
    r"^\s*(\d{9,}(?:\.\d+)?)\s+\d+\s+\d+\s+[VDIWEF]\s+"
    r"(power_screen_state|power_screen_broadcast_done|wm_resume_activity|wm_pause_activity|"
    r"am_resume_activity|am_pause_activity)\s*:\s*(.*)$")


class StandbyEvidence:
    """Require two distinct, promptly confirmed sleep/wake pairs on one stream.

    A screen event is only a hint. It must agree with the independent
    playback/power sample. Never infer a state or retain evidence across loss.
    """
    def __init__(self):
        self.reset()

    def reset(self):
        self.cycles = 0
        self.mode = None
        self.clock = None
        self.hint = None
        self.sleep_proven = False
        self.explicit_transition = False

    def explicit_control(self):
        # A commanded transition is not evidence that spontaneous wake is
        # detected by the listener. Keep the prior baseline only.
        mode, clock = self.mode, self.clock
        self.reset()
        self.mode, self.clock = mode, clock
        self.explicit_transition = True

    def note(self, stamp, body):
        # Android event log defines offOrOn/on as the first integer field.
        # Support list formatting and a lone 0/1; reject other vendor formats.
        match = re.fullmatch(r"\[\s*([01])(?:\s*,\s*-?\d+)+\s*\]|([01])", body.strip())
        if match:
            state = "on" if (match[1] or match[2]) == "1" else "off"
            if self.hint is None or stamp >= self.hint[0]:
                self.hint = (stamp, state)

    def sample(self, report, clock, event_confirmation):
        status = report.get("status")
        state = ("off" if status == "off" else "on" if status in
                 ("live_tv", "unknown_channel", "not_live_tv", "not_broadcast") else None)
        if state is None or (self.clock is not None and clock < self.clock):
            self.reset()
            return
        before, previous_clock = self.mode, self.clock
        self.mode, self.clock = state, clock
        hint = self.hint
        self.hint = None
        if before is None:
            return
        if before == state:
            # A contrary power hint which did not match the device sample
            # invalidates optimization, without publishing an inferred state.
            if hint is not None and hint[1] != state:
                self.cycles = 0
                self.sleep_proven = False
            return
        fresh = (event_confirmation and not self.explicit_transition and
                 hint is not None and hint[1] == state and
                 previous_clock is not None and hint[0] >= previous_clock and
                 -1 <= clock - hint[0] <= POWER_CONFIRM_WINDOW)
        self.explicit_transition = False
        if not fresh:
            self.cycles = 0
            self.sleep_proven = False
        elif state == "off":
            self.sleep_proven = True
        else:
            if self.sleep_proven:
                self.cycles = min(REQUIRED_POWER_CYCLES, self.cycles + 1)
            else:
                self.cycles = 0
            self.sleep_proven = False

    @property
    def qualified(self):
        return self.cycles >= REQUIRED_POWER_CYCLES and self.sleep_proven


class EventPolicy:
    """No slow cadence unless independent samples corroborate the stream.

    A coalesced pending flag schedules at most one confirmation read for a
    burst. An event received during a read remains pending for the next read.
    The caller owns timers, serialization, timeout and transport lifecycle.
    """
    def __init__(self):
        self.ready = False
        self.mode = None
        self.baseline = None
        self.pending = False
        self.seen = deque(maxlen=128)
        self.tuner = deque(maxlen=32)
        self.confirmed = set()
        self.transitions = set()
        self.lifecycle = {}
        self.last_stamp = None
        self.last_clock = None
        self.misses = 0
        self.standby = StandbyEvidence()

    def stream_ready(self, device_epoch):
        self.ready = True
        self.standby.reset()
        self.mode = None
        self.baseline = float(device_epoch)
        self.seen.clear()
        self.tuner.clear()
        self.confirmed.clear()
        self.transitions.clear()
        self.lifecycle.clear()
        self.last_stamp = None
        self.last_clock = None
        self.pending = True  # reconcile after connecting, before trusting new events

    def stream_lost(self):
        self.ready = False
        self.standby.reset()
        self.confirmed.clear()
        self.transitions.clear()
        self.pending = True  # immediate recovery, then normal fallback

    def event(self, line):
        if not self.ready:
            return False
        native = NATIVE_EVENT.fullmatch(line)
        lifecycle = LIFECYCLE.fullmatch(line)
        if native is None and lifecycle is None:
            return False
        match = native or lifecycle
        stamp = float(match[1])
        if stamp < self.baseline:
            return False
        if lifecycle and lifecycle[2].startswith(("wm_", "am_")) and "com.amazon.tv.livetv" not in lifecycle[3]:
            return False
        # Identical messages can be repeated after history replay.
        if line in self.seen:
            return False
        self.seen.append(line)
        if native:
            self.tuner.append(stamp)
        else:
            group = "power" if lifecycle[2].startswith("power_") else "source"
            self.lifecycle[group] = stamp
            if group == "power":
                self.standby.note(stamp, lifecycle[3])
        self.pending = True
        return True

    def take_request(self):
        result, self.pending = self.pending, False
        return result

    @staticmethod
    def report_mode(report):
        return {"live_tv": "live", "unknown_channel": "unknown",
                "not_live_tv": "other", "not_broadcast": "other",
                "off": "off"}.get(report.get("status"), "unknown")

    def snapshot(self, report, stamp, device_epoch, *, event_confirmation=False):
        previous, current = self.mode, self.report_mode(report)
        self.mode = current
        if not self.ready:
            return
        if self.last_clock is not None and device_epoch < self.last_clock:
            self.invalidate()
            self.tuner.clear()
            self.lifecycle.clear()
            self.last_stamp = None
        self.last_clock = device_epoch
        self.standby.sample(report, device_epoch, event_confirmation)
        if current == "unknown":
            self.invalidate()
            return
        if previous in ("live", "off", "other") and previous != current:
            group, transition = ("power", "sleep") if current == "off" else (
                ("power", "wake") if previous == "off" else (
                    ("source", "enter_live") if current == "live" else ("source", "leave_live")))
            event = self.lifecycle.pop(group, None)
            if event is not None and -1 <= device_epoch - event <= 15:
                self.transitions.add(transition)
            else:
                self.transitions.clear()
                self.confirmed.clear()
                self.misses += 1
        if current == "live" and stamp is not None:
            if self.last_stamp is not None and stamp != self.last_stamp:
                if stamp in self.tuner:
                    if len(self.confirmed) < 2:
                        self.confirmed.add(stamp)
                else:
                    # Conservative: independent snapshot observed a change
                    # that was absent from the event stream. Return to fallback.
                    self.confirmed.clear()
                    self.transitions.clear()
                    self.misses += 1
            self.last_stamp = stamp

    @property
    def interval(self):
        if self.mode == "off":
            return (HEALTHY_STANDBY_CHECK if self.ready and self.standby.qualified
                    else STANDBY_FALLBACK)
        # Source transitions must be corroborated before slowing active checks.
        if (self.ready and self.mode == "live" and len(self.confirmed) >= 2
                and {"leave_live", "enter_live", "sleep", "wake"} <= self.transitions):
            return HEALTHY_ACTIVE_CHECK
        return ACTIVE_FALLBACK



    def invalidate(self):
        self.standby.reset()
        self.confirmed.clear()
        self.transitions.clear()


class EventRefresh:
    """Single coalescing worker, owned by the config entry."""
    def __init__(self, *, policy, refresh, spawn, idle, sleep=asyncio.sleep):
        self.policy = policy
        self.refresh = refresh
        self.spawn = spawn
        self.idle = idle
        self.sleep = sleep
        self.task = None
        self.closed = False

    def request(self):
        if not self.closed and (self.task is None or self.task.done()):
            self.task = self.spawn(self.run())

    async def run(self):
        while self.policy.pending and not self.closed:
            await self.sleep(.2)
            await self.idle()
            if self.closed:
                return
            if self.policy.take_request():
                await self.refresh()

    def close(self):
        self.closed = True
        self.policy.pending = False
        # HA owns cancellation. Avoid interrupting an active read here.
