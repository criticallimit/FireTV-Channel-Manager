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

The **Aktueller TV-Sender** (current channel) and **Aktueller Programmplatz** (current programme number) sensors share one playback check. The number can be reported independently of the station name. They never use the requested programme number as evidence of actual playback. The shared coordinator uses native event hints to trigger a confirmed playback refresh. Its fallback interval is 15 seconds while active and 60 seconds in confirmed standby; only after corroborated tuner and lifecycle events does the live-TV safety interval increase to 120 seconds. Event failure restores the fallback. There is one authenticated ADB connection, no heartbeat and no HbbTV activation requirement in the integration. It uses explicit current-channel metadata when available, or a recent native DVB `onChannelChanged` event with its actual display name and programme number. Older tuner log formats can use a verified channel list as a fallback. At Home Assistant startup the sensor also checks retained native tuner history for an already-playing broadcast. Older events are labeled with `evidence: retained_tuner_event` and `event_age_seconds`: they infer the most recent known selection, not an independent current-channel query. If the TV has discarded the relevant log and offers no current-channel metadata, the value remains unknown until new evidence is available. Each sensor clears its value outside Live TV or when its respective field cannot be determined. Tuner selection does not prove decoded video playback. Device compatibility is experimental; use `firetv_channel_manager.inspect_playback` for diagnostics.

Native tuner `display_number` may retain the original provider numbering after a TV Guide reorder. The programme sensor resolves it against the latest verified TV export (exact native ID or unique exact channel name). The raw number is retained as `native_display_number`; unresolved programme positions remain unknown instead of reporting the original number.

The optional **Aktuelle Sendung** sensor shows the scheduled current programme title from the locally cached TV Guide EPG, with start and end times. It updates on channel changes and programme boundaries using a Home Assistant-local one-shot schedule. No additional TV polling or EPG feed download is required. If TV Guide or a unique current programme is unavailable, the sensor remains unknown. Actual broadcast timing may differ from the EPG.

The programme input reflects the verified observed programme position without dispatching a key event. After Home Assistant restarts, the last observed tuner selection can be restored only if the active tuner session ID, process and reception type still match. This inferred state is labeled `evidence: restored_same_session`; a channel change while HA was offline may be missed if its tuner log has already been overwritten. Fresh native events supersede the restored state.

Playback recovery preserves the last observed session during a busy operation or incomplete ADB sample. The playback diagnostic now includes the exact production sample, saved-session comparison and parsed result. A confirmed exit from Live TV clears the saved selection.

## 1.0.29 — historical rollback
Runtime code is restored byte-for-byte to the 1.0.12 reference (commit a2b6b58e1714da2049f559a954ebe2fa58a1d252); only the manifest version, release packaging, icon and this note differ. This is not a new performance experiment. It restores the earlier direct ADB, playback sampling, tuning, and EPG code as a coherent unit. No Bridge installation, parallel event stream, new timeouts, retry logic or metadata polling. Existing channel archive and config-entry identifiers are preserved. Later features such as active power-state tracking from playback snapshots, immediate post-control refresh, and separate playback persistence are not included. Earlier startup and tuner-log limitations may return; physical-device behavior is not established by this rollback. The historical stable and beta release tags remain available.

### Virtueller USB-Datenträger (Beta)
Auf der Geräteseite unter Konfiguration: USB – Dateien anzeigen und USB – Alte Senderlisten löschen. Ergebnisse erscheinen als separate Home-Assistant-Benachrichtigung. Manuelle und automatische Bereinigung behalten genau den letzten verifizierten HD+-Export auf dem USB-Datenträger. Original, Soll- und Ist-Sicherung verbleiben in Home Assistant. Löschen nur mit validen lokalen Prüfsummen, verifiziertem Import und passender Prüfsumme der aktuellen Datei auf dem TV. Bei fehlender Verifikation keine Löschung. Fremde Dateien und Ordner bleiben unverändert. Automatische Bereinigung nur nach erfolgreicher HD+-Synchronisierung, keine zusätzlichen Hintergrundabfragen. Einzeldatelöschung weiterhin über usb_delete, Vorschau über usb_cleanup ohne confirm.


### Optionale HTTPS-Fernbedienung

Die vorhandene PIN-Kopplung bleibt erhalten. Bei gepaartem Gerät werden Lautstärke +/− und Stumm ausschließlich über HTTPS gesteuert. Einschalten verwendet Wake-on-LAN an die konfigurierte TV-IP und den bestehenden ADB-Steuerpfad. Die Bestätigung des Betriebszustands sowie Senderwahl und Sendererkennung bleiben lokal über ADB. Keine zusätzlichen Abhängigkeiten, kein zweiter ADB-Kanal und keine HbbTV-Aktivierung durch die Integration.

## 1.2.1

Promoted from the fully CI-tested 1.2.1-beta.43. The exact release ZIP is tested on Home Assistant Core 2026.12.0 with a simulated TV before publication. Physical firmware event coverage remains device-dependent; the integration retains its fallback polling. The previous stable release remains available.

## Maintenance diagnostics

The passive `firetv_channel_manager.inspect_traffic` action reads counters without sending TV commands. `inspect_playback`, `inspect_channel_overview` and `diagnose` remain available for explicit troubleshooting. The experimental `inspect_tuner_log` and `inspect_event_stream` actions have been retired in version 1.2.2; the automated Core and TCP test suites cover the associated behavior. No APK is required or built.

## 1.2.2

Sender-list synchronization and restore temporarily suspend the native event stream and use the exclusive sequential ADB path. After completion or failure, a fresh playback sample restores normal monitoring. Disconnected TCP sockets are detected immediately rather than blocking the event loop until the read deadline. Unconfirmed commands are never replayed. The previous stable versions remain available. These changes passed 150 automated tests including Home Assistant Core 2026.12.0 with a simulated TCP timeout; the exact cause of the originally reported physical-TV timeout has not been independently established.

## 1.2.3

For previously confirmed standby on the direct ADB connection, use a compact power-and-clock probe instead of transferring the full playback shell script. Regular standby safety checks remain at 60 seconds; native event refreshes still use the full playback probe. An awake or invalid compact result immediately triggers the full probe, and transport failures retain the existing recovery path. In automated tests, the quiet standby outbound command shrank from 1124 to 164 UTF-8 bytes (85.4%); this is not a measurement of total network traffic. No adaptive 120-second standby interval is enabled. All 156 automated checks passed on the selected candidate, including the actual HA scheduler with a simulated TV. Physical device traffic and timing remain unverified.

## 1.2.4

Avoid redundant queued control-confirmation reads when an event-triggered snapshot has already confirmed the requested station. Recheck the latest request and its deadline before starting a queued confirmation. Later independent native events retain their own confirmation; missing native events still use the existing bounded control followup. No changes to key dispatch, standby safety interval, regular polling, EPG or maintenance. The overlap case used one snapshot instead of two in simulation, not a measured physical-TV traffic reduction. All 162 automated checks passed on the selected candidate, including 15 HA Core scenarios.

## 1.2.5

Reuse a completed regular playback snapshot when it confirms a queued control request. The simulated overlap now requires one snapshot instead of two; subsequent independent native events remain confirmed separately. Safety intervals, EPG and key dispatch remain unchanged. Passed 124 standard tests and 16 HA Core scenarios. Physical device traffic is not measured.

## 1.2.6

Adds on-demand `firetv_channel_manager.usb_status` and `firetv_channel_manager.usb_create` actions. Creation enables Android's virtual disk only if no existing disk or public volume is detected and the setting is disabled or unset. It does not partition, format, reset or automatically repeat an uncertain activation. The response distinguishes an existing public volume, activation with confirmed mount, and unconfirmed mount. No new background polling. Physical Xiaomi mount behavior remains unverified.

## 1.2.7

Extends `firetv_channel_manager.usb_status` with read-only adopted-storage diagnostics and virtual loop backing-file identification. The existing `usb_create` action can optionally convert a private virtual disk to public storage, only with the exact diagnosed UUID (`confirm_uuid`) and explicit `accept_data_loss: true`. This erases the selected virtual disk. Guards require an unambiguous virtual backing file, internal primary storage, no detected packages on the private volume, and an unchanged disk inventory; unknown evidence blocks conversion. Package inspection cannot establish that the volume is empty. Back up or move all needed data before explicitly confirming conversion. The action never retries an uncertain partition command, and checks for a writable public mount afterward. No additional polling. Physical Fire OS behavior is not verified by the simulated tests.

## 1.2.8

Support the Xiaomi virtual disk layout when the kernel loop backing-file attribute cannot be read. Require exact live Android storage metadata (Virtual label, 512 MiB size, /sys/virtual path and matching private volume identity); contradictory backing-file evidence blocks conversion. Recheck live storage metadata and inventory immediately before partitioning. Explicit UUID and data-loss acceptance remain mandatory. No claim that the private disk is empty. The shell guard is tested with simulated storage commands; physical conversion remains unverified.

## 1.2.9

Adds a locally bundled Home Assistant management panel with a shared operation dialog, live maintenance status, USB preflight and explicit UUID-bound confirmation before private virtual disk conversion. Existing service and entity controls remain available. Persistent notifications remain a fallback if panel registration fails. Browser tests exercise the real JavaScript component against simulated Home Assistant responses; complete live frontend registration and physical-device synchronization are not established by those tests.

## 1.2.10

Isolate standalone broadcast inventory navigation using the existing sequential ADB maintenance transport. Restore native event monitoring after success or failure, without replaying commands or changing timeouts. Automated TCP recovery verified; the original physical-device timeout cause remains unconfirmed.
