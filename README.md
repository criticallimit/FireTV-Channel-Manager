# Smart TV Manager for Amazon Fire TV

Home Assistant integration for Smart TVs with built-in Fire TV and a digital tuner.

## Features

- Power, volume, mute and channel control.
- Wake-on-LAN and built-in ADB.
- Event-driven channel detection and current programme display.
- Automatic channel synchronization with [TV Guide](https://github.com/criticallimit/HA-TV-Guide).

## Installation

1. Add this repository to HACS as a custom integration and install the latest release.
2. Restart Home Assistant and enable ADB debugging on your TV.
3. Add **Smart TV Manager for Amazon Fire TV** under Settings → Devices & services, enter your TV's IP address and approve ADB access.

## TV Guide

Configure your personal channel order in TV Guide, switch on your TV and press **TV Guide synchronisieren** on the device page.

Virtual USB preparation, channel import, verification and temporary file cleanup are automatic. A Home Assistant notification reports the result. Formatting an existing private virtual disk requires explicit confirmation.

## Compatibility

HD+ satellite synchronization has been verified on Xiaomi Fire TV. Cable, terrestrial and multi-source synchronization are not supported. Not intended for Fire TV Sticks or Cubes.

Keep ADB on your trusted local network. Unofficial community integration, not affiliated with Amazon.
