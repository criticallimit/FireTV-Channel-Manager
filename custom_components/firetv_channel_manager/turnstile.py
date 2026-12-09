"""Opt-in local PIN pairing, HTTPS remote commands and status inspection."""
import asyncio
import hashlib
import ipaddress
import json
import logging
import re
import ssl

import aiohttp
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)

OPTION = "turnstile_pairing"
API_KEY = "0987654321"
DISPLAY = "/v1/FireTV/pin/display"
VERIFY = "/v1/FireTV/pin/verify"
KEYBOARD = "/v1/FireTV/keyboard"
READ_ROUTES = ("/v1/FireTV/status", "/v1/FireTV/properties")
REMOTE_ACTIONS = frozenset(("volume_up", "volume_down", "mute", "dpad_up", "dpad_down"))
COMMANDS = REMOTE_ACTIONS | {"sleep"}
COMMAND_PATHS = frozenset("/v1/FireTV?action=" + action for action in COMMANDS)


class NotSent(HomeAssistantError):
    """Connection failed before sending a command; ADB fallback is safe."""
class ConnectionNotSent(NotSent):
    """Connection could not be established; a DIAL reactivation is safe."""


MAX_RESPONSE = 65536
PRIVATE_NETS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def local_host(host):
    try:
        addr = ipaddress.IPv4Address(host)
        if not any(addr in net for net in PRIVATE_NETS):
            raise ValueError()
    except (ValueError, TypeError) as exc:
        raise HomeAssistantError("Turnstile requires a configured private IPv4 address.") from exc
    return str(addr)


async def discover_certificate(host):
    """Trust on first use during explicit pairing, then require this certificate."""
    host = local_host(host)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    writer = None
    try:
        async with asyncio.timeout(8):
            _, writer = await asyncio.open_connection(host, 8080, ssl=context,
                                                       server_hostname=host)
            cert = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
            if not cert:
                raise HomeAssistantError("No TV TLS certificate.")
            return hashlib.sha256(cert).hexdigest()
    except (OSError, TimeoutError) as exc:
        raise HomeAssistantError("Turnstile TLS connection failed.") from exc
    finally:
        if writer is not None:
            writer.close()


async def request(hass, host, fingerprint, method, path, *, token=None, body=None):
    host = local_host(host)
    if not re.fullmatch(r"[a-f0-9]{64}", fingerprint or ""):
        raise HomeAssistantError("Invalid TV TLS fingerprint.")
    if (method, path) not in {("POST", DISPLAY), ("POST", VERIFY), ("POST", KEYBOARD)} | {("POST", p) for p in COMMAND_PATHS} | {("GET", p) for p in READ_ROUTES}:
        raise HomeAssistantError("Unsupported Turnstile request.")
    headers = {"X-Api-Key": API_KEY, "Accept": "application/json", "Content-Type": "application/json; charset=utf-8"}
    if token is not None:
        headers["X-Client-Token"] = token
    kwargs = {"headers": headers, "ssl": aiohttp.Fingerprint(bytes.fromhex(fingerprint)),
              "allow_redirects": False, "timeout": aiohttp.ClientTimeout(total=8)}
    if body is not None:
        kwargs["json"] = body
    try:
        session = async_get_clientsession(hass)
        async with session.request(method, f"https://{host}:8080{path}", **kwargs) as response:
            data = bytearray()
            async for chunk in response.content.iter_chunked(4096):
                data.extend(chunk)
                if len(data) > MAX_RESPONSE:
                    raise HomeAssistantError("Turnstile response exceeds size limit.")
            if not data:
                payload = None
            else:
                try:
                    payload = json.loads(data)
                except (ValueError, UnicodeError):
                    payload = None
            return response.status, payload
    except aiohttp.ServerFingerprintMismatch:
        raise NotSent("Turnstile TLS fingerprint changed; explicit PIN pairing required.") from None
    except aiohttp.ClientConnectorError as exc:
        raise ConnectionNotSent("Turnstile connection failed before request: " + type(exc).__name__) from None
    except (aiohttp.ClientError, OSError, TimeoutError) as exc:
        # Never echo HTTP headers, PIN, token or response body in errors.
        raise HomeAssistantError("Turnstile HTTPS request failed: " + type(exc).__name__) from None


async def start_pairing(hass, host):
    """Explicitly activate the documented remote service, then request the PIN."""
    host = local_host(host)
    try:
        session = async_get_clientsession(hass)
        async with session.post(f"http://{host}:8009/apps/FireTVRemote",
                allow_redirects=False, timeout=aiohttp.ClientTimeout(total=5)) as response:
            # DIAL can already be active; the HTTPS result is authoritative.
            response.release()
    except (aiohttp.ClientError, OSError, TimeoutError):
        pass
    # The original app waits 200 ms after DIAL before checking Turnstile.
    await asyncio.sleep(0.2)
    fingerprint = await discover_certificate(host)
    status, _ = await request(hass, host, fingerprint, "POST", DISPLAY,
                              body={"friendlyName": "Home Assistant Fire TV Manager"})
    if not 200 <= status < 300:
        raise HomeAssistantError(f"PIN request rejected: HTTP {status}.")
    return fingerprint


async def finish_pairing(hass, host, fingerprint, pin):
    if not isinstance(pin, str) or not re.fullmatch(r"[0-9]{4}", pin):
        raise HomeAssistantError("Invalid PIN.")
    status, payload = await request(hass, host, fingerprint, "POST", VERIFY, body={"pin": pin})
    token = payload.get("description") if isinstance(payload, dict) else None
    if not 200 <= status < 300 or not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,512}", token):
        raise HomeAssistantError("PIN verification rejected.")
    return {"host": local_host(host), "fingerprint": fingerprint, "token": token}


def redact(value, token):
    if isinstance(value, dict):
        return {key: ("[redacted]" if any(word in re.sub(r"[^a-z]", "", key.lower()) for word in
                    ("token", "apikey", "password", "secret", "authorization", "cookie", "serial", "dsn", "deviceid", "account", "macaddress"))
                    else redact(child, token)) for key, child in value.items()}
    if isinstance(value, list):
        return [redact(child, token) for child in value]
    if isinstance(value, str):
        return value.replace(token, "[redacted]") if token and token in value else value
    return value


async def inspect(hass, entry):
    pairing = entry.options.get(OPTION) or {}
    host = local_host(entry.data.get("host"))
    token, fingerprint = pairing.get("token"), pairing.get("fingerprint")
    if pairing.get("host") != host or not isinstance(token, str) or not token:
        raise HomeAssistantError("Zuerst Turnstile in den Integrationsoptionen koppeln.")
    report = {}
    for route in READ_ROUTES:
        try:
            status, payload = await request(hass, host, fingerprint, "GET", route, token=token)
            report[route] = {"http_status": status, "response": redact(payload, token)}
            if status in (401, 403):
                report[route]["hint"] = "Kopplung/Autorisierung prüfen."
        except HomeAssistantError as exc:
            report[route] = {"error": str(exc)}
    return report


def configured_pairing(entry):
    """Use only the saved token for the exact configured host and pinned certificate."""
    if entry is None:
        return None
    pairing = entry.options.get(OPTION) or {}
    if not pairing:
        return None
    host = local_host(entry.data.get("host"))
    token, fingerprint = pairing.get("token"), pairing.get("fingerprint")
    if (pairing.get("host") != host or not isinstance(token, str)
            or not re.fullmatch(r"[!-~]{1,512}", token)
            or not isinstance(fingerprint, str) or not re.fullmatch(r"[a-f0-9]{64}", fingerprint)):
        return None
    return host, fingerprint, token


async def paired_post(hass, entry, pairing, path, *, body=None, reconnect=False):
    """Retry only after a proven pre-send connection failure, with the same pin.

    DIAL may wake a device, so the caller permits it only after confirming
    the TV is on. A certificate mismatch or unknown delivery is never retried.
    """
    host, fingerprint, token = pairing
    kwargs = {"token": token}
    if body is not None:
        kwargs["body"] = body
    try:
        return await request(hass, host, fingerprint, "POST", path, **kwargs)
    except ConnectionNotSent:
        if not reconnect:
            raise
        _LOGGER.warning("HTTPS-Verbindung vor Versand fehlgeschlagen; DIAL-Wiederverbindung.")
        await wake_via_dial(hass, entry)
        await asyncio.sleep(0.2)
        try:
            status, _ = await request(hass, host, fingerprint, "GET", READ_ROUTES[0], token=token)
        except HomeAssistantError as exc:
            _LOGGER.warning("HTTPS-Wiederverbindung: %s", exc)
            raise NotSent("Turnstile nach DIAL nicht erreichbar; Steuerbefehl noch nicht gesendet.") from None
        if not 200 <= status < 300:
            _LOGGER.warning("HTTPS-Wiederverbindung: Status HTTP %s; Steuerbefehl noch nicht gesendet.", status)
            raise NotSent("Turnstile-Status nach DIAL HTTP " + str(status)) from None
        return await request(hass, host, fingerprint, "POST", path, **kwargs)


async def send_command(hass, entry, action, *, reconnect=False):
    """One explicit command. Return False only if no command was dispatched.

    An HTTP acknowledgement does not prove a physical state change. Never
    replay an uncertain non-idempotent command via ADB.
    """
    if action not in COMMANDS:
        return False
    pairing = configured_pairing(entry)
    if pairing is None:
        return False
    host, fingerprint, token = pairing
    try:
        status, payload = await paired_post(hass, entry, pairing,
            "/v1/FireTV?action=" + action, reconnect=reconnect)
    except NotSent as exc:
        _LOGGER.warning("HTTPS %s: %s; sicherer ADB-Ersatzweg", action, exc)
        return False
    if 200 <= status < 300:
        _LOGGER.debug("HTTPS %s: HTTP %s, Versand bestätigt", action, status)
        return True
    if status in (401, 403, 404, 405, 501):
        _LOGGER.warning("HTTPS %s: HTTP %s; sicherer ADB-Ersatzweg", action, status)
        return False
    if status == 400 and isinstance(payload, dict) and payload.get("description") in (
            "Bad arguments supplied", "Bad arguments supplied. Please check inputs.", "Unsupported action", "UnsupportedAction"):
        _LOGGER.warning("HTTPS %s: HTTP 400 (%s); sicherer ADB-Ersatzweg", action, payload["description"])
        return False
    raise HomeAssistantError(f"HTTPS-Steuerbefehl nicht bestätigt (HTTP {status}); keine doppelte Ausführung.")


async def wake_via_dial(hass, entry):
    """Activate the remote service after explicit wake or confirmed-on reconnect."""
    pairing = configured_pairing(entry)
    if pairing is None:
        return False
    host, _, _ = pairing
    try:
        session = async_get_clientsession(hass)
        async with session.post(f"http://{host}:8009/apps/FireTVRemote",
                allow_redirects=False, timeout=aiohttp.ClientTimeout(total=5)) as response:
            response.release()
            return 200 <= response.status < 300
    except (aiohttp.ClientError, OSError, TimeoutError):
        # Wake is a discrete on request, never a power toggle.
        return False


async def send_number(hass, entry, number, *, reconnect=False):
    """Send the complete programme number via the Fire OS 8 keyboard route.

    A successful HTTP response acknowledges delivery, not a confirmed tune.
    Fall back only after a definite rejection or failure before dispatch.
    """
    if type(number) is not int or not 1 <= number <= 99999:
        raise HomeAssistantError("Ungültige Programmplatznummer.")
    pairing = configured_pairing(entry)
    if pairing is None:
        return False
    host, fingerprint, token = pairing
    try:
        status, _ = await paired_post(hass, entry, pairing, KEYBOARD,
                                  body={"text": str(number)}, reconnect=reconnect)
    except NotSent as exc:
        _LOGGER.warning("HTTPS-Programmwahl: %s; sicherer ADB-Ersatzweg", exc)
        return False
    if 200 <= status < 300:
        return True
    if status in (401, 403, 404, 405, 415, 501):
        _LOGGER.warning("HTTPS-Programmwahl: HTTP %s; sicherer ADB-Ersatzweg", status)
        return False
    raise HomeAssistantError(f"HTTPS-Programmwahl nicht bestätigt (HTTP {status}); keine doppelte Eingabe.")
