# Recovery reference: preserve confirmed behavior before optimizing

All times below are UTC, 2026-12-08. The observations are from physical-device reports in the development conversation, not from CI.

| Time | Actual observation | What it establishes |
|---|---|---|
| 09:24–09:27 | Native import reported 1049 channels; fresh export had identical DVB inventory and zero order deviations. | Sender-list management works. Do not change this path. |
| 13:45 | Direct numeric tuning to programme 12 worked. | Preserve native numeric tuning. |
| 14:45 | Direct ADB numeric command was noticeably faster than TV Guide tuning, which had taken around 10 seconds. | Latency before/around dispatch must be considered separately from sensor display. |
| 17:44 | Actual tuner diagnostic identified ZDF HD, position 2, DVB-S2, active playback and native onChannelChanged. | This log format is a device-supported source. |
| 18:06 | User confirmed frame and sensor changed with the programme, but restart initially showed an unknown sender; 1.0.7 was not yet tested. | 1.0.6 is a confirmed partial reference, not a fully validated release. |
| 18:13 | VOX HD is actually at reordered position 8. | Native display number cannot substitute for verified reordered slot. |
| 18:32 | User reported missing guide frame and no programme-change recognition after latest update. | Earlier regression already existed before the later resource optimization series. |
| 19:25 | User reported TV Guide and entity tuning both worked again but were very slow. | Speed regression predates APK and parallel event stream. |

## Source references

- [1.0.6](https://github.com/criticallimit/FireTV-Channel-Manager/tree/3fb68064ce758b00fe42590912e9242cd35fd800): closest confirmed reference for channel-change display; missing later functions and restart reliability not proven.
- [1.0.12](https://github.com/criticallimit/FireTV-Channel-Manager/tree/a2b6b58e1714da2049f559a954ebe2fa58a1d252): later recovery comparison reference including channel, reordered number and EPG, before optional device metadata and adaptive resource work. NOT asserted to be fully working on physical TV.
- [1.0.14](https://github.com/criticallimit/FireTV-Channel-Manager/tree/8ff10e8e574855db4e7ff28d5c956c4f2c0e3191): additional device-property commands in coordinator, retry if metadata incomplete. Correlates with later user report; causation not established.
- [1.0.27](https://github.com/criticallimit/FireTV-Channel-Manager/tree/2c0a59b38c22fbe5fd50bad3aa49762181db7696): current production release. Full native log history is queried on each live snapshot, not only startup; control and read operations share the command gate; EPG still awaited inside coordinator. The previous bounded log query cannot be assumed safe (reported missing channel detection led to restoring full history).

## Acceptance before any production change

1. Preserve all verified channel rows/order and native numeric tuning. No modification to imports, backups or guide mapping.
2. Keep one ADB connection, one shared status read, no TV APK, no new periodic timers.
3. Test physical remote and TV Guide changes, reordered programme number, EPG, power state, HA restart while TV already plays, and TV sleep/wake. Record actual observed output and latency, not just the requested channel.
4. Distinguish key dispatch latency, tuner selection latency, display update latency, and optional EPG latency. Compare the same device under the same conditions.
5. Do not automatically publish any historical reference or experimental candidate. Current main and HACS release remain unchanged until comparison is supported by device evidence.

This branch intentionally contains the historical 1.0.12 implementation with this documentation only; there are no runtime code modifications. Neither the older reference nor the current release is asserted to be completely validated on the physical TV.
