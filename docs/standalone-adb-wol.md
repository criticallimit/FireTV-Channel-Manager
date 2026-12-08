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
