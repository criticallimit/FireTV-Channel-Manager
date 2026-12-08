# Broadcast channel management (0.2.0 development)

Scope confirmed by user on 8 December: the native Broadcast-Sender section,
not streaming or favorites. The real Xiaomi overview shows HD+ 1049, and
terrestrial/cable both with the add prompt. The reported global total 1523
must not be treated as a broadcast export count. Automatic detection must
include only configured broadcast lists; never initiate a channel scan.

Keep one user-facing backup, restore and TV Guide workflow. Preserve existing
HD+ backups and verified numeric tuning. DVB-C/T native CSV export/import
formats and cross-group numbering are not verified; do not enable writes or
claim full backup coverage until real native export samples and fresh-export
verification exist. No new dashboard entities or polling. The read-only
diagnostic reports broadcast groups and explicit unknown capabilities.

## Synchronization preflight

Before any staging or import, discover all configured broadcast groups and
reject incomplete overview counts or unverified group formats. The fresh
HD+ export must match the discovered group count and native record layout.
For now synchronization only runs when HD+ is the sole configured group;
never report a partial HD+ import as a complete broadcast synchronization.
The existing stable HD+ release is unchanged. This branch is not released.

## Native multi-group backup

If a synchronization discovers additional configured broadcast groups, try
only their explicit native Sender exportieren menu. Discover new CSV paths
without guessing manufacturer prefixes. Preserve checksummed raw bytes in a
single archive with group labels, expected counts and import capability.
Unknown layouts remain diagnostic samples; incomplete archives never replace
the complete original or legacy HD+ backup. Do not stage/import any group
until non-HD+ native import behavior has been verified on hardware.

## Common TV Guide preview

All complete checksummed native broadcast exports feed a single read-only
catalog. Provider context remains internal; ambiguous same-quality channels
are not selected arbitrarily. Cross-group duplicate programme numbers are
reported, never silently renumbered. A preview is not an import candidate;
no multi-group native writes are enabled without hardware verification.

## External native terrestrial export evidence

ComputerBase forum, 15 December 2023, Xiaomi F2 Smart Fire TV:
https://www.computerbase.de/forum/threads/xiaomi-f2-smart-fire-senderliste-ex-und-importieren-und-bearbeiten.2174879/
Reported filename TerrestrischeSender_channel_order_20231215194240.txt,
semicolon-separated number;name;DVB triplet. Implement read-only recognition
and TXT discovery, preserve raw bytes. The sample is a public user report,
not a verified import on the current Xiaomi model. Cable format remains
unknown; do not activate unverified native imports.

## Restore preflight

The existing restore button now checks a fresh complete native archive
against the saved complete original for non-HD+ configurations. It compares
every native field except the programme number, verifies checksums, and
reports missing or changed records per group. No writes are authorized by
this local plan. Original archives remain unchanged. Actual device import
behavior and programme number semantics remain the release blocker.

## Existing diagnosis button

Display the newest capture attempt and verified count, actual export filename,
recognized format, per-group errors and import capability. Invalidate previous
multi-group plans when a new capture starts. No new entities are introduced.
External reference: https://hdtvpolska.com/forum/topic/85193-problem-z-eksportemimportem-kana%C5%82%C3%B3w-trybem-hotelowymserwisowym-w-tv-48z90be6-panasonic-fire-tv/
Panasonic Fire TV DVB-C user report (14 November 2025) uses a different
Cable_Channel_List_Sorting_01.txt export; no Xiaomi DVB-C layout is inferred.

## Beta 1

Installable prerelease v0.2.0-beta.1 is built from the feature branch only, with
all existing release checks and the expanded broadcast unit test suite.
Stable main and its release workflow remain unchanged. The beta is for
actual device validation of discovery and the existing HD+ path; non-HD+
imports are still disabled. Roll back to 0.1.25 if device navigation differs.

## Beta 2 experimental import

Exactly one configured non-HD+ broadcast list may use the explicit existing
sync/restore buttons if native export format and timestamped filename are
recognized, original bytes are saved, and the TV exposes the native import
menu. Preserve all non-number fields; compare the fresh export after import.
No automatic retry or rollback on an unconfirmed dialog. Multiple configured
lists remain read-only pending evidence about shared numbering. Numeric
switching for experimental lists remains disabled. No hardware verification
for DVB-C/T is claimed. Stable 0.1.25 remains unchanged.

## Experimental numeric selection

Use the actual native export after verified import, or the fresh original
when the desired mapping already matches. Store its checksum and format.
Never fall back to the old HD+ map after entering a non-HD+ or multi-group
workflow. Numeric key dispatch stays experimental for DVB-C/T; the verified
snapshot proves numbering in the export, not actual playback. No additional
ADB calls on logo clicks, no polling, no multiple-group import.

## Common native target planning (beta 3)

Build one hypothetical global programme order across all complete broadcast
exports, then split it back into native CSV/TXT files, preserving every
non-number field and verifying all target slots. Keep generated bytes local
in HA storage. This is a preview only: common numbering and cross-group
import behavior remain unverified, so no multi-group import is authorized.
Beta 3 also includes the previously tested experimental single-group tuning
snapshot changes. Stable 0.1.25 remains unchanged.

## Beta 4 programme selection

Replace the old text input with a native Home Assistant select entity. Show
programme 1 initially when it exists; otherwise choose the first real slot.
List only verified programme numbers in numeric order. Startup and refresh
never tune the TV; explicit selection uses the existing fast command. After
sync or restore refresh from local storage, without ADB polling. The old text
entity is removed; its domain changes to select, so any explicit dashboard
or automation references to the old text entity need updating.

## Beta 5 numeric input

Supersede the beta 4 dropdown with a native NumberEntity in BOX mode with
step 1, direct entry and frontend stepper arrows. Use real min/max programme
numbers and reject unoccupied slots. Initialize to 1 if present, otherwise
the first real slot. Never tune on setup or refresh. Remove obsolete text
and select entities; explicitly referenced entity IDs need migration to
number. Wheel behavior is controlled by the Home Assistant frontend/browser.
