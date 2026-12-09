"""Independent local ADB transport and Wake-on-LAN, no HA ADB service."""
import asyncio
import ipaddress
import logging
import re
import socket
from pathlib import Path
from homeassistant.exceptions import HomeAssistantError

_LOGGER = logging.getLogger(__name__)
ADB_PORT = 5555
MAC_PATTERN = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", re.I)


def validated_host(value):
    try:
        addr = ipaddress.IPv4Address(str(value).strip())
    except ValueError as exc:
        raise ValueError("IPv4-Adresse erforderlich.") from exc
    if addr.is_unspecified or addr.is_loopback or addr.is_multicast or addr.is_reserved or addr.is_link_local:
        raise ValueError("Gültige lokale IPv4-Adresse erforderlich.")
    return str(addr)


def normalize_mac(value):
    if not isinstance(value, str) or not MAC_PATTERN.fullmatch(value):
        return None
    raw = bytes.fromhex(value.replace(":", ""))
    if not any(raw) or raw[0] & 1:
        return None
    return value.lower()


def interface_mac(host, output):
    """Match the TV address to the actual interface, not arbitrary MACs."""
    addresses = set()
    for line in output.splitlines():
        match = re.match(r"\d+:\s+([^@\s]+)(?:@\S+)?\s+inet\s+(\d+\.\d+\.\d+\.\d+)/\d+", line)
        if match and match[2] == host:
            addresses.add(match[1])
    if len(addresses) != 1:
        return None
    interface = next(iter(addresses))
    matches = set()
    for line in output.splitlines():
        match = re.match(r"\d+:\s+([^@:\s]+)(?:@[^:\s]+)?:\s+.*?\blink/ether\s+(\S+)", line)
        if match and match[1] == interface:
            mac = normalize_mac(match[2])
            if mac:
                matches.add(mac)
    return next(iter(matches)) if len(matches) == 1 else None


def arp_mac(host):
    """Fallback only to a complete, exact local ARP entry; no subnet scan."""
    try:
        lines = Path("/proc/net/arp").read_text().splitlines()[1:]
    except OSError:
        return None
    matches = set()
    for line in lines:
        fields = line.split()
        if len(fields) >= 6 and fields[0] == host:
            try:
                complete = int(fields[2], 16) & 2
            except ValueError:
                continue
            mac = normalize_mac(fields[3])
            if complete and mac:
                matches.add(mac)
    return next(iter(matches)) if len(matches) == 1 else None


def magic_packet(mac):
    mac = normalize_mac(mac)
    if mac is None:
        raise ValueError("MAC-Adresse ungültig.")
    return b"\xff" * 6 + bytes.fromhex(mac.replace(":", "")) * 16


def wake_broadcast(host, adapters):
    """Use the longest matching enabled IPv4 network, never assume /24."""
    target = ipaddress.IPv4Address(host)
    matches = set()
    for adapter in adapters:
        if not adapter.get("enabled"):
            continue
        for ip in adapter.get("ipv4", ()):
            net = ipaddress.IPv4Network(f"{ip['address']}/{ip['network_prefix']}", strict=False)
            if target in net and net.prefixlen < 31:
                matches.add(net)
    if matches:
        prefix = max(n.prefixlen for n in matches)
        addresses = {str(n.broadcast_address) for n in matches if n.prefixlen == prefix}
        if len(addresses) == 1:
            return addresses.pop()
    return "255.255.255.255"


def send_magic(mac, broadcast_address="255.255.255.255"):
    packet = magic_packet(mac)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, (broadcast_address, 9))


def load_signer(directory):
    from adb_shell.auth.keygen import keygen
    from adb_shell.auth.sign_pythonrsa import PythonRSASigner
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    private = directory / "adbkey"
    public = directory / "adbkey.pub"
    if not private.exists() and not public.exists():
        keygen(str(private))
    if not private.is_file() or not public.is_file():
        raise HomeAssistantError("ADB-Schlüsselpaar unvollständig; keine automatische Neuerstellung.")
    private.chmod(0o600)
    return PythonRSASigner(public.read_text(), private.read_text())


class DirectADB:
    def __init__(self, hass, host, mac=None):
        self.hass = hass
        self.host = validated_host(host)
        self.mac = normalize_mac(mac)
        self.device = None
        self.signer = None
        self.lock = asyncio.Lock()

    async def _connect(self):
        if self.device is not None and self.device.available:
            return
        from adb_shell.adb_device_async import AdbDeviceTcpAsync
        if self.signer is None:
            # One key per HA installation; serialize key creation.
            key_lock = self.hass.data.setdefault("firetv_channel_manager_key_lock", asyncio.Lock())
            async with key_lock:
                self.signer = await self.hass.async_add_executor_job(
                    load_signer, self.hass.config.path(".storage", "firetv_channel_manager_keys"))
        self.device = AdbDeviceTcpAsync(self.host, ADB_PORT, default_transport_timeout_s=5)
        connected = await self.device.connect(rsa_keys=[self.signer],
                                              transport_timeout_s=5, auth_timeout_s=30,
                                              read_timeout_s=10)
        if not connected:
            raise HomeAssistantError("ADB-Verbindung nicht autorisiert.")

    async def _close(self):
        device, self.device = self.device, None
        if device is not None:
            try:
                await device.close()
            except Exception:
                pass

    async def close(self):
        async with self.lock:
            await self._close()

    async def command(self, command):
        """One execution only; never retry a potentially mutating shell command."""
        async with self.lock:
            try:
                async with asyncio.timeout(45):
                    await self._connect()
                    return await self.device.shell(command, transport_timeout_s=5,
                                                   read_timeout_s=35, timeout_s=40)
            except asyncio.CancelledError:
                await self._close()
                raise
            except Exception as exc:
                await self._close()
                raise HomeAssistantError("ADB-Verbindung/Befehl fehlgeschlagen: " +
                                         type(exc).__name__) from exc

    async def discover(self):
        response = await self.command(
            "echo FCM_ADB_OK; getprop ro.product.manufacturer; getprop ro.product.model; "
            "echo FCM_NETWORK; ip -o -4 addr show; ip -o link show")
        lines = response.splitlines()
        if len(lines) < 4 or lines[0].strip() != "FCM_ADB_OK" or "FCM_NETWORK" not in lines:
            raise HomeAssistantError("ADB-Geräteantwort nicht eindeutig.")
        self.mac = interface_mac(self.host, response) or await self.hass.async_add_executor_job(
            arp_mac, self.host)
        return {"host": self.host, "manufacturer": lines[1].strip(),
                "model": lines[2].strip(), "mac": self.mac}

    async def send_wake_packet(self):
        """Send one magic packet independently of ADB and report its destination."""
        if not self.mac:
            raise HomeAssistantError("Keine Wake-on-LAN-MAC-Adresse gespeichert.")
        from homeassistant.components import network
        adapters = await network.async_get_adapters(self.hass)
        address = wake_broadcast(self.host, adapters)
        try:
            await self.hass.async_add_executor_job(send_magic, self.mac, address)
        except OSError as exc:
            raise HomeAssistantError(f"Wake-on-LAN an {address}:9 fehlgeschlagen: {type(exc).__name__}") from exc
        _LOGGER.info("Wake-on-LAN-Paket an %s:9 gesendet (TV %s)", address, self.host)
        return {"host": self.host, "mac": self.mac, "broadcast_address": address,
                "broadcast_port": 9, "sent": True, "power_confirmed": False}

    async def wake(self):
        """Send WOL before any ADB attempt; then use the discrete wake key."""
        try:
            await self.send_wake_packet()
        except HomeAssistantError as exc:
            # ADB can still wake a device whose network stays available.
            _LOGGER.warning("Wake-on-LAN: %s", exc)
        for attempt in range(5):
            try:
                async with asyncio.timeout(12):
                    response = await self.command("input keyevent 224 && echo SENT")
                if "SENT" in response.splitlines():
                    return
            except (HomeAssistantError, TimeoutError):
                pass
            if attempt < 4:
                await asyncio.sleep(2)
        raise HomeAssistantError("Fernseher nicht erreichbar. Wake-on-LAN/Netzwerk-Standby prüfen.")
