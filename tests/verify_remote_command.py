"""Execute the candidate shell command against controlled power/input executables."""
import asyncio
import os
import subprocess
import sys
import tempfile
import types
from pathlib import Path
from unittest.mock import AsyncMock

pkg = types.ModuleType("fcm_remote_test")
pkg.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components/firetv_channel_manager")]
sys.modules[pkg.__name__] = pkg
sys.modules["homeassistant"] = types.ModuleType("homeassistant")
exc = types.ModuleType("homeassistant.exceptions")
exc.HomeAssistantError = RuntimeError
sys.modules[exc.__name__] = exc
from fcm_remote_test.controls import direct_remote_command, press_remote_key

with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp)
    (path / "dumpsys").write_text('#!/bin/sh\nprintf "%s\\n" "$POWER_SAMPLE"\n')
    (path / "input").write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$KEY_LOG"\nexit "$KEY_RESULT"\n')
    for exe in ("dumpsys", "input"):
        (path / exe).chmod(0o755)
    log = path / "keys"
    env = {**os.environ, "PATH": tmp + ":" + os.environ["PATH"], "KEY_LOG": str(log)}
    def execute(kind, power, result=0):
        log.unlink(missing_ok=True)
        proc = subprocess.run(["sh", "-c", direct_remote_command(kind)],
            env={**env, "POWER_SAMPLE": power, "KEY_RESULT": str(result)},
            capture_output=True, text=True, timeout=5)
        return proc.stdout.splitlines(), log.read_text().splitlines() if log.exists() else []
    for kind, code in (("live_tv",170),):
        for power in ("  mWakefulness=Awake", "mWakefulness=Dreaming"):
            assert execute(kind,power) == (["SENT"], [f"keyevent {code}"])
        for power in ("", "mWakefulness=Asleep", "mWakefulness=Dozing", "mWakefulness=AwakeFake", "mWakefulness=Asleep\nmWakefulness=Awake"):
            assert execute(kind,power) == (["TV_OFF"], [])
        assert execute(kind,"mWakefulness=Awake",1) == ([], [f"keyevent {code}"])

async def check_dispatch():
    mgr = types.SimpleNamespace(transport=object(), lock=asyncio.Lock(),
        power_state=AsyncMock(), command=AsyncMock(return_value="SENT"),
        remote_https=AsyncMock(return_value=True))
    await press_remote_key(mgr,"volume_up")
    mgr.remote_https.assert_awaited_once_with("volume_up")
    mgr.command.assert_not_awaited()
    mgr.power_state.assert_not_awaited()
    mgr.remote_https.return_value=False
    try:
        await press_remote_key(mgr,"volume_down")
    except RuntimeError:
        pass
    else:
        raise AssertionError("Rejected HTTPS command did not fail")
    mgr.command.assert_not_awaited()
    mgr.power_state.assert_not_awaited()
    await press_remote_key(mgr,"live_tv")
    mgr.command.assert_awaited_once_with(direct_remote_command("live_tv"))
    mgr.command.reset_mock()
    mgr.remote_https.reset_mock()
    mgr.power_state.return_value = "on"
    await press_remote_key(mgr,"channel_up")
    await press_remote_key(mgr,"channel_down")
    assert [x.args[0] for x in mgr.command.await_args_list] == [
        "input keyevent 166 && echo SENT", "input keyevent 167 && echo SENT"]
    mgr.remote_https.assert_not_awaited()
asyncio.run(check_dispatch())
print("Explicit Live-TV and channel controls use ADB; HTTPS volume does not fall back.")
