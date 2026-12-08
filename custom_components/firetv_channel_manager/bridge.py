"""Optional, encrypted local TV event bridge; ADB remains authoritative."""
import asyncio
import base64
import hashlib
import hmac
from pathlib import Path
import secrets

from homeassistant.exceptions import HomeAssistantError

PORT = 18746
PACKAGE = "de.criticallimit.firetvbridge"
RECEIVER = PACKAGE + "/.SetupReceiver"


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


async def configure_bridge(manager, install=False):
    transport = manager.transport
    if transport is None:
        raise HomeAssistantError("Direkte ADB-Verbindung erforderlich.")
    if install:
        apk = Path(__file__).with_name("smart_tv_bridge.apk")
        if not await manager.hass.async_add_executor_job(apk.is_file):
            raise HomeAssistantError("Bridge-APK fehlt in dieser Installation.")
        await transport.install_bridge(apk)
    result = await manager.command("pm path " + PACKAGE)
    if "package:" not in result:
        raise HomeAssistantError("Bridge-App nicht installiert.")
    # READ_LOGS is a development permission on supported older Fire OS versions.
    # An OS refusal is not bypassed; existing ADB monitoring remains enabled.
    await manager.command("pm grant " + PACKAGE + " android.permission.READ_LOGS")
    secret = transport.bridge_secret or secrets.token_hex(32)
    result = await manager.command("am broadcast --include-stopped-packages -n " + RECEIVER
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
    await manager.bridge_store.async_save({"secret": secret})
    transport.bridge_secret = secret
    return {"bridge": "authenticated", "tuner_events": "not_yet_verified",
            "fallback": "ADB remains active until event evidence"}


async def disable_bridge(manager):
    transport = manager.transport
    if transport is not None:
        transport.bridge_secret = None
    await manager.bridge_store.async_save({})
    if transport is not None:
        try:
            await manager.command("am broadcast -n " + RECEIVER + " -a " + PACKAGE + ".DISABLE")
        except HomeAssistantError:
            pass
    return {"bridge": "disabled", "fallback": "ADB"}
