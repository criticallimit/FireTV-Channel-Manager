"""Check exact pairing and command contracts without a physical TV."""
import asyncio
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock

pkg = types.ModuleType("fcm_rest_test")
pkg.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components/firetv_channel_manager")]
sys.modules[pkg.__name__] = pkg
for name in ("homeassistant", "homeassistant.helpers"):
    sys.modules[name] = types.ModuleType(name)
exc = types.ModuleType("homeassistant.exceptions")
exc.HomeAssistantError = RuntimeError
sys.modules[exc.__name__] = exc
client = types.ModuleType("homeassistant.helpers.aiohttp_client")
client.async_get_clientsession = lambda hass: None
sys.modules[client.__name__] = client
from fcm_rest_test import turnstile as rest

async def main():
    original = rest.request
    calls = []
    async def request(hass, host, fingerprint, method, path, **kwargs):
        calls.append((method, path, kwargs))
        if path == rest.VERIFY:
            return 200, {"description": "test-token"}
        return 200, {"powerSupport": True, "clientToken": "test-token", "message": "test-token"}
    rest.request = request
    pairing = await rest.finish_pairing(None, "192.168.1.2", "a"*64, "0123")
    assert calls == [("POST", rest.VERIFY, {"body": {"pin": "0123"}})]
    entry = types.SimpleNamespace(data={"host": "192.168.1.2"}, options={rest.OPTION: pairing})
    for pin in ("123", "12345", "abcd"):
        try: await rest.finish_pairing(None, "192.168.1.2", "a"*64, pin)
        except RuntimeError: pass
        else: raise AssertionError("invalid PIN")
    try: rest.local_host("8.8.8.8")
    except RuntimeError: pass
    else: raise AssertionError("public host")
    # Accepted command, definite rejection and ambiguous delivery are distinct.
    calls.clear()
    for action in ("volume_up", "volume_down", "mute"):
        assert await rest.send_command(None, entry, action)
    assert calls == [("POST", "/v1/FireTV?action=" + action, {"token": "test-token"})
                     for action in ("volume_up", "volume_down", "mute")]
    assert not await rest.send_command(None, entry, "channel_up")
    async def rejected(*args, **kwargs):
        return 403, {"description": "Request uri is unauthorized"}
    rest.request = rejected
    assert not await rest.send_command(None, entry, "mute")
    async def uncertain(*args, **kwargs):
        raise RuntimeError("timeout after send")
    rest.request = uncertain
    try: await rest.send_command(None, entry, "mute")
    except RuntimeError: pass
    else: raise AssertionError("ambiguous request swallowed")
    async def not_sent(*args, **kwargs):
        raise rest.NotSent("connect")
    rest.request = not_sent
    assert not await rest.send_command(None, entry, "sleep")
    rest.request = original
    for method, route in (("POST", "/other"), ("GET", "/v1/FireTV/status"),
                          ("GET", "/v1/FireTV/properties"), ("GET", rest.VERIFY)):
        try: await rest.request(None, "192.168.1.2", "a"*64, method, route)
        except RuntimeError as exc:
            assert "Unsupported Turnstile request" in str(exc)
        else: raise AssertionError("unapproved request")
    assert not hasattr(rest, "inspect")
    assert not hasattr(rest, "READ_ROUTES")
    from fcm_rest_test.controls import press_remote_key
    manager = types.SimpleNamespace(lock=asyncio.Lock(), remote_https=AsyncMock(return_value=True),
        command=AsyncMock(return_value="SENT"), power_state=AsyncMock(return_value="on"))
    for action in ("volume_up", "volume_down", "mute"):
        await press_remote_key(manager, action)
    manager.command.assert_not_awaited()
    manager.power_state.assert_not_awaited()
    manager.remote_https.return_value = False
    for action in ("volume_up", "volume_down", "mute"):
        try: await press_remote_key(manager, action)
        except RuntimeError as exc: assert "Kein ADB-Ersatzbefehl" in str(exc)
        else: raise AssertionError("rejected HTTPS did not fail")
    manager.remote_https.side_effect = RuntimeError("uncertain")
    for action in ("volume_up", "volume_down", "mute"):
        try: await press_remote_key(manager, action)
        except RuntimeError: pass
        else: raise AssertionError("ambiguous command did not fail")
    del manager.remote_https
    for action in ("volume_up", "volume_down", "mute"):
        try: await press_remote_key(manager, action)
        except RuntimeError: pass
        else: raise AssertionError("missing HTTPS did not fail")
    manager.command.assert_not_awaited()
    manager.power_state.assert_not_awaited()
    print("Pairing, exact audio HTTPS commands and no ADB read or fallback on success, rejection, uncertainty or missing pairing verified.")
asyncio.run(main())
