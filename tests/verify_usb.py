"""Check retention and safety gates against candidate code, not a physical TV."""
import asyncio
import base64
import hashlib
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
newer = "HD+_channel_order_20261208110000.csv"
part = old + ".part"
raw = b",1,,id-1,ZDF HD,DAS1,1\n"
encoded = base64.b64encode(raw).decode()
digest = hashlib.sha256(raw).hexdigest()
data = {"native_original": {"path": root + original, "base64": encoded, "sha256": digest},
        "staged": {"path": root + old, "sha256": digest},
        "last_verification": {"path": root + latest, "verified": True, "same_inventory": True,
          "unique_slots": True, "differences": [], "sha256": digest, "expected_sha256": digest,
          "actual_base64": encoded, "expected_base64": encoded}}
commands = []
present = {old, original, latest, newer, part, "holiday.jpg"}
remote_digest = digest
async def command(cmd):
    commands.append(cmd)
    if cmd == "sm list-volumes public":
        return "public:8,1 mounted ABCD-1234"
    if cmd.startswith("ls -1A"):
        return "\n".join(sorted(present) + ["FCM_USB_LIST_END"])
    if cmd.endswith("echo FCM_USB_DELETED"):
        for name in tuple(present):
            if ("rm -f " + __import__("shlex").quote(root+name) + " &&") in cmd:
                present.remove(name)
                return "FCM_USB_DELETED"
        return ""
    if "sha256sum" in cmd:
        return remote_digest + "  " + root+latest
    raise AssertionError(cmd)
manager = types.SimpleNamespace(lock=asyncio.Lock(), store=types.SimpleNamespace(async_load=AsyncMock(return_value=data)), command=command,cancel=False)
async def test():
    global remote_digest
    action = usb["usb_action"]
    result = await action(manager, "list")
    assert result["current"] == root+latest
    assert {e["name"] for e in result["entries"] if e["deletable"]} == {old, original, newer, part}
    result = await action(manager, "cleanup")
    assert set(result["candidates"]) == {root+n for n in (old,original,newer,part)}
    for path in (root+latest,root+"holiday.jpg",root+"../"+old):
        try: await action(manager, "delete", path=path, confirm=True)
        except RuntimeError: pass
        else: raise AssertionError("protected path accepted")
    remote_digest = "0"*64
    try: await action(manager, "cleanup", confirm=True)
    except RuntimeError: pass
    else: raise AssertionError("wrong remote digest accepted")
    remote_digest = digest
    data["native_original"]["sha256"] = "0"*64
    try: await action(manager, "cleanup", confirm=True)
    except RuntimeError: pass
    else: raise AssertionError("wrong original digest accepted")
    data["native_original"]["sha256"] = digest
    async with manager.lock:
        try: await action(manager, "cleanup", confirm=True)
        except RuntimeError: pass
        else: raise AssertionError("busy lock ignored")
    assert not any("rm -f" in c for c in commands)
    async with manager.lock:
        assert await usb["cleanup_after_verified_sync"](manager) == 4
    assert present == {latest, "holiday.jpg"}
    assert data["native_original"]["base64"] == encoded
asyncio.run(test())
print("Only verified current HD+ export retained; local backup, foreign file and safety gates verified.")
