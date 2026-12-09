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

## 1.0.29 — historical rollback
Runtime code is restored byte-for-byte to the 1.0.12 reference (commit a2b6b58e1714da2049f559a954ebe2fa58a1d252); only the manifest version, release packaging, icon and this note differ. This is not a new performance experiment. It restores the earlier direct ADB, playback sampling, tuning, and EPG code as a coherent unit. No Bridge installation, parallel event stream, new timeouts, retry logic or metadata polling. Existing channel archive and config-entry identifiers are preserved. Later features such as active power-state tracking from playback snapshots, immediate post-control refresh, and separate playback persistence are not included. Earlier startup and tuner-log limitations may return; physical-device behavior is not established by this rollback. The historical stable and beta release tags remain available.

### Virtueller USB-Datenträger (Beta)
Auf der Geräteseite unter Konfiguration: USB – Dateien anzeigen und USB – Alte Senderlisten löschen. Ergebnisse erscheinen als separate Home-Assistant-Benachrichtigung. Manuelle und automatische Bereinigung behalten genau den letzten verifizierten HD+-Export auf dem USB-Datenträger. Original, Soll- und Ist-Sicherung verbleiben in Home Assistant. Löschen nur mit validen lokalen Prüfsummen, verifiziertem Import und passender Prüfsumme der aktuellen Datei auf dem TV. Bei fehlender Verifikation keine Löschung. Fremde Dateien und Ordner bleiben unverändert. Automatische Bereinigung nur nach erfolgreicher HD+-Synchronisierung, keine zusätzlichen Hintergrundabfragen. Einzeldatelöschung weiterhin über usb_delete, Vorschau über usb_cleanup ohne confirm.


### Optionale HTTPS-Fernbedienung (Beta.9)
Die vorhandene PIN-Kopplung bleibt erhalten. Bei gepaartem Gerät werden Lautstärke +/−, Stumm und Standby über den dokumentierten Turnstile-POST versucht; Einschalten über DIAL. Bei eindeutig abgelehnter Anfrage oder Verbindungsfehler vor Versand bleibt ADB als Rückfallweg erhalten. Keine Wiederholung eines unklaren Lautstärke- oder Stummschaltbefehls. Bestätigung des Betriebszustands weiter über ADB. Senderwahl, Sendererkennung, TV Guide und USB bleiben unverändert. APK-Export und abgeschlossene HTTPS-Abfragediagnose entfernt. Keine neue Hintergrundabfrage. Protokollquellen: https://github.com/SLC-Josh/FireTVRest und https://github.com/hms-homelab/hms-firetv. Geräteabhängige POST-Unterstützung muss praktisch bestätigt werden.

### Beta.13
Bei vorhandener PIN-Kopplung laufen Lautstärke +/−, Stumm und Programm +/− ausschließlich über HTTPS. Die CH-Tasten der Amazon-App 4.10.0 (Hermes-Funktion ButtonsScrollMain) verwenden RemoteTapCommand.Up/Down (dpad_up/dpad_down). Wie in der App sind diese Tasten kontextabhängig. Bei abgelehnter gepaarter Anfrage wird kein ADB-Ersatzbefehl ausgelöst; ungepaarte Geräte behalten die bisherige ADB-Bedienung. Numerische Senderwahl, Live-TV-Schaltfläche und Statusabfragen unverändert gegenüber Beta.12. EPG: ursprüngliche 60-Sekunden-Gültigkeit aus 1.2.0 wiederhergestellt, regionale Katalogzuordnung beibehalten. Die Geräteantwort und tatsächliche Senderwahl müssen im Betrieb bestätigt werden.

### Beta.14
Beta.13 hat einen zuvor funktionierenden Ersatzweg entfernt. HTTPS bleibt bevorzugt, bei eindeutig abgelehnter oder vor Versand gescheiterter Anfrage ist der ADB-Ersatzweg wieder aktiv. Konkrete HTTP-Statuscodes bzw. Verbindungsausnahmen werden ohne PIN oder Token protokolliert. Keine Wiederholung bei unklarer Zustellung. Keine Änderungen an EPG, Polling oder Kopplung.
