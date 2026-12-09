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
    # Accepted command, definite rejection and ambiguous delivery are distinct.
    calls.clear()
    assert await rest.send_command(None, entry, "volume_up")
    assert calls == [("POST", "/v1/FireTV?action=volume_up", {"token": "test-token"})]
    assert not await rest.send_command(None, entry, "channel_up")
    calls.clear()
    for action in ("volume_up", "volume_down", "mute", "dpad_up", "dpad_down"):
        assert await rest.send_command(None, entry, action)
    assert calls == [("POST", "/v1/FireTV?action=" + action, {"token": "test-token"})
                     for action in ("volume_up", "volume_down", "mute", "dpad_up", "dpad_down")]
    calls.clear()
    for number in (2, 12, 123, 1049):
        assert await rest.send_number(None, entry, number)
    assert calls == [("POST", rest.KEYBOARD, {"token": "test-token", "body": {"text": str(n)}})
                     for n in (2, 12, 123, 1049)]
    from fcm_rest_test.tuning import tune_verified
    mgr = types.SimpleNamespace(cancel=False, remote_number_https=AsyncMock(return_value=True),
                                command=AsyncMock(return_value="SENT"))
    result = await tune_verified(mgr, 123, "Test", None)
    assert result["sent"] and result["number"] == 123
    mgr.remote_number_https.assert_awaited_once_with(123)
    mgr.command.assert_not_awaited()
    mgr.remote_number_https.return_value = False
    await tune_verified(mgr, 12, "Test", None)
    mgr.command.assert_awaited_once()
    mgr.command.reset_mock()
    mgr.remote_number_https.side_effect = RuntimeError("uncertain")
    try: await tune_verified(mgr, 12, "Test", None)
    except RuntimeError: pass
    else: raise AssertionError("uncertain keyboard command replayed")
    mgr.command.assert_not_awaited()
    async def rejected(*args, **kwargs):
        return 403, {"description": "Request uri is unauthorized"}
    rest.request = rejected
    assert not await rest.send_command(None, entry, "mute")
    assert not await rest.send_number(None, entry, 123)
    with patch.object(rest._LOGGER, "warning") as warn:
        assert not await rest.send_command(None, entry, "dpad_up")
        assert warn.call_args.args[1:] == ("dpad_up", 403)
        assert "test-token" not in repr(warn.call_args)
    assert not await rest.send_command(None, types.SimpleNamespace(options={}), "dpad_up")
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
    # Exact on-demand DIAL + authenticated status recovery, only pre-send.
    calls.clear()
    async def reconnect_request(hass, host, fingerprint, method, path, **kwargs):
        calls.append((method, path))
        if len(calls) == 1:
            raise rest.ConnectionNotSent("connect")
        return 200, {}
    rest.request = reconnect_request
    with patch.object(rest, "wake_via_dial", AsyncMock(return_value=True)) as wake:
        assert await rest.send_command(None, entry, "volume_up", reconnect=True)
        wake.assert_awaited_once_with(None, entry)
    assert calls == [("POST", "/v1/FireTV?action=volume_up"),
                     ("GET", "/v1/FireTV/status"), ("POST", "/v1/FireTV?action=volume_up")]
    calls.clear()
    with patch.object(rest, "wake_via_dial", AsyncMock(return_value=True)) as wake:
        assert not await rest.send_command(None, entry, "volume_up")
        wake.assert_not_awaited()
    assert len(calls) == 1
    rest.request = not_sent
    with patch.object(rest, "wake_via_dial", AsyncMock(return_value=True)) as wake:
        assert not await rest.send_command(None, entry, "volume_up", reconnect=True)
        wake.assert_not_awaited()
    rest.request = original
    try: await rest.request(None, "192.168.1.2", "a"*64, "POST", "/other")
    except RuntimeError: pass
    else: raise AssertionError("unapproved request")
    from fcm_rest_test.controls import press_remote_key
    manager = types.SimpleNamespace(lock=asyncio.Lock(), remote_https=AsyncMock(return_value=True),
        command=AsyncMock(return_value="SENT"), power_state=AsyncMock(return_value="on"))
    for key in ("volume_up", "volume_down", "mute", "channel_up", "channel_down"):
        await press_remote_key(manager, key)
    assert [call.args[0] for call in manager.remote_https.await_args_list] == [
        "volume_up", "volume_down", "mute", "dpad_up", "dpad_down"]
    manager.command.assert_not_awaited()
    manager.power_state.assert_not_awaited()
    # Definite rejection or no pairing permits the original ADB fallback.
    manager.remote_https.return_value = False
    await press_remote_key(manager, "mute")
    manager.command.assert_awaited_once_with("input keyevent 164 && echo SENT")
    manager.command.reset_mock()
    manager.transport = object()
    from fcm_rest_test.controls import direct_remote_command
    await press_remote_key(manager, "channel_up")
    manager.command.assert_awaited_once_with(direct_remote_command("channel_up"))
    manager.command.reset_mock()
    manager.remote_https.side_effect = RuntimeError("uncertain")
    try: await press_remote_key(manager, "mute")
    except RuntimeError: pass
    else: raise AssertionError("ambiguous command did not fail")
    manager.command.assert_not_awaited()
    print("Pairing, command allowlist, safe fallback and no replay after uncertain delivery verified in fixture.")
asyncio.run(main())
