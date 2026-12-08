# Standalone ADB and Wake-on-LAN development

New setups take an IPv4 address only, use the same adb-shell Python library
as Home Assistant Android Debug Bridge, and create a persistent local RSA
key. The user must enable ADB debugging and approve the TV's first connection
prompt. Discover MAC from the interface owning the IP, with exact local ARP
fallback; never invent a MAC. Wake-on-LAN sends a local broadcast magic
packet and the normal ADB wake key, without a separate HA integration.
Wake behavior remains hardware/network dependent.

Existing entries keep the legacy adapter until explicitly reconfigured;
their entry ID and local sender archive are preserved. Disable the old ADB
integration before reconfiguring if it holds the only available connection.
Do not delete the user's existing HA integrations automatically. Power status
is sampled on setup and explicit power actions only; external changes are
not tracked in direct mode without polling. A missing MAC prevents WOL,
but ADB wake may work if the TV remains reachable. No beta release yet.

## Library/API and migration validation

HA Android Debug Bridge's current manifest pins adb-shell[async]==0.4.4,
matching our dependency. Check the real library's key generation and async
API in CI, not only mocked shell calls. Reconfigure uses HA's supported
async_update_reload_and_abort(data=...) API and keeps the entry ID.
Do not reassign existing backups to a different known MAC or unconfirmed
IP change. Existing ADB entity references remain usable for legacy entries;
optional host selector identifies standalone devices for service calls.

## Beta 6

Package the standalone branch as a separate prerelease after all existing release checks and actual adb-shell library tests pass. Retain Beta 5 for rollback until the first physical device validation. Do not remove the existing ADB or Wake-on-LAN integrations until direct connection, power commands and TV Guide tuning have been tested. Legacy entries still use their existing adapter until reconfiguration.

## Public name

Smart TV Manager for Amazon Fire TV (beta 7). The repository slug, integration domain,
entity unique IDs and storage keys remain unchanged for compatibility.
