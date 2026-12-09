# Verified baseline and development rules

## Device-verified reference: 1.2.1-beta.31 (2026-12-09)

Immutable reference: tag `v1.2.1-beta.31`, commit `7c134a31feb89d15e7b6ff1f3316e610984aa6eb`.
The user reported the following 19 checks successful on the Xiaomi Fire TV:
1. Normal power toggle presentation.
2. Correct off display.
3. Power on through integration.
4. Switch changes to on.
5. Current station detected.
6. Current programme number detected.
7. Current EPG title detected.
8. Power off through integration.
9. Switch changes to off.
10. HTTPS volume up.
11. HTTPS volume down.
12. HTTPS mute.
13. Programme up.
14. Programme down.
15. Tune by TV Guide logo.
16. Green active-station frame.
17. Physical remote station change detected.
18. Tune from Fire TV home screen.
19. EPG title updates at programme change.

These are user-reported device tests, not automated hardware tests. Sender list backup/restore and measured traffic were not part of this test series. Do not equate the CI result with device verification.

## Non-negotiable development rules

- Continue on the single active branch `candidate/1.2.1-beta.24`; do not create new branches for changes. Preserve historical refs as references only.
- Keep stable release 1.2.0 and at most two published beta releases visible in HACS. Preserve Git tags when removing older release entries. Release notes: Small bugfixes.
- Start from the last verified baseline, compare relevant older versions, consult primary documentation, prove the cause before altering behavior, and run all regression tests before publication. Report actual device evidence separately from fixtures and assumptions.
- Do not modify the separate HA-TV-Guide project for changes to this integration.
- Preserve standalone WOL using the same wakeonlan library as HA, UDP port 9 to the configured TV IP (unicast, not subnet broadcast). Manual MAC override remains separate from device identity.
- Volume +/− and mute are HTTPS-only, including rejection and missing pairing; no ADB read or fallback for those requests.
- Preserve current native channel selection, automatic Live TV launch, power switch presentation, and sender-list safety.
- On this particular TV the user found ADB debugging had become disabled after a mains power interruption. Verify the device setting before changing the ADB implementation for connection-refused errors.

## Traffic analysis of beta.31

- sensor.py: a single DataUpdateCoordinator with interval 15 seconds shares a read among the three sensors. No separate periodic power poll.
- playback.py CURRENT_COMMAND reads power, activity, tuner session, clock/PID and filters the latest 3000 log entries on-device, returning up to 80 matching lines. STARTUP_COMMAND scans retained log history on startup or recovery. Actual on-wire byte count is not measured.
- At a nominal uninterrupted 15-second cadence: 240 snapshot attempts/hour, 5760/day. Real timing depends on command duration, listener state, and lock contention.
- programme.py: the EPG cache normally expires after 60 seconds, and at the known programme end. It calls a HA-local TV Guide service, not an additional ADB command. Any upstream network activity by TV Guide is not established by this analysis.
- Previous event experiments are preserved at commits 8601dc7649bf24f8aec83e135113de5ee020b91e, bbb47c3a233cac542edcf7acb898c88bbb5f996a, f33d13f3e7fa15deaa65c84838bab230123a4e1b and f53a5fa8acef72695c03fa7c925b2459c08b7154. The experimental bridge/stream was removed at 238763e611f78b7c51195c3e1f72715b7fdbfe2b. Do not blindly restore those changes. The previous evidence logic required corroborated tuner and lifecycle transitions before disabling polling. The final bridge-only streaming implementation did not use a competing second ADB transport.
- Android supports filtered logcat streams but vendor logging coverage and stable shared-transport operation are not established for this device by documentation alone. HA supports push through its coordinator.

## Ordered next work

1. Establish measurements without changing the existing behavior: count snapshot calls, commands, response bytes (not equivalent to TCP wire bytes), failures, duration, and EPG requests; measure wake, remote channel changes and quiet periods. No persistent new poll or second ADB connection for diagnostics. No credentials in diagnostics.
2. Isolate HA-local EPG scheduling from TV reads. Use known programme end, channel changes and bounded missing-data recovery. Guard stale results, clock changes, unload and concurrent updates; compare against verified beta.31.
3. Trigger bounded follow-up after explicit channel control and wake, stop upon observed confirmation; retain regular fallback until real physical remote and lifecycle events are proven.
4. Investigate event detection without a second permanent ADB connection or new TV APK. Verify command concurrency, filtered events, reconnect, remote sender changes, sleep/wake, and leave/enter Live TV. Keep fallback when coverage or connectivity is uncertain.
5. Compare measured traffic and latency against baseline; repeat all 19 device tests and separately verify backup/restore before stable release.

References: https://developer.android.com/tools/logcat ; https://contributors.home-assistant.io/core/integrations/fetching-data/ ; https://adb-shell.readthedocs.io/en/stable/adb_shell.adb_device_async.html

This document records a development plan, not completed optimization. No runtime source or release changes are made by this documentation commit.

## Beta 34–37: measured tuner and standby work (2026-12-09)

- Beta 34 user confirmed all physical remote sender changes are detected; latency remains too high. Native epoch-filter diagnostic matched 3/3 real events, 576 ms versus 4848 ms full history; global last-3000 query matched only 1/3. Keep the verified incremental cursor, overlap and recovery.
- Beta 35 shared ADB stream: 2/2 physical sender events; 2860 ms concurrent read while changing; idle 12497 ms concurrent read and 106 payload bytes/20s. Do not enable this stream in production. Beta 36 heartbeat remains opt-in only, not a runtime solution.
- Beta 37: 60-second standby fallback, 15-second active polling, power-only when asleep/dozing, activity check when awake, tuner/log only in Live TV. Immediate refresh after explicit confirmed power control, outside operation lock. Remote wake can take up to one standby interval plus query time; no external wake source has been established. Device verification still required. EPG scheduling unchanged.

- Beta 38 supersedes the initially published beta 37 before device testing: standby samples also record the device timestamp locally, and a native event older than 30 seconds can be accepted after wake only if it follows the last confirmed standby boundary. Reject pre-standby events. No extra ADB request. User should test beta 38, not beta 37.

- Beta 38 device traffic sample: 391.7 seconds, 10 successful ADB samples, 6 confirmed standby, 60s current interval, 1 EPG request. Wake via remote and HA still require device verification.
- Beta 39: independent HA-local EPG one-shot scheduling at programme end, on station changes and 60-second missing-data retries. No EPG calls in standby; no ADB invocation from timer. Cancellation, key/generation checks and wall-clock validation protect channel transitions and unload. Current channel and slot publication no longer await EPG. Device test required.

- Beta 40: bounded read-only confirmation after successful explicit numeric/logo/channel/live-TV commands. Stop after observed target, newer command or four attempts / 8-second start deadline. No repeated key dispatch; one worker, no cancelling in-flight ADB read on rapid commands; audio remains HTTPS-only. Regular intervals unchanged. Physical remote and standby wake require separate evidence. Beta 39 release CI successful; EPG device verification still outstanding.

- Beta 40 physical traffic report: three follow-up requests, six follow-up refresh attempts, all three confirmed, none expired. Three ADB failures before shell invocation; exact cause not established. One raw dumpsys power response was 161288 of 170164 total response bytes. Beta 41 filters the direct power query on the device, retaining prior parser and legacy behavior; records exception class counts by connection/shell stage with no raw messages. No change to connection policy, controls, polling, or EPG. Device test required.

## Research gate after beta 41 (2026-12-09)

User explicitly rejected further diagnostic-only beta churn. Keep the published runtime unchanged while testing architectural alternatives independently. No release trigger for research commits. Use actual implementation tests and documented protocol behavior before a release; bundle meaningful changes; reserve physical-device checks for behavior that simulation cannot establish.

- AOSP ADB internals documents logical stream multiplexing over one transport: https://android.googlesource.com/platform/packages/modules/adb/+/refs/heads/main/docs/dev/internals.md . adb_shell 0.4.4 serializes send and blocking packet read behind the same transport lock. The measured 12.497s idle command delay is unacceptable. A heartbeat is not a production solution.
- HA's official Fire TV integration uses polling (https://www.home-assistant.io/integrations/fire_tv/). Android TV Remote lacks Fire TV support (https://www.home-assistant.io/integrations/androidtv_remote/). An external ADB server is a legitimate reference implementation, but not the standalone HACS deployment goal. DIAL does not establish real screen power.
- Standalone research harness `experiments/adb_mux_lab.py` implements only the already-connected classic ADB packet layer with a single reader, separate serialized writes, stream routing and acknowledgement. Local loopback tests passed 4/4: idle listener plus command (1.68 ms on this run, not TV latency); 100 overlapping command responses and a fragmented event; disconnect releases pending consumers; invalid checksum rejected. No heartbeat or extra TCP connection. This is a feasibility demonstration, not a production client. No authentication, TLS, feature negotiation, complete cancellation/backpressure or real TV lifecycle verification.
- Next release gate: preserve proven wake/authentication/commands and mapping; isolate multiplexing, test bounded queues, open/close, cancellation, timeout, protocol negotiation, reconnect and fallback; verify real native tuner events and independent power/app transitions before suppressing periodic queries. Retain the slow standby fallback if the TV cannot deliver events while asleep. AOSP documents power_screen_state / power_screen_broadcast_done in EventLogTags.logtags, but the actual vendor's wake coverage is not established. Do not present simulated results as hardware tests.

## Non-ADB feasibility review (2026-12-09)

User explicitly excludes HbbTV activation or dependence on HbbTV applications. Do not pursue it. The VEWD tuner log tag alone is not evidence that interactive HbbTV must be enabled; verify the existing DVB observation works with HbbTV disabled before claiming that independence. No additional TV app, external ADB server, or new hardware as a prerequisite. Do not publish diagnostic-only betas.

- User's DNS-SD result identified Matter Commissioner `_matterd._udp.local` for this TV, DT=35, CP=1, port 5550. Discovery proves casting availability, not accessible OnOff/Channel clusters. Amazon's casting cluster documentation does not list Channel; no demonstrated incremental gain to justify SDK/commissioning/certification work. Deferred.
- Native paired HTTPS: compare https://github.com/LibreControl/fire-tv , https://github.com/SLC-Josh/FireTVRest and https://github.com/hms-homelab/hms-firetv . Documented status is OS/platform/Turnstile version; powerSupport/volumeSupport are capabilities, not live power. No demonstrated DVB channel read/push. Keep verified sleep/audio; do not replace working numeric controls solely on speculative actions.
- WhisperLink Lightning callback documented by https://github.com/qcornell/firetv-lightning/blob/main/docs/PROTOCOL.md includes keyboard, volume, heartbeat and session events, no documented power/channel events. Deferred.
- Amazon DIAL https://developer.amazon.com/docs/fire-tv/dial-integration : application lifecycle and wake capability, not actual screen state. HA already listens to SSDP advertisements https://www.home-assistant.io/integrations/ssdp/ . Passive matching-device announcements can be considered a hint for an immediate confirmation only if real physical wake correlation is measured. Do not treat presence/WAKEUP/SSDP as on/off. Retain fallback and avoid duplicate discovery traffic. No evidence yet that the device announces on physical wake.
- Official Xiaomi TV integration is MIUI-only (https://www.home-assistant.io/integrations/xiaomi_tv/); no documented Fire OS compatibility. Alexa skill state reporting is not an API to subscribe to arbitrary Fire TV endpoints. No demonstrated local DVB benefit.
- Preserve beta 41 runtime until a complete improvement is justified. Favor a verified hybrid: HTTPS/WOL for proven controls, local EPG, minimal standby fallback, validated external wake hint if available, and independent event transport only where necessary for DVB. Do not change HA-TV-Guide. No claim of complete device verification.

## Research: passive discovery and transport alternatives

Home Assistant's SSDP registration replays cached devices as ALIVE and maps both discovery and advertisement sources to callbacks. Amazon's DIAL WAKEUP header means magic-packet capability, not a confirmed screen power transition. Do not derive power or trigger unbounded refreshes from these callbacks. No demonstrated physical-wake correlation; keep standby fallback. References: https://contributors.home-assistant.io/core/integrations/network-discovery/ ; https://github.com/home-assistant/core/blob/dev/homeassistant/components/ssdp/scanner.py ; https://developer.amazon.com/docs/fire-tv/dial-integration .

Research-only `experiments/adb_library_concurrency.py` compares stock adb-shell 0.4.4 with a minimal independent write lock using the actual library and a local fake TCP device. This is a falsifiable alternative to replacing the entire protocol. The dedicated workflow does not trigger a HACS release. Test outcome must be checked; simulated transport tests cannot prove actual wake or tuner coverage. Do not apply a private-library patch in production without lifecycle, authentication, cancellation, recovery and device verification.

- Research run 48395536570 passed all six checks (four packet lab, two actual adb-shell 0.4.4 tests). The split write path unblocks ten actual library commands while the event read waits. This is not sufficient for release: infinite idle reads, EOF, signed authentication, cancellation, and reconnect still need validation. Added explicit lifecycle tests using production-format RSA credentials and a fake peer with signature verification, EOF-aware read, timeout and sequential reconnect. Keep all changes outside custom_components; no HACS release.

- Research run 48396061548 passed eight tests, including signature-verified RSA authentication, idle stream, EOF/disconnect, sequential reconnect and bounded missing-response cancellation. These are local fake-peer tests, not device tests. Next research harness `experiments/event_policy_lab.py` uses the real beta 41 PlaybackTracker and virtual time to test event coalescing, corroboration before slowing active polling, immediate fallback when evidence is lost, and one hour of live-TV traffic. Standby remains 60 seconds even if the simulator observes power events: actual firmware coverage is not established. No runtime change or release.

- Research run 48396547488 passed 13 tests; the virtual hour with ten changes after corroboration used 34 rather than 240 snapshots (85.8% fewer nominal snapshots). This is a simulated count, not measured network bytes or hardware behavior. Added end-to-end research with actual adb-shell TCP, simulated device output, production PlaybackReader and verified CSV slots, checking event-to-slot, commands concurrent with listening, events during a read, lifecycle and missing-event fallback. No runtime changes or HACS release. Test outcome pending.

- Research run 48397027242 passed all 17 tests including real library TCP, event-to-slot, pending event during confirmation, missing-event fallback. Candidate runtime wiring is now staged without a release trigger/version bump. It uses the tested split-write adapter and policy, keeps 60s standby, 15s fallback, and enables 120s active safety checks only after real matching events and four lifecycle transitions. A failed stream is not reused; automatic recovery falls back to stock ADB during cooldown. Actual integration lifecycle and device behavior remain unverified. No new release until candidate tests pass.

- Candidate lifecycle audit: bounded stream startup, idempotent failure notification, no failure callback during unload, no replay of failed controls, stock transport after failure and single-connection upgrade after cooldown while awake. Clock reversal invalidates event evidence; a busy read retains pending work. Added runtime DirectADB/NativeEventStream tests with actual pinned library and simulated TCP TV; test results pending. No version bump/release trigger.

- Runtime test run 48398891352 found a test-peer defect: after reconnect the fixture reused the previous connection's stream IDs, so the first control with the same IDs never received CLSE. Reset IDs per TCP connection (not a production retry). Added runtime tests for peer disconnect and cancellation during an already-dispatched key, requiring one dispatch, stream teardown, and stock fallback. Also serialize event connection upgrade with the manager's operation lock to protect multi-step controls. No release yet.

- Release gate for beta 42: candidate 9ab93a44d45b52fcb49511c44965c14346b13255, research workflow 48399394996 completed successfully (23 research/runtime and 121 existing unit tests; additional power, USB and HTTPS checks). Release workflow repeats the event suites as well as previous marketplace checks. No physical device validation implied. Keep beta 41 as rollback and retain tags. Standby still uses a 60-second minimum status fallback; the 120-second active interval requires corroborated tuner and lifecycle events. No HbbTV activation, second ADB socket, heartbeat, or added dependencies.

- After beta 42 the user explicitly requires autonomous verification rather than repeated manual beta tests. Do not request further routine device measurements. Added an independent HA Core 2026.12.0 CI job using the published beta's actual coordinator and transport against a local simulated TV; test entry-owned callbacks, real coordinator updates, local EPG, standby startup/wake, disconnect fallback and unload. No production changes or release trigger. The actual television cannot be accessed from this chat; distinguish simulated device behavior from physical hardware evidence.

- Real HA Core 2026.12.0 test run 48402783182: existing 144 tests passed; the three Core scenarios failed waiting for event readiness. Root cause in source: ConfigEntry.async_create_background_task defaults to eager_start=True, while _ensure_events scheduled attachment before publishing the new playback_report that attachment checks. Move scheduling after _publish_position; preserve fallback and all existing control paths. Add Core-level lifecycle evidence gating and missed-event fallback test. No release trigger; results pending.

- Core gate run 48403182204 passed all four real HA Core 2026.12.0 scenarios and all 144 existing tests after the eager attachment ordering fix. Future marketplace package jobs now depend on successful real Core tests; no release trigger. Additional real-timer tests exercise a scheduled standby fallback (accelerated test interval only) and automatic EPG boundary with no TV snapshots. The device remains simulated and physical event coverage cannot be independently established from this chat. User is not asked for manual tests.

- Core run 48403784562 passed all six real Core scenarios plus 144 existing tests. The candidate's only runtime behavioral change since beta 42 is the verified eager event attachment ordering fix in sensor.py. Beta 43 release trigger is justified by that concrete fix, not by a diagnostic experiment. The release gate now builds the HACS ZIP before Core tests, imports the actual extracted integration modules, uploads the exact tested ZIP with a SHA-256 checksum, and publishes it only after all additional marketplace checks succeed. No manual user testing requested; actual Xiaomi event coverage remains unverified. Keep beta 42 as rollback, stable 1.2.0 untouched.

- User explicitly requested promoting beta 43 to the stable 1.2.1 release and removing all beta releases after successful publication. Both beta 43 workflows 48404238428 and 48404238459 completed successfully. Stable promotion changes only manifest version, release workflow, trigger and documentation; no behavioral runtime changes. Fast-forward main (verified ancestor) with no new branch. After exact tested ZIP is published and downloaded back byte-identically as latest stable, remove every published beta release, retaining source tags and stable 1.2.0. No user tests required. Actual physical-TV event coverage remains unverified.

- Stable v1.2.1 was published successfully (workflow 48404770934); all beta releases were removed. Code cleanup is staged on the existing candidate branch from the stable commit. Retire only the superseded interactive tuner-log and stream/heartbeat experiments, remove their service registration/schema and four obsolete diagnostic-only tests, and remove the abandoned diagnostic APK project and workflow. Preserve passive traffic counters, playback/channel inventory diagnostics, USB/restore/tuning and all existing runtime behavior. Add a real HA service registry and unload contract against the extracted package; 140 existing unit/runtime checks plus seven Core tests expected (150 previous minus four retired plus one new). Routine candidate pushes cannot trigger packaging; explicit workflow_dispatch remains for a future beta. No release triggered and stable main unchanged.

- Cleanup stage one passed workflow 48406199297: 140 existing checks and 7 real Core tests, including the service registry contract on the extracted ZIP. Stage two removes the unused HTTPS status/properties inspector and its response-only redaction helper, which had no runtime callers; restrict the request allowlist to existing POST pairing and control routes. Preserve PIN validation, TLS pinning, response limits, error sanitization and existing command behavior. Add explicit negative tests for retired GET routes. Run a non-blocking static lint audit of unused imports/locals and undefined names to identify further safe cleanup, not automatic rewrites. Stable v1.2.1 remains untouched; no release trigger.

- User reported a real `TcpTimeoutException` during sender-list maintenance on stable 1.2.1 (2026-12-09). The exact command/stage is not available in the screenshot. Source audit found the operation lock excludes snapshots but leaves the native event stream connected during long multi-command maintenance, a previously untested combination. Isolate synchronization and restore on the original sequential transport: close the event connection before the first command, prohibit event upgrade throughout, reset event evidence without counting an intentional stop as a failure, and request a fresh snapshot after releasing the operation lock even after failure. No new timeout values, no replay of uncertain import commands. Add real Core/TCP scenarios for success, restore, failure and automatic resumption. This mitigates an identified risk; the physical timeout cause is not yet proven. Do not publish until tests pass.

- Run 48407999528: all 149 tests passed, including maintenance isolation and recovery. The real-Core disconnect test revealed a 35-second blocked event-loop warning on the sequential adb-shell 0.4.4 path; the upstream TCP reader returns b'' on EOF and the library's packet reader loops until its deadline. Use the already-tested EOFTransport with the stock sequential IO manager and the unchanged five-second default transport timeout. Assert real disconnect returns ConnectionError within two seconds; add actual five-second TcpTimeoutException with a silent TCP peer during maintenance, confirm one dispatch and automatic event resumption. No timeout increases or command replay. The real device's original timeout cause remains unconfirmed. Remove the two lint-proven unused imports, make selected static checks blocking in research CI. No release yet.

- Release candidate f9cf44c97c1102f486083a7e80a663607d2a9cd2 passed workflow 48408491824: all 140 unit/runtime checks plus 10 real-Core scenarios on the extracted ZIP, including actual adb-shell TcpTimeoutException, EOF recovery, transfer/restore isolation, single dispatch and event resumption. Static F401/F841/F821 checks passed. Promote as regular 1.2.2 with no runtime changes beyond manifest version; add the same blocking static check to the release pipeline. Keep stable 1.2.1 and 1.2.0 as rollback, no beta. Physical-TV timeout cause and real-device fix not independently confirmed.

- Standby optimization candidate (not released): AOSP event log tag definitions identify the first field of power_screen_state / power_screen_broadcast_done as the on/off direction (https://android.googlesource.com/platform/frameworks/base/+/android17-release/services/core/java/com/android/server/EventLogTags.logtags). Require two distinct sleep/wake cycles with matching, fresh direction, independently confirmed by event-triggered snapshots on the same connection. Explicit HA power operations, unknown state, stale/mismatched/missed events, maintenance, clock reversal or connection loss revoke evidence. Only a further confirmed sleep may use 120-second standby checks instead of 60; known loss while slow forces an immediate reconciliation then 60-second fallback. Silent missed wake could take up to 120 seconds plus query latency, so this is a trade-off, not proof of unchanged worst-case latency; physical firmware event coverage remains unverified. No new dependency/TV app/heartbeat; stable 1.2.2 unchanged. Add virtual-hour and real-Core tests before any release decision.

- Standby candidate run 48411233634 passed 154 checks (including 11 HA Core tests), virtual quiet standby 30 vs 60 snapshots/h. Follow-up: attribute confirmation to the actual asyncio task (not a shared flag while a coordinator refresh is queued), revoke power evidence before dispatching explicit switch/WOL commands, and exercise a silently missing wake with actual HA scheduled timer at accelerated test intervals. Retain the 120-second upper standby safety interval only on qualified stream. No release trigger; physical coverage remains unverified.

- Run 48411791388 passed all 156 automated checks, including actual HA scheduler detecting a silently missed wake, task-local event attribution and explicit power control invalidation. The current standby probe already executes only power state and clock; further payload reduction is minor compared with increasing interval. Add three-day virtual standby soak with missed wake and reconnect/requalification to quantify checks and worst-case latency; do not promote the candidate automatically. Stable 1.2.2 remains unchanged; a two-minute maximum standby recovery remains a trade-off, not proof of improved physical-TV behavior.
