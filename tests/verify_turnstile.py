"""Check exact request contract and credential redaction without a physical TV."""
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
    report = await rest.inspect(None, entry)
    assert [c[1] for c in calls[1:]] == list(rest.READ_ROUTES)
    assert all(c[0] == "GET" and c[2]["token"] == "test-token" for c in calls[1:])
    assert "test-token" not in repr(report)
    for pin in ("123", "12345", "abcd"):
        try: await rest.finish_pairing(None, "192.168.1.2", "a"*64, pin)
        except RuntimeError: pass
        else: raise AssertionError("invalid PIN")
    try: rest.local_host("8.8.8.8")
    except RuntimeError: pass
    else: raise AssertionError("public host")
    rest.request = original
    try: await rest.request(None, "192.168.1.2", "a"*64, "POST", "/other")
    except RuntimeError: pass
    else: raise AssertionError("unapproved request")
    print("Pairing request schema, GET allowlist, private host and credential redaction verified in fixture.")
asyncio.run(main())
