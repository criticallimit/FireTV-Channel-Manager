"""Compare actual tagged baseline and candidate. No device performance claim."""
import asyncio
import base64
import csv
import hashlib
import io
import random
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock

root = Path(__file__).resolve().parents[1]
package = types.ModuleType("fcm_verify")
package.__path__ = [str(root / "custom_components/firetv_channel_manager")]
sys.modules[package.__name__] = package
ha = types.ModuleType("homeassistant")
exc = types.ModuleType("homeassistant.exceptions")
exc.HomeAssistantError = RuntimeError
sys.modules["homeassistant"] = ha
sys.modules["homeassistant.exceptions"] = exc
from fcm_verify import guide_sync as new
from fcm_verify import tuning

old = types.ModuleType("old_guide")
source = subprocess.check_output(["git", "show", "89211e8d9bade1509f00af878f92267aaa45ab23:custom_components/firetv_channel_manager/guide_sync.py"], cwd=root, text=True)
exec(compile(source, "tagged-baseline", "exec"), old.__dict__)

names = ["Das Erste HD", "ZDF HD", "VOX HD", "VOX", "BR Fernsehen Süd HD",
         "BR Fernsehen Nord HD", "WDR HD Duisburg", "SWR BW HD", "hr-fernsehen HD",
         "Radio Bremen TV", "ProSieben Maxx", "Euronews", "ZDF HD"]
queries = ["ARD", "ZDF", "VOX", "BR", "WDR", "SWR", "hr", "Radio Bremen",
           "ProSieben Maxx", "Euronews", "missing", "VOX", "NDR", "SR Fernsehen"]
rng = random.Random(42)
for n in (13, 1049):
    names_full = names + ["Station " + str(i) for i in range(n - len(names))]
    slots = rng.sample(range(1, n * 3 + 1), n)
    rows = [["", str(slot), "", "id-" + str(i), name, "DAS1", "1"]
            for i, (slot, name) in enumerate(zip(slots, names_full))]
    rng.shuffle(rows)
    for count in (1, 10, 50):
        guide = [{"name": name} for name in (queries + names_full)[:count]]
        before = old.build_preview(rows, guide)
        after = new.build_preview(rows, guide)
        assert before == after, (n, count)
        for channel in guide:
            assert old.build_preview(rows, [channel])[0] == new.select_stations(rows, [channel])[0]
    # Check same source bytes produce precisely the same native candidate.
    buffer = io.StringIO(newline="")
    csv.writer(buffer, lineterminator="\n").writerows(rows)
    raw = buffer.getvalue().encode()
    assert old.native_candidate(raw, before[2]) == new.native_candidate(raw, after[2])

# Exercise actual prepare() in both versions using the same byte sequence.
async def verify_transfer():
    path = "/storage/ABCD-1234/HD+_channel_order_20261208200000.csv"
    raw = b",1,,id-1,ZDF HD,DAS1,1\n,2,,id-2,VOX HD,DAS1,1\n"
    digest = hashlib.sha256(raw).hexdigest()
    async def run(module, reuse):
        commands, state = [], {}
        async def command(cmd):
            commands.append(cmd)
            if cmd == "sm list-volumes public": return "public:8,1 mounted ABCD-1234"
            if cmd.startswith("ls -1 "): return path.rsplit("/", 1)[1]
            if cmd.startswith("wc -c"): return str(len(raw))
            if cmd.startswith("dd if="): return base64.b64encode(raw).decode()
            if cmd.startswith("sha256sum"): return digest + "  " + path
            raise AssertionError(cmd)
        async def load(): return dict(state)
        async def save(data): state.update(data)
        services = types.SimpleNamespace(has_service=lambda *a: True,
            async_call=AsyncMock(return_value={"order":["zdf"], "channels":[{"id":"zdf","name":"ZDF"}]}))
        manager = types.SimpleNamespace(hass=types.SimpleNamespace(services=services),
            store=types.SimpleNamespace(async_load=load,async_save=save),cancel=False,command=command)
        kwargs = {"source_raw": raw} if reuse else {}
        await module.prepare(manager,notify=False,source_path=path,**kwargs)
        return commands, state["guide_preview"]
    a, expected = await run(old, False)
    b, actual = await run(new, True)
    assert expected == actual
    assert len([c for c in a if c.startswith("dd if=")]) == 1
    assert not any(c.startswith("dd if=") or c.startswith("wc -c") for c in b)
    assert any(c.startswith("sha256sum") for c in b)
    print("Identical preview; redundant transfer removed, remote SHA-256 retained.")

asyncio.run(verify_transfer())
print("Tagged baseline and candidate: identical channel selection, ordering and native CSV output.")
