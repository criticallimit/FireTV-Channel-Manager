"""Research-only policy simulator using the unchanged beta 41 playback tracker.

A native event is a hint, not a sensor value. Only a confirmed snapshot publishes.
No runtime integration; no claim about physical lifecycle event coverage.
"""
import re
import sys
import types
import unittest
from collections import deque
from pathlib import Path

pkg = types.ModuleType("fcm_research")
pkg.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components/firetv_channel_manager")]
sys.modules[pkg.__name__] = pkg
sys.modules["homeassistant"] = types.ModuleType("homeassistant")
exc = types.ModuleType("homeassistant.exceptions")
exc.HomeAssistantError = RuntimeError
sys.modules[exc.__name__] = exc
from fcm_research.playback import PlaybackTracker, NATIVE_EVENT

ACTIVE_FALLBACK = 15
STANDBY_FALLBACK = 60
HEALTHY_ACTIVE_CHECK = 120
LIFECYCLE = re.compile(
    r"^\s*(\d{9,}(?:\.\d+)?)\s+\d+\s+\d+\s+[VDIWEF]\s+"
    r"(power_screen_state|power_screen_broadcast_done|wm_resume_activity|wm_pause_activity|"
    r"am_resume_activity|am_pause_activity)\s*:\s*(.*)$")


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
        self.misses = 0

    def stream_ready(self, device_epoch):
        self.ready = True
        self.baseline = float(device_epoch)
        self.seen.clear()
        self.tuner.clear()
        self.confirmed.clear()
        self.transitions.clear()
        self.lifecycle.clear()
        self.last_stamp = None
        self.pending = True  # reconcile after connecting, before trusting new events

    def stream_lost(self):
        self.ready = False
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

    def snapshot(self, report, stamp, device_epoch):
        previous, current = self.mode, self.report_mode(report)
        self.mode = current
        if not self.ready:
            return
        if current == "unknown":
            self.confirmed.clear()
            self.transitions.clear()
            return
        if previous in ("live", "off", "other") and previous != current:
            group, transition = ("power", "sleep") if current == "off" else (
                ("power", "wake") if previous == "off" else (
                    ("source", "enter_live") if current == "live" else ("source", "leave_live")))
            event = self.lifecycle.pop(group, None)
            if event is not None and 0 <= device_epoch - event <= 15:
                self.transitions.add(transition)
            else:
                self.transitions.clear()
                self.confirmed.clear()
                self.misses += 1
        if current == "live" and stamp is not None:
            if self.last_stamp is not None and stamp != self.last_stamp:
                if stamp in self.tuner:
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
            return STANDBY_FALLBACK
        # Source transitions must be corroborated before slowing active checks.
        if (self.ready and self.mode == "live" and len(self.confirmed) >= 2
                and {"leave_live", "enter_live", "sleep", "wake"} <= self.transitions):
            return HEALTHY_ACTIVE_CHECK
        return ACTIVE_FALLBACK


EPOCH = 1796842500
def native(t, name="arte HD", number=15):
    return (f"{EPOCH + t:.3f} 2196 2196 I tvsdk_HbbTvTisSession: onChannelChanged "
            "service_id=10302 description= locked=0 internal_provider_flag1=0 "
            "browsable=1 searchable=1 internal_provider_id=ccid://S-.1.1019.10302.65534.2 "
            "video_format=VIDEO_FORMAT_1080P type=TYPE_DVB_S2 "
            'internal_provider_data={"networkId":1} '
            "service_type=SERVICE_TYPE_AUDIO_VIDEO original_network_id=1 transport_stream_id=1019 "
            f"display_name={name} display_number={number}, quiet: 0, replaced null")


def lifecycle(t, tag, body):
    return f"{EPOCH+t:.3f} 1000 1000 I {tag}: {body}"


def sections(t, event="", power="Awake", live=True):
    return {"power": "mWakefulness=" + power,
            "activity": "mResumedActivity: com.amazon.tv.livetv/.TvChannelsPlayerActivity }" if live else "mResumedActivity: launcher/.Main",
            "tuner": "android.os.Binder@a: com.android.server.tv.TvInputManagerService$SessionState@abc\n"
                     "inputId: com.vewd.core.tis/.SatelliteHbbTvInputService\n"
                     "sessionId: abc\ncallingPid: 123\nsessionToken: android.os.Binder@a\n"
                     "mainSessionToken: android.os.Binder@a",
            "media": str(EPOCH+t) + "\n123", "tune_events": event}


class Simulation:
    def __init__(self):
        self.policy = EventPolicy()
        self.tracker = PlaybackTracker()
        self.reads = 0
        self.last_report = {}
        self.wake_since = None

    def sample(self, t, event="", power="Awake", live=True):
        self.reads += 1
        self.policy.take_request()
        self.last_report = self.tracker.update(sections(t, event, power, live),
            startup=self.reads == 1, wake_since=self.wake_since)
        if power == "Asleep":
            self.wake_since = EPOCH+t
        elif self.last_report["status"] in ("live_tv", "not_live_tv"):
            self.wake_since = None
        self.policy.snapshot(self.last_report, self.tracker.last_event, EPOCH+t)
        return self.last_report

    def train(self):
        p = self.policy
        p.stream_ready(EPOCH)
        self.sample(0, native(-1, "ZDF HD", 2))
        for t, name in [(1, "RTL HD"), (2, "VOX HD")]:
            p.event(native(t, name))
            self.sample(t, native(t, name))
        p.event(lifecycle(3, "wm_pause_activity", "com.amazon.tv.livetv"))
        self.sample(3, live=False)
        p.event(lifecycle(4, "wm_resume_activity", "com.amazon.tv.livetv"))
        p.event(native(4))
        self.sample(4, native(4))
        p.event(lifecycle(5, "power_screen_state", "0"))
        self.sample(5, power="Asleep")
        p.event(lifecycle(6, "power_screen_state", "1"))
        p.event(native(6))
        self.sample(6, native(6))


class Tests(unittest.TestCase):
    def test_idle_without_evidence_keeps_fallback_and_standby(self):
        s = Simulation()
        s.policy.stream_ready(EPOCH)
        self.assertTrue(s.policy.take_request())
        s.sample(0, native(-1))
        self.assertEqual(s.policy.interval, 15)
        s.sample(1, power="Asleep")
        self.assertEqual(s.policy.interval, 60)

    def test_coalesces_burst_and_filters_unrelated_or_old_events(self):
        s = Simulation()
        p = s.policy
        p.stream_ready(EPOCH)
        s.sample(0, native(-1))
        self.assertFalse(p.event(native(-2)))
        self.assertFalse(p.event("noise"))
        self.assertFalse(p.event(lifecycle(1,"wm_resume_activity","other.app")))
        self.assertTrue(p.event(native(1,"RTL HD")))
        self.assertFalse(p.event(native(1,"RTL HD")))
        self.assertTrue(p.event(native(2,"VOX HD")))
        self.assertTrue(p.take_request())
        self.assertFalse(p.take_request())
        # A later event during confirmation remains pending.
        self.assertTrue(p.event(native(3,"arte HD")))
        self.assertTrue(p.take_request())
        self.assertFalse(p.take_request())

    def test_slow_only_after_corroborated_lifecycle_and_sender_changes(self):
        s = Simulation()
        s.train()
        self.assertEqual(s.last_report["name"],"arte HD")
        self.assertEqual(s.policy.interval, 120)
        s.policy.event(lifecycle(7,"power_screen_state","0"))
        s.sample(7,power="Asleep")
        self.assertEqual(s.policy.interval,60)

    def test_missed_event_restores_fallback_and_stream_loss_requests_read(self):
        s = Simulation()
        s.train()
        self.assertEqual(s.policy.interval,120)
        s.sample(10,native(10,"RTL HD"))
        self.assertEqual(s.policy.interval,15)
        self.assertGreater(s.policy.misses,0)
        s.policy.stream_lost()
        self.assertTrue(s.policy.take_request())
        self.assertEqual(s.policy.interval,15)

    def test_virtual_hour_ten_changes_and_quiet_period(self):
        s = Simulation()
        s.train()
        start_reads = s.reads
        deadline = 6 + s.policy.interval
        changes = {100+300*i for i in range(10)}
        event_reads = 0
        for t in range(7,3607):
            if t in changes:
                name = "RTL HD" if event_reads % 2 == 0 else "VOX HD"
                self.assertTrue(s.policy.event(native(t,name)))
                self.assertTrue(s.policy.take_request())
                self.assertEqual(s.sample(t,native(t,name))["name"],name)
                event_reads += 1
                deadline = t + s.policy.interval
            elif t >= deadline:
                s.sample(t)
                deadline = t + s.policy.interval
        count = s.reads-start_reads
        self.assertEqual(event_reads,10)
        self.assertEqual(s.policy.interval,120)
        self.assertLessEqual(count,40)
        print(f"Virtual live-TV hour: {count} snapshots (10 event-triggered), baseline 240; no physical-TV claim")


if __name__ == "__main__":
    unittest.main(verbosity=2)
