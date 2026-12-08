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
