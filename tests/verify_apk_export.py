"""Local checks of allowlisted package paths, archive bytes and transfer contract."""
import asyncio
import hashlib
import io
import json
import sys
import types
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock

pkg = types.ModuleType("fcm_apk_test")
pkg.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components/firetv_channel_manager")]
sys.modules[pkg.__name__] = pkg
sys.modules["homeassistant"] = types.ModuleType("homeassistant")
exc = types.ModuleType("homeassistant.exceptions")
exc.HomeAssistantError = RuntimeError
sys.modules["homeassistant.exceptions"] = exc
from fcm_apk_test.apk_export import apk_paths, collect
from fcm_apk_test.transport import DirectADB
path = "/system/priv-app/Turnstile/Turnstile.apk"
out = io.BytesIO()
with zipfile.ZipFile(out, "w") as archive:
    archive.writestr("AndroidManifest.xml", b"fixture")
raw = out.getvalue()
digest = hashlib.sha256(raw).hexdigest()
for invalid in ("", "package:/data/local/tmp/a.apk", "package:/system/../a.apk", "package:/system/a.apk\npackage:/system/a.apk"):
    try: apk_paths(invalid)
    except RuntimeError: pass
    else: raise AssertionError(invalid)
assert apk_paths("package:"+path) == [path]

async def main():
    async def pull(device_path, stream, **kwargs):
        assert device_path == path
        stream.write(raw)
    transport = DirectADB(types.SimpleNamespace(), "192.168.1.2")
    transport.device = types.SimpleNamespace(available=True, stat=AsyncMock(return_value=(0,len(raw),0)),pull=pull)
    assert await transport.pull_apk(path, len(raw)) == raw
    async def command(cmd):
        if cmd == "pm path com.amazon.tv.turnstile": return "package:"+path
        if cmd == "sha256sum "+path: return digest+"  "+path
        raise AssertionError(cmd)
    async def executor(fn, *args): return fn(*args)
    manager = types.SimpleNamespace(transport=transport,lock=asyncio.Lock(),command=command,
        hass=types.SimpleNamespace(async_add_executor_job=executor))
    result = await collect(manager)
    with zipfile.ZipFile(io.BytesIO(result)) as archive:
        assert archive.read("01_Turnstile.apk") == raw
        assert json.loads(archive.read("manifest.json"))["files"][0]["sha256"] == digest
    async with manager.lock:
        try: await collect(manager)
        except RuntimeError: pass
        else: raise AssertionError("busy lock ignored")
    print("Allowlisted APK transfer and exact original bytes verified in fixture.")
asyncio.run(main())
