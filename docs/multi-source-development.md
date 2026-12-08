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

### Observed Xiaomi overview, 8 December 2026

The overview shows 50 favourites (cross-source), HD+ 1049, terrestrial and
cable with an add prompt, Prime Video 136, and ARD Mediathek partly clipped.
Actual title and subtitle nodes are not focusable and use orderable_row_title
and orderable_row_subtitle resource IDs. Parse these by native resource IDs.
The current total is unknown; do not treat 1535 as confirmed. No universal
export option is visible in the supplied part of the overview. Inspect the
cross-source favourites editor without modifying membership or order.

### Shared favorites editor

Real XML shows the selected All Favorites (50) tab, provider tabs HD+, Prime
Video, ARD Mediathek, ZDF, Joyn, Zattoo, Pluto TV, and a Change Order button.
Each visible station row has separate display number, display title and
provider resource IDs. Only eight HD+ rows were visible in the capture.
These are display values, not verified unique tuning identifiers. Do not
assume the list contains all channels or that the provider tabs expose
native export/import. Read-only parser added; no favorite mutations.

### Prime Video native station editor

Real capture: All select (0 of 136), Sort by number, Advanced options hint.
Seven complete visible station rows had empty number fields; eighth was
clipped. ZDF HD also exists in the DVB group. Use provider context for
display inventory, but do not assume provider/name pairs are unique tuning
IDs. Bulk selection count in this editor is not favorite membership.
Inspect advanced options using the same menu key as the proven HD+ export
before considering support for streaming import/export.
