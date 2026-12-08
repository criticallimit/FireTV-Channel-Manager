"""Optional, encrypted local TV event bridge; ADB remains authoritative."""
import asyncio
import base64
import hashlib
import hmac
from pathlib import Path
import secrets
import logging
from time import monotonic

from homeassistant.exceptions import HomeAssistantError
from .command_gate import background_slot

PORT = 18746
PACKAGE = "de.criticallimit.firetvbridge"
RECEIVER = PACKAGE + "/.SetupReceiver"
_LOGGER = logging.getLogger(__name__)
ACTIVE = {"live_tv", "unknown_channel", "not_live_tv", "not_broadcast"}


async def bridge_chunks(host, secret):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key = bytes.fromhex(secret)
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, PORT, limit=16384), 4)
    try:
        hello = await asyncio.wait_for(reader.readline(), 5)
        prefix, encoded = hello.strip().split(b" ", 1)
        challenge = base64.b64decode(encoded, validate=True)
        if prefix != b"FCMB1" or len(challenge) != 32:
            raise ValueError("Invalid bridge handshake")
        writer.write(base64.b64encode(hmac.digest(key, challenge, hashlib.sha256)) + b"\n")
        await writer.drain()
        cipher = AESGCM(key)
        ready = False
        while True:
            raw = await asyncio.wait_for(reader.readline(), 50)
            if not raw:
                raise OSError("Bridge disconnected")
            packet = base64.b64decode(raw.strip(), validate=True)
            line = cipher.decrypt(packet[:12], packet[12:], challenge)
            if not ready:
                if line != b"FCM_STREAM_READY":
                    raise ValueError("Bridge has no log access")
                ready = True
            if line != b"FCM_STREAM_HEARTBEAT":
                yield line + b"\n"
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass


async def configure_bridge(manager, install=False, *, peer=None):
    transport = manager.transport
    if transport is None:
        raise HomeAssistantError("Direkte ADB-Verbindung erforderlich.")
    command_transport = peer or transport
    result = await command_transport.command("pm path " + PACKAGE)
    if "package:" not in result and install:
        apk = Path(__file__).with_name("smart_tv_bridge.apk")
        if not await manager.hass.async_add_executor_job(apk.is_file):
            raise HomeAssistantError("Bridge-APK fehlt in dieser Installation.")
        await command_transport.install_bridge(apk)
        result = await command_transport.command("pm path " + PACKAGE)
    if "package:" not in result:
        raise HomeAssistantError("Bridge-App nicht installiert.")
    # READ_LOGS is a development permission on supported older Fire OS versions.
    # An OS refusal is not bypassed; existing ADB monitoring remains enabled.
    await command_transport.command("pm grant " + PACKAGE + " android.permission.READ_LOGS")
    secret = transport.bridge_secret or secrets.token_hex(32)
    result = await command_transport.command("am broadcast --include-stopped-packages -n " + RECEIVER
                                   + " -a " + PACKAGE + ".CONFIGURE --es secret " + secret)
    if "result=1" not in result:
        raise HomeAssistantError("Bridge-Konfiguration vom Fernseher nicht bestätigt.")
    for attempt in range(3):
        try:
            async with asyncio.timeout(7):
                stream = bridge_chunks(transport.host, secret)
                try:
                    await anext(stream)
                finally:
                    await stream.aclose()
            break
        except Exception:
            if attempt == 2:
                raise HomeAssistantError("Bridge nicht erreichbar oder Fire OS verweigert Logzugriff. ADB bleibt aktiv.") from None
            await asyncio.sleep(1)
    await manager.bridge_store.async_save({"secret": secret, "disabled": False})
    transport.bridge_secret = secret
    return {"bridge": "authenticated", "tuner_events": "not_yet_verified",
            "fallback": "ADB remains active until event evidence"}


async def disable_bridge(manager):
    transport = manager.transport
    if transport is not None:
        transport.bridge_secret = None
    await manager.bridge_store.async_save({"disabled": True})
    if transport is not None:
        try:
            await manager.command("am broadcast -n " + RECEIVER + " -a " + PACKAGE + ".DISABLE")
        except HomeAssistantError:
            pass
    return {"bridge": "disabled", "fallback": "ADB"}


class AutomaticBridge:
    """Provision on the existing serialized ADB connection, never another peer."""
    def __init__(self, manager, create_task, disabled=False, clock=monotonic):
        self.manager = manager
        self.create_task = create_task
        self.disabled = disabled
        self.clock = clock
        self.task = None
        self.closed = False
        self.next_attempt = 0
        self.failures = 0
        self.previous = None
        self.status = "disabled" if disabled else "waiting_for_tv"

    def observe(self, report):
        status = report.get("status")
        waking = status in ACTIVE and self.previous in ("off", "unavailable")
        self.previous = status
        transport = self.manager.transport
        if self.closed or self.disabled or transport is None or status not in ACTIVE:
            return
        if self.clock() < getattr(transport, "bridge_retry_after", 0):
            self.status = "fallback_adb"
            return
        if getattr(transport, "event_source", None) == "bridge":
            self.status = "connected"
            self.failures = 0
            return
        if self.task is not None and not self.task.done():
            return
        # A stored pairing gets time to reconnect naturally after HA startup.
        if self.next_attempt == 0 and transport.bridge_secret:
            self.next_attempt = self.clock() + 90
            return
        if self.clock() < self.next_attempt and not waking:
            return
        self.next_attempt = self.clock() + 300
        self.task = self.create_task(self.run())

    async def run(self):
        transport = self.manager.transport
        self.status = "configuring"
        try:
            async with self.manager.bridge_lock:
                if self.closed or self.disabled or self.previous not in ACTIVE:
                    return
                if getattr(transport, "event_source", None) == "bridge":
                    self.status = "connected"
                    return
                # Never race status/controls or open another ADB transport.
                async with background_slot(self.manager) as acquired:
                    if not acquired:
                        self.status = "waiting_for_idle"
                        self.next_attempt = self.clock() + 15
                        return
                    await configure_bridge(self.manager, install=True)
                self.status = "paired"
                self.failures = 0
                self.next_attempt = self.clock() + 300
                restart = getattr(self.manager, "restart_event_stream", None)
                if restart is not None:
                    restart()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.status = "fallback_adb"
            self.failures += 1
            self.next_attempt = self.clock() + min(3600, 300 * 2 ** min(self.failures - 1, 4))
            _LOGGER.debug("Automatic TV bridge unavailable (%s); ADB remains active", type(exc).__name__)
        finally:
            # Even a failed setup must reconcile the main playback state.
            refresh = getattr(self.manager, "request_playback_refresh", None)
            if refresh is not None and not self.closed:
                refresh(reconcile=True)

    def set_disabled(self, disabled):
        self.disabled = disabled
        self.status = "disabled" if disabled else "waiting_for_tv"
        self.next_attempt = 0
        if disabled and self.task is not None and not self.task.done():
            self.task.cancel()

    def close(self):
        self.closed = True
        if self.task is not None and not self.task.done():
            self.task.cancel()
