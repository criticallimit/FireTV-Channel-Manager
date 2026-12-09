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

from fcm_research.event_policy import EventPolicy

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

    def sample(self, t, event="", power="Awake", live=True, *, event_confirmation=False):
        self.reads += 1
        self.policy.take_request()
        self.last_report = self.tracker.update(sections(t, event, power, live),
            startup=self.reads == 1, wake_since=self.wake_since)
        if power == "Asleep":
            self.wake_since = EPOCH+t
        elif self.last_report["status"] in ("live_tv", "not_live_tv"):
            self.wake_since = None
        self.policy.snapshot(self.last_report, self.tracker.last_event, EPOCH+t,
                             event_confirmation=event_confirmation)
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



class StandbyTests(unittest.TestCase):
    def train(self, s):
        p = s.policy
        p.stream_ready(EPOCH)
        s.sample(0,native(-1))
        for t in (1,3):
            p.event(lifecycle(t,"power_screen_state","[0,1,0,0]"))
            s.sample(t,power="Asleep",event_confirmation=True)
            self.assertEqual(p.interval,60)
            p.event(lifecycle(t+1,"power_screen_broadcast_done","[1,10,1]"))
            s.sample(t+1,native(t+1),event_confirmation=True)
        self.assertEqual(p.standby.cycles,2)
        p.event(lifecycle(5,"power_screen_state","[0,1,0,0]"))
        s.sample(5,power="Asleep",event_confirmation=True)
        self.assertEqual(p.interval,120)

    def test_virtual_standby_hour_reduces_checks_and_detects_wake(self):
        s = Simulation()
        self.train(s)
        initial = s.reads
        for t in range(125,3606,120):
            s.sample(t,power="Asleep")
        self.assertEqual(s.reads-initial,30)
        s.policy.event(lifecycle(3607,"power_screen_state","[1,1,0,0]"))
        self.assertEqual(s.sample(3607,native(3607),event_confirmation=True)["status"],"live_tv")
        print("Virtual quiet standby hour: 30 vs 60 scheduled snapshots; conditional, not physical measurement")

    def test_unmatched_wake_and_disconnect_revoke_standby_proof(self):
        for loss in (False,True):
            s = Simulation()
            self.train(s)
            if loss:
                s.policy.stream_lost()
                self.assertEqual(s.policy.interval,60)
            else:
                s.sample(20,native(20))  # wake detected by fallback, no event
                self.assertEqual(s.policy.standby.cycles,0)
                s.sample(21,power="Asleep")
                self.assertEqual(s.policy.interval,60)

    def test_explicit_control_wrong_direction_and_stale_hints_do_not_qualify(self):
        for bad in ("explicit","wrong","stale","poll"):
            s = Simulation()
            p = s.policy
            p.stream_ready(EPOCH)
            s.sample(0,native(-1))
            for t in (1,10,20):
                p.event(lifecycle(t,"power_screen_state","[0,1,0,0]"))
                s.sample(t,power="Asleep",event_confirmation=True)
                if bad == "explicit":
                    p.standby.explicit_control()
                p.event(lifecycle(t+1,"power_screen_state","[0,1,0,0]" if bad=="wrong" else "[1,1,0,0]"))
                at = t+8 if bad=="stale" else t+1
                s.sample(at,native(at),event_confirmation=bad!="poll")
                self.assertEqual(p.standby.cycles,0)
            s.sample(40,power="Asleep")
            self.assertEqual(p.interval,60)


class StandbySoakTests(unittest.TestCase):
    def test_virtual_three_days_with_missed_wake_and_requalification(self):
        # Exercise the production policy for three consecutive eight-hour
        # standby periods. No sleeps, no physical-TV traffic measurement.
        # Deliberately omit the wake hint on day two and restart the listener
        # on day three. Never credit a poll-discovered wake as event evidence.
        s = Simulation()
        p = s.policy
        p.stream_ready(EPOCH)
        s.sample(0,native(-1))

        def transition(t, off, *, delivered=True):
            if delivered:
                p.event(lifecycle(t,"power_screen_state",
                                  "[0,1,0,0]" if off else "[1,1,0,0]"))
            return s.sample(t,"" if off else native(t),
                            power="Asleep" if off else "Awake",
                            event_confirmation=delivered)

        def train(t):
            for start in (t,t+2):
                transition(start,True)
                self.assertEqual(p.interval,60)
                transition(start+1,False)
            self.assertEqual(p.standby.cycles,2)

        train(1)
        counts = []
        for day in range(3):
            start = 10 + day*86400
            if day == 2:
                p.stream_lost()
                p.stream_ready(EPOCH+start-10)
                s.sample(start-10,native(start-10))
                self.assertEqual(p.standby.cycles,0)
                train(start-8)
            transition(start,True)
            self.assertEqual(p.interval,120)
            initial = s.reads
            deadline = start+p.interval
            duration = 8*3600
            # Quiet scheduled checks, no events or extra commands.
            while deadline <= start+duration:
                s.sample(deadline,power="Asleep")
                self.assertEqual(p.interval,120)
                deadline += p.interval
            counts.append(s.reads-initial)
            if day == 1:
                # A wake immediately after the final poll is deliberately
                # not delivered. The next bounded safety sample finds it.
                wake_time = start+duration+1
                self.assertGreater(deadline,wake_time)
                self.assertLessEqual(deadline-wake_time,120)
                report = s.sample(deadline,native(wake_time))
                self.assertEqual(report["status"],"live_tv")
                self.assertEqual(p.standby.cycles,0)
                transition(deadline+1,True)
                self.assertEqual(p.interval,60)
                transition(deadline+2,False)
            else:
                report = transition(start+duration+1,False)
                self.assertEqual(report["status"],"live_tv")
        self.assertEqual(counts,[240,240,240])
        print("Virtual three-day soak: 720 qualified standby checks vs 1440 at 60s; missed wake bounded by 120s; restart requalification verified")



if __name__ == "__main__":
    unittest.main(verbosity=2)
