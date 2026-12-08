# Smart TV Manager for Amazon Fire TV

An independent Home Assistant integration for televisions with **Fire TV built in** and a digital broadcast tuner (DVB-S/S2, DVB-C or DVB-T/T2). Designed for smart TVs, not Fire TV Sticks or Cubes.

## Features

- Local TV control: power, volume, mute, Live TV and programme selection.
- Integrated Android Debug Bridge (ADB) and Wake-on-LAN.
- Backup and restore of native broadcast channel lists.
- Optional synchronization and direct channel selection with [TV Guide](https://github.com/criticallimit/HA-TV-Guide).

## Installation and quick setup

1. In HACS, add [this repository](https://github.com/criticallimit/FireTV-Channel-Manager) as a custom repository of type **Integration**, if it is not already listed.
2. Download the latest release (1.0.1 or later). Restart Home Assistant.
3. On your television, enable ADB debugging in Developer Options. Keep the TV on during setup.
4. In Home Assistant, go to **Settings → Devices & services → Add integration** and search for **Smart TV Manager for Amazon Fire TV** (older versions: Fire TV Channel Manager).
5. Enter the TV's local IPv4 address and approve the ADB authorization request on the TV if prompted.

The standalone version establishes its own authenticated local ADB connection, attempts to discover the MAC address and sends Wake-on-LAN packets directly. No separate Android Debug Bridge or Wake-on-LAN integration is required for new standalone setups. Network standby and wake support depend on the TV and network. Keep the ADB port on your trusted local network; do not expose it to the internet.

**Upgrading an existing installation:** use **Reconfigure** on the existing integration entry rather than deleting it. Confirm the TV's IP address. Disable the separate ADB integration if it conflicts with the direct connection. Keep existing integrations until power and channel control have been tested. Existing entry IDs and backups are retained.

## TV Guide

Install [HA TV Guide](https://github.com/criticallimit/HA-TV-Guide) separately if you want programme listings and channel-logo control.

1. Configure your personal channel list and order in TV Guide.
2. Open the Smart TV Manager device in Home Assistant and press **TV Guide synchronisieren** (Sync TV Guide).
3. The manager exports the native channel list, saves the original, prepares the new order, imports it and checks a fresh export on supported configurations.
4. With TV Guide 1.3.9 or later, click a channel logo to send its programme number to the TV while Live TV is open.

Only the synchronization button and TV controls are shown on the device page. Backups are retained automatically. Advanced maintenance is available in **Developer tools → Actions**: `firetv_channel_manager.restore_original`, `firetv_channel_manager.cancel_sync`, and `firetv_channel_manager.diagnose`. Synchronization and restore are explicit actions, not periodic background jobs. Existing automations using the removed maintenance buttons should use these actions instead.

## Compatibility and status

HD+ satellite export/import has been verified on a Xiaomi Fire TV television. Cable and terrestrial support is experimental and depends on compatible native export/import formats. Simultaneous multi-source import is not enabled; combined sorting is a local preview. Standalone ADB and Wake-on-LAN have automated tests but real-device compatibility is not yet fully verified. Version 1.0.1 was the first regular release under the new name.

This is an unofficial community project, not affiliated with or endorsed by Amazon. Fire TV and Amazon are trademarks of their respective owners.

## Current channel sensor

The **Aktueller TV-Sender** (current channel) and **Aktueller Programmplatz** (current programme number) sensors share one playback check. The number can be reported independently of the station name. They never use the requested programme number as evidence of actual playback. The shared coordinator checks the active broadcast playback session every 15 seconds without sending remote keys. It uses explicit current-channel metadata when available, or a recent native DVB `onChannelChanged` event with its actual display name and programme number. Older tuner log formats can use a verified channel list as a fallback. At Home Assistant startup the sensor also checks retained native tuner history for an already-playing broadcast. Older events are labeled with `evidence: retained_tuner_event` and `event_age_seconds`: they infer the most recent known selection, not an independent current-channel query. If the TV has discarded the relevant log and offers no current-channel metadata, the value remains unknown until new evidence is available. Each sensor clears its value outside Live TV or when its respective field cannot be determined. Tuner selection does not prove decoded video playback. Device compatibility is experimental; use `firetv_channel_manager.inspect_playback` for diagnostics.

Native tuner `display_number` may retain the original provider numbering after a TV Guide reorder. The programme sensor resolves it against the latest verified TV export (exact native ID or unique exact channel name). The raw number is retained as `native_display_number`; unresolved programme positions remain unknown instead of reporting the original number.

The optional **Aktuelle Sendung** sensor shows the scheduled current programme title from the locally cached TV Guide EPG, with start and end times. It updates on channel changes and programme boundaries using the existing shared playback coordinator. No additional TV polling or EPG feed download is required. If TV Guide or a unique current programme is unavailable, the sensor remains unknown. Actual broadcast timing may differ from the EPG.

The programme input reflects the verified observed programme position without dispatching a key event. After Home Assistant restarts, the last observed tuner selection can be restored only if the active tuner session ID, process and reception type still match. This inferred state is labeled `evidence: restored_same_session`; a channel change while HA was offline may be missed if its tuner log has already been overwritten. Fresh native events supersede the restored state.

Playback recovery preserves the last observed session during a busy operation or incomplete ADB sample. The playback diagnostic now includes the exact production sample, saved-session comparison and parsed result. A confirmed exit from Live TV clears the saved selection.

Device information in Home Assistant shows the manufacturer, reported product model and Fire OS software/build version when available. It is read from the television after startup or first successful connection; missing fields do not erase existing registry values. OEM/vendor/ODM retail model properties are preferred. If the device only reports its Amazon build model, documented model-family mappings are used where available (for example AFTBR92D74 is the Xiaomi TV 4K HDR (2026) family, not an individual SKU). The firmware label omits internal numeric build counters when a Fire OS version is available. Raw product and software properties remain available in the playback diagnostic. The bundled 256 × 256 brand icon is displayed by Home Assistant 2026.3 and later.

Explicit remote and tuning commands take priority over read-only playback/device queries. A control command may wait briefly for an already-running read, but never queues behind native channel import/restore. The regular 15-second Live TV sample reads the retained tuner log and filters it before transferring a bounded set of relevant messages. The playback diagnostic includes the duration of the last TV sample and last numeric tuning command.

## Resource use

While watching Live TV the shared playback sample runs every 15 seconds; outside Live TV every 30 seconds; standby/unreachable TV every 60 seconds. Standby samples omit activity, tuner and log queries. Live TV reads use the full retained-log command verified in physical-device diagnostics, returning only the last 80 matching messages. Timestamp-based and global-line-count limits were removed after device regressions. Standby and other sources do not read tuner logs. Recognition remains best-effort if the TV has already overwritten the relevant log. Verified channel data is cached by archive revision, and playback persistence uses a separate small storage file instead of rewriting the channel backup. EPG windows are cached for up to five minutes and programme transitions within that window are resolved locally. Home Assistant entity updates are suppressed when the coordinator report is unchanged. After explicit channel/power control, a serialized immediate coordinator refresh is scheduled after one second, bypassing Home Assistant's default request debounce. Up to two further reads are scheduled only if the expected change is not yet observed. Actual channel and slot changes are published before EPG and metadata lookups, clearing the old title until the new programme is available. Regular polling intervals are unchanged. The playback diagnostic exposes sample counts, full log scans, cumulative ADB duration, storage writes and EPG requests; these are instrumentation, not measured physical-TV benchmarks.

## Stability rollback (1.0.26)
The playback and control implementation is restored to the pre-stream, pre-Bridge 1.0.19 baseline. No parallel ADB connections or automatic APK provisioning are active. One guarded migration command stops only the previously installed experimental Smart TV Bridge on the first reachable awake TV; it is not uninstalled. Existing entities, channel archive and guide synchronization are unchanged. Shared polling and explicit tuning follow-up remain. Event-only updates are deferred pending physical-device diagnostics.

## 1.0.27 regression corrections
Restore the shared power-state observer and wake/source recovery based on the last confirmed inactive TV timestamp, which were lost in the rollback. No changes to the verified shell query, polling intervals, APK provisioning, or transport. Regression tests exercise actual reader recovery and switch publication.

## KISS candidate (1.0.28-beta.1)
Test-only prerelease. One shared TV snapshot, one ADB transport, no TV APK provisioning or extra event listener. The optional EPG lookup no longer blocks the coordinator; its tested worker publishes only the current channel's programme. Removed the separate recurring device metadata query from playback (existing device registry information is retained; new devices do not receive automatic firmware enrichment). The device-verified full log query, existing safety intervals, wake recovery, storage format, tuning, and channel management remain unchanged. The earlier experimental app is stopped by the existing guarded migration. No claim of physical speed improvement before device comparison; the stable 1.0.27 release remains unchanged.
