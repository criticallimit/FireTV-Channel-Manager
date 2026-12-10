# Smart TV Manager for Amazon Fire TV

Independent Home Assistant integration for televisions with Fire TV built in and a native digital broadcast tuner. Not intended for Fire TV Sticks or Cubes.

## Features

- Local power, volume, mute, Live TV and programme selection.
- Integrated authenticated ADB, Wake-on-LAN and optional paired HTTPS volume/mute control.
- Automatic TV Guide synchronization on verified HD+ configurations.
- Current channel, programme number and locally cached EPG.

## Installation

1. Add this repository to HACS as a custom Integration and install version 1.5.
2. Restart Home Assistant.
3. Enable ADB debugging on the TV and keep it switched on during setup.
4. Add Smart TV Manager for Amazon Fire TV in Settings → Devices & services, enter the local IPv4 address and approve ADB authorization if prompted.

Existing installations retain their configuration entry and verified channel mapping. Do not expose ADB to the internet.

## TV Guide

Install [HA TV Guide](https://github.com/criticallimit/HA-TV-Guide) and configure your personal channel order. With the TV on, press **TV Guide synchronisieren** on the Smart TV Manager device page.

The manager checks and prepares the virtual USB, exports the current native channel list, stages and imports the new order, checks a fresh export and stores the verified channel mapping. Temporary CSV data are held in memory; files created during a successful operation are removed only if their checksums still match. No new persistent original-list backups are created. A single native Home Assistant notification reports the result.

An existing private virtual disk is never formatted without explicit UUID-bound confirmation and acceptance of data loss through the USB provisioning action. Other unverified reception configurations are rejected before import. Native HD+ satellite import has been verified on Xiaomi Fire TV; cable, terrestrial and multi-source import are not supported by this simplified workflow.

Existing verified channel data are migrated automatically; old archives are left untouched. Direct channel selection from TV Guide remains available.

## Optional troubleshooting

Developer tools → Actions: `firetv_channel_manager.inspect_traffic` (passive counters), `inspect_playback`, `inspect_channel_overview`, `operation_status`, `cancel_sync`, `usb_status` and `usb_create` (explicit provisioning). No sidebar or separate USB file management interface is needed.

## Current channel sensor

The **Aktueller TV-Sender** (current channel) and **Aktueller Programmplatz** (current programme number) sensors share one playback check. The number can be reported independently of the station name. They never use the requested programme number as evidence of actual playback. The shared coordinator uses native event hints to trigger a confirmed playback refresh. Its fallback interval is 15 seconds while active and 60 seconds in confirmed standby; only after corroborated tuner and lifecycle events does the live-TV safety interval increase to 120 seconds. Event failure restores the fallback. There is one authenticated ADB connection, no heartbeat and no HbbTV activation requirement in the integration. It uses explicit current-channel metadata when available, or a recent native DVB `onChannelChanged` event with its actual display name and programme number. Older tuner log formats can use a verified channel list as a fallback. At Home Assistant startup the sensor also checks retained native tuner history for an already-playing broadcast. Older events are labeled with `evidence: retained_tuner_event` and `event_age_seconds`: they infer the most recent known selection, not an independent current-channel query. If the TV has discarded the relevant log and offers no current-channel metadata, the value remains unknown until new evidence is available. Each sensor clears its value outside Live TV or when its respective field cannot be determined. Tuner selection does not prove decoded video playback. Device compatibility is experimental; use `firetv_channel_manager.inspect_playback` for diagnostics.

Native tuner `display_number` may retain the original provider numbering after a TV Guide reorder. The programme sensor resolves it against the latest verified TV export (exact native ID or unique exact channel name). The raw number is retained as `native_display_number`; unresolved programme positions remain unknown instead of reporting the original number.

The optional **Aktuelle Sendung** sensor shows the scheduled current programme title from the locally cached TV Guide EPG, with start and end times. It updates on channel changes and programme boundaries using a Home Assistant-local one-shot schedule. No additional TV polling or EPG feed download is required. If TV Guide or a unique current programme is unavailable, the sensor remains unknown. Actual broadcast timing may differ from the EPG.

The programme input reflects the verified observed programme position without dispatching a key event. After Home Assistant restarts, the last observed tuner selection can be restored only if the active tuner session ID, process and reception type still match. This inferred state is labeled `evidence: restored_same_session`; a channel change while HA was offline may be missed if its tuner log has already been overwritten. Fresh native events supersede the restored state.

Playback recovery preserves the last observed session during a busy operation or incomplete ADB sample. The playback diagnostic now includes the exact production sample, saved-session comparison and parsed result. A confirmed exit from Live TV clears the saved selection.

## Releases

Only the latest verified stable release is listed. Previous Git tags and commits are retained for internal rollback and investigation.

Unofficial community project; not affiliated with or endorsed by Amazon.
