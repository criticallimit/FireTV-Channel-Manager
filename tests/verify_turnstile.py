"""Check exact request contract and credential redaction without a physical TV."""
import asyncio
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, patch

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
        return 200, {"clientToken": "test-token"}
    rest.request = request
    pairing = await rest.finish_pairing(None, "192.168.1.2", "a"*64, "0123")
    entry = types.SimpleNamespace(data={"host": "192.168.1.2"}, options={rest.OPTION: pairing})
    assert "test-token" not in repr(await rest.inspect(None, entry))
    async def must_fail(awaitable, fragment):
        try: await awaitable
        except RuntimeError as exc:
            assert fragment in str(exc), str(exc)
        else: raise AssertionError("Expected failure")
    calls.clear()
    for action in ("volume_up", "volume_down", "mute", "sleep"):
        assert await rest.send_command(None, entry, action)
    assert len(calls) == 4 and all("body" not in c[2] for c in calls)
    calls.clear()
    for action in ("dpad_up", "dpad_down"):
        assert await rest.send_command(None, entry, action)
    assert calls == [("POST", "/v1/FireTV?action=" + action, {"token":"test-token", "body":{"keyActionType":state}})
                     for action in ("dpad_up","dpad_down") for state in ("keyDown","keyUp")]
    calls.clear()
    for n in (2,12,123,1049):
        assert await rest.send_number(None, entry, n)
    assert calls == [("POST",rest.KEYBOARD,{"token":"test-token","body":{"text":str(n)}}) for n in (2,12,123,1049)]
    async def rejected(*args, **kwargs): return 403, {}
    rest.request = rejected
    await must_fail(rest.send_command(None,entry,"volume_up"),"HTTP 403")
    await must_fail(rest.send_number(None,entry,123),"HTTP 403")
    await must_fail(rest.send_command(None,types.SimpleNamespace(options={}),"volume_up"),"Kopplung")
    calls.clear()
    async def reconnect_request(hass,host,fingerprint,method,path,**kwargs):
        calls.append((method,path))
        if len(calls)==1: raise rest.ConnectionNotSent("connect")
        return 200, {}
    rest.request = reconnect_request
    with patch.object(rest,"wake_via_dial",AsyncMock(return_value=True)) as wake:
        assert await rest.send_command(None,entry,"volume_up",reconnect=True)
        wake.assert_awaited_once()
    assert calls == [("POST","/v1/FireTV?action=volume_up"),("GET",rest.READ_ROUTES[0]),("POST","/v1/FireTV?action=volume_up")]
    calls.clear()
    async def mismatch(*args,**kwargs): raise rest.NotSent("fingerprint changed")
    rest.request = mismatch
    with patch.object(rest,"wake_via_dial",AsyncMock()) as wake:
        await must_fail(rest.send_command(None,entry,"volume_up",reconnect=True),"fingerprint")
        wake.assert_not_awaited()
    calls.clear()
    async def release_error(hass,host,fingerprint,method,path,**kwargs):
        calls.append(kwargs["body"]["keyActionType"])
        if len(calls)==2: return 500, {}
        return 200, {}
    rest.request = release_error
    await must_fail(rest.send_command(None,entry,"dpad_up"),"Loslassen HTTP 500")
    assert calls == ["keyDown","keyUp"]
    from fcm_rest_test.controls import press_remote_key
    from fcm_rest_test.tuning import tune_verified
    mgr=types.SimpleNamespace(lock=asyncio.Lock(), cancel=False, remote_https=AsyncMock(return_value=True),
        remote_number_https=AsyncMock(return_value=True), command=AsyncMock(), power_state=AsyncMock())
    for key in ("volume_up","volume_down","mute","channel_up","channel_down"):
        await press_remote_key(mgr,key)
    await tune_verified(mgr,123,"Test",None)
    mgr.remote_https.return_value=False
    mgr.remote_number_https.return_value=False
    for key in ("volume_up","volume_down","mute","channel_up","channel_down"):
        await must_fail(press_remote_key(mgr,key),"Kein ADB")
    await must_fail(tune_verified(mgr,123,"Test",None),"Kein ADB")
    mgr.command.assert_not_awaited()
    mgr.power_state.assert_not_awaited()
    rest.request=original
    print("Strict HTTPS dispatch, explicit navigation press/release, no ADB fallback, DIAL reconnect and redaction verified.")
asyncio.run(main())
