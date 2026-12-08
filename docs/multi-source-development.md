# Multi-source channel management (0.2.0 development)

The stable HD+ backup/import pipeline is intentionally unchanged. Discovery is
read-only and uses registered Android TV Input Framework inputs; it is not
proof of a scanned channel list or export/import capability.

Next: inspect actual native station-group menus, export samples and explicit
provider IDs. Preserve original bytes and scope backups to each confirmed
source/group. Do not merge overlapping programme numbers or assume every
registered app permits channel export. Keep the existing fast logo tuning and
no periodic polling. Enable mutations for an adapter only after real export,
import and fresh-export verification, including duplicate names/slots.


## One shared channel-management workflow

The user never selects an HD+, cable, satellite or streaming adapter. The
first step is to read the native overview via the proven ordinary Settings
navigation and report its displayed total and visible entries. A previous
observation showed 1535 total vs 1049 in the HD+ export, so coverage must not
be assumed. Favourites can overlap with source lists; visible row counts are
not summed. Inspect each actual native export mechanism only if the overview
has no complete export. Keep the original HD+ backup/import path unchanged
until complete real-device evidence and tests exist.
