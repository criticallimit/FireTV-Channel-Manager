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

