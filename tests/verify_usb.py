"""USB policy checks against the actual candidate module; no physical-TV claim."""
import asyncio
import runpy
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock

ha = types.ModuleType("homeassistant")
exc = types.ModuleType("homeassistant.exceptions")
exc.HomeAssistantError = RuntimeError
sys.modules["homeassistant"] = ha
sys.modules["homeassistant.exceptions"] = exc
usb = runpy.run_path(str(Path(__file__).resolve().parents[1] / "custom_components/firetv_channel_manager/usb.py"))
root = "/storage/ABCD-1234/"
old = "HD+_channel_order_20261208080000.csv"
original = "HD+_channel_order_20261208090000.csv"
latest = "HD+_channel_order_20261208100000.csv"
part = old + ".part"
data = {"native_original": {"path": root + original}}
commands = []
async def command(cmd):
    commands.append(cmd)
    if cmd == "sm list-volumes public":
        return "public:8,1 mounted ABCD-1234"
    if cmd.startswith("ls -1A"):
        return "\n".join([old, original, latest, part, "holiday.jpg", "FCM_USB_LIST_END"])
    if cmd.endswith("echo FCM_USB_DELETED"):
        return "FCM_USB_DELETED"
    raise AssertionError(cmd)
manager = types.SimpleNamespace(lock=asyncio.Lock(), store=types.SimpleNamespace(async_load=AsyncMock(return_value=data)), command=command)
async def test():
    action = usb["usb_action"]
    result = await action(manager, "list")
    assert {e["name"] for e in result["entries"] if e["deletable"]} == {old, part}
    result = await action(manager, "cleanup")
    assert set(result["candidates"]) == {root+old, root+part}
    assert not any("rm -f" in c for c in commands)
    for path in (root+original,root+latest,root+"holiday.jpg",root+"../"+old):
        try:
            await action(manager, "delete", path=path, confirm=True)
        except RuntimeError:
            pass
        else:
            raise AssertionError("protected path accepted")
    assert not any("rm -f" in c for c in commands)
    result = await action(manager, "delete", path=root+old, confirm=True)
    assert result["deleted"] == [root+old]
    assert sum("rm -f" in c for c in commands) == 1
    async with manager.lock:
        try:
            await action(manager, "cleanup", confirm=True)
        except RuntimeError:
            pass
        else:
            raise AssertionError("busy lock ignored")
    assert sum("rm -f" in c for c in commands) == 1
asyncio.run(test())
print("USB selection, preview, protected files and busy lock verified.")
