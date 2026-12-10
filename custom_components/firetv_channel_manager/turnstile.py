"""Opt-in local PIN pairing and HTTPS remote commands."""
import asyncio
import hashlib
import ipaddress
import json
import re
import ssl

import aiohttp
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

OPTION = "turnstile_pairing"
API_KEY = "0987654321"
DISPLAY = "/v1/FireTV/pin/display"
VERIFY = "/v1/FireTV/pin/verify"
COMMANDS = frozenset(("volume_up", "volume_down", "mute", "sleep"))
COMMAND_PATHS = frozenset("/v1/FireTV?action=" + action for action in COMMANDS)


class PairingError(HomeAssistantError):
    """Safe, translated pairing failure stage; never includes credentials."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class NotSent(HomeAssistantError):
    """Connection failed before sending a command."""


class ServiceUnavailable(NotSent):
    """TCP connection failed before dispatch; remote activation may help."""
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
    if (method, path) not in {("POST", DISPLAY), ("POST", VERIFY)} | {("POST", p) for p in COMMAND_PATHS}:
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
    except (aiohttp.ClientConnectorSSLError, aiohttp.ServerFingerprintMismatch) as exc:
        raise NotSent("Turnstile TLS verification failed: " + type(exc).__name__) from None
    except aiohttp.ClientConnectorError as exc:
        raise ServiceUnavailable("Turnstile connection failed before request: " + type(exc).__name__) from None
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
    try:
        fingerprint = await discover_certificate(host)
    except HomeAssistantError:
        raise PairingError("turnstile_tls") from None
    try:
        status, _ = await request(hass, host, fingerprint, "POST", DISPLAY,
                                  body={"friendlyName": "Home Assistant Fire TV Manager"})
    except NotSent:
        raise PairingError("turnstile_pin_connect") from None
    except HomeAssistantError:
        raise PairingError("turnstile_pin_request") from None
    if not 200 <= status < 300:
        raise PairingError("turnstile_pin_http_" + str(status) if status in (401, 403, 404, 503) else "turnstile_pin_rejected")
    return fingerprint


async def finish_pairing(hass, host, fingerprint, pin):
    if not isinstance(pin, str) or not re.fullmatch(r"[0-9]{4}", pin):
        raise HomeAssistantError("Invalid PIN.")
    status, payload = await request(hass, host, fingerprint, "POST", VERIFY, body={"pin": pin})
    token = payload.get("description") if isinstance(payload, dict) else None
    if not 200 <= status < 300 or not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,512}", token):
        raise HomeAssistantError("PIN verification rejected.")
    return {"host": local_host(host), "fingerprint": fingerprint, "token": token}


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


async def send_command(hass, entry, action):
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
        status, payload = await request(hass, host, fingerprint, "POST",
            "/v1/FireTV?action=" + action, token=token)
    except ServiceUnavailable:
        # Only audio, explicitly requested by the user. Never wake on background
        # polling or retry sleep, certificate failures or ambiguous dispatch.
        if action not in ("volume_up", "volume_down", "mute"):
            return False
        if not await wake_via_dial(hass, entry):
            return False
        # DIAL acknowledgement is not proof of readiness; one bounded attempt.
        await asyncio.sleep(1)
        try:
            status, payload = await request(hass, host, fingerprint, "POST",
                "/v1/FireTV?action=" + action, token=token)
        except NotSent:
            return False
    except NotSent:
        return False
    if 200 <= status < 300:
        return True
    if status in (401, 403, 404, 405, 501):
        return False
    if status == 400 and isinstance(payload, dict) and payload.get("description") in (
            "Bad arguments supplied", "Unsupported action", "UnsupportedAction"):
        return False
    raise HomeAssistantError(f"HTTPS-Steuerbefehl nicht bestätigt (HTTP {status}); keine doppelte Ausführung.")


async def wake_via_dial(hass, entry):
    """The documented remote activation POST, only after explicit user wake."""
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
