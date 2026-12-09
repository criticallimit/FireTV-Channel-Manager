"""Independent local ADB transport and Wake-on-LAN, no HA ADB service."""
import asyncio
import ipaddress
import logging
import re
import wakeonlan
from pathlib import Path
from time import monotonic
from homeassistant.exceptions import HomeAssistantError
from .traffic import TrafficCounters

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


def send_magic(mac, address):
    """Use the same library and explicit TV IP as HA's verified wake action."""
    wakeonlan.send_magic_packet(mac, ip_address=address, port=9)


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
        self.traffic = TrafficCounters()
        self.events_enabled = False
        self.maintenance_active = False
        self.event_capable = False
        self.event_stream = None
        self.event_retry_at = 0.0
        self.event_lost = None
        self.event_failures = 0
        self.event_failed_on_connection = False
        self.event_bytes = 0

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
        self.event_failed_on_connection = False
        self.event_capable = (self.events_enabled and not self.maintenance_active
                              and monotonic() >= self.event_retry_at)
        if self.event_capable:
            from .event_transport import event_device
            self.device = event_device(self.host, ADB_PORT)
        else:
            self.device = AdbDeviceTcpAsync(self.host, ADB_PORT, default_transport_timeout_s=5)
        connected = await self.device.connect(rsa_keys=[self.signer],
                                              transport_timeout_s=5, auth_timeout_s=30,
                                              read_timeout_s=10)
        if not connected:
            raise HomeAssistantError("ADB-Verbindung nicht autorisiert.")

    def _event_failed(self):
        if self.event_failed_on_connection or not self.events_enabled:
            return
        self.event_failed_on_connection = True
        self.event_retry_at = monotonic() + 120
        self.event_failures += 1
        if self.event_lost is not None:
            self.event_lost()

    async def start_events(self, on_ready, on_line, on_lost):
        # Only attach to a successful existing connection, never wake the TV.
        from .event_stream import NativeEventStream
        async with self.lock:
            if (not self.events_enabled or self.maintenance_active or
                    self.device is None or not self.device.available):
                return
            if self.event_stream is not None:
                return
            self.event_lost = on_lost
            if not self.event_capable:
                if monotonic() < self.event_retry_at:
                    return
                # Only an awake snapshot schedules this upgrade. Close stock
                # ADB before opening the event-capable connection.
                await self._close()
                try:
                    async with asyncio.timeout(8):
                        await self._connect()
                except asyncio.CancelledError:
                    await self._close()
                    raise
                except Exception:
                    self._event_failed()
                    await self._close()
                    return
                if not self.event_capable:
                    return
            self.event_stream = NativeEventStream(self.device, on_ready, on_line, self._event_failed)
            self.event_stream.start()

    async def _close(self):
        stream, self.event_stream = self.event_stream, None
        if stream is not None:
            await stream.stop()
            self.event_bytes += stream.bytes
            # Intentional shutdown is silent; failure paths invalidate
            # evidence explicitly before discarding this connection.
        self.event_capable = False
        device, self.device = self.device, None
        if device is not None:
            try:
                await device.close()
            except Exception:
                pass

    async def begin_maintenance(self):
        """Use only the original sequential ADB path during an exclusive operation.

        The caller holds the manager lock. Cancel and discard the whole event
        connection before any maintenance command; never open a second socket.
        """
        async with self.lock:
            self.maintenance_active = True
            try:
                if self.event_capable or self.event_stream is not None:
                    await self._close()
            except BaseException:
                self.maintenance_active = False
                raise

    def end_maintenance(self):
        self.maintenance_active = False

    async def close(self):
        # Disable the callbacks before waiting for a current command.
        self.events_enabled = False
        self.event_lost = None
        async with self.lock:
            await self._close()

    async def command(self, command):
        """One execution only; never retry a potentially mutating shell command."""
        async with self.lock:
            measurement = self.traffic.begin(command)
            outcome = "failed"
            response = None
            stage = "connect"
            try:
                async with asyncio.timeout(45):
                    # A stream may have ended while idle. Never reuse that
                    # connection after a possibly partial packet read.
                    if self.event_stream is not None and self.event_stream.task.done():
                        self._event_failed()
                        await self._close()
                    await self._connect()
                    stage = "shell"
                    self.traffic.shell_started(measurement, command)
                    response = await self.device.shell(command, transport_timeout_s=5,
                                                       read_timeout_s=35, timeout_s=40)
                    outcome = "succeeded"
                    return response
            except asyncio.CancelledError:
                outcome = "cancelled"
                if self.event_capable:
                    self._event_failed()
                await self._close()
                raise
            except Exception as exc:
                self.traffic.record_error(stage, exc)
                if self.event_capable:
                    self._event_failed()
                await self._close()
                raise HomeAssistantError("ADB-Verbindung/Befehl fehlgeschlagen: " +
                                         type(exc).__name__) from exc
            finally:
                self.traffic.finish(measurement, outcome, response)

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
        # Use the configured TV IP, not a computed subnet broadcast.
        # This reproduces the successful HA wake_on_lan.send_magic_packet test.
        address = self.host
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
