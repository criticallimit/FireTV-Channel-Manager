"""Research-only resource baseline using real HA Core, ADB/TCP and synthetic CSV.

No user data, TV hardware, timing-based CI pass/fail thresholds or runtime
instrumentation. CPU time is for the local process, including HA and the
simulated peer. Tracemalloc tracks Python allocations, not process RSS.
"""
import asyncio
import base64
import cProfile
import csv
import gc
import hashlib
import io
import json
import pstats
import sys
import time
import tracemalloc

from ha_core_runtime import session, eventually

COUNT = 80


def fixture(count):
    rows = [["", str(i), "", "fixture-" + str(i),
             {2: "ZDF HD", 3: "RTL HD", 8: "VOX HD", 9: "arte HD"}.get(i, f"Synthetic {i} HD"),
             "DAS1", "1"] for i in range(1, count+1)]
    buf = io.StringIO(newline="")
    csv.writer(buf).writerows(rows)
    raw = buf.getvalue().encode()
    digest = hashlib.sha256(raw).hexdigest()
    return {"staged": {"sha256": digest}, "last_verification": {
        "verified": True, "sha256": digest, "expected_sha256": digest,
        "actual_base64": base64.b64encode(raw).decode()}}


async def measure(count, standby):
    async with session(standby=standby, stored_data=fixture(count)) as (
            hass, entry, tv, transport, c, changes, calls):
        if not standby:
            await eventually(lambda: c.event_policy.ready and c.event_refresh.task is not None
                             and c.event_refresh.task.done())

        async def batch(n):
            before = tv.snapshots
            for _ in range(n):
                tv.t += 1
                await c.async_refresh()
                assert c.last_update_success, c.last_exception
                assert c.data["status"] == ("off" if standby else "live_tv"), c.data
                if not standby:
                    assert c.data["number"] == 2, c.data
                # Do not measure the test harness' unbounded history.
                changes.clear()
                calls.clear()
                await asyncio.sleep(0)
            assert tv.snapshots - before == n, (tv.snapshots, before, n)

        await batch(10)
        gc.collect()
        before = transport.traffic.snapshot()
        start_cpu, start_wall = time.process_time(), time.perf_counter()
        await batch(COUNT)
        cpu, wall = time.process_time()-start_cpu, time.perf_counter()-start_wall
        after = transport.traffic.snapshot()
        profiler = cProfile.Profile(timer=time.process_time)
        profiler.enable()
        await batch(COUNT)
        profiler.disable()
        stats = pstats.Stats(profiler)
        hotspots = []
        for (file, line, name), (primitive, total, own, cumulative, callers) in stats.stats.items():
            if "/fcm-package/" in file or "/firetv_channel_manager/" in file:
                hotspots.append({"function": name, "file": file.rsplit("/", 1)[-1],
                                 "calls": total, "own_cpu_ms": round(own*1000,3),
                                 "cumulative_cpu_ms": round(cumulative*1000,3)})
        hotspots.sort(key=lambda x:x["own_cpu_ms"], reverse=True)
        measured = [x for x in hotspots if x["function"] in
                    ("verified_rows", "mapped_programme", "read", "select_programme")]
        # Separate allocation measurement so tracemalloc overhead cannot
        # contaminate the CPU baseline. Collect after each fixed-size window.
        tracemalloc.start()
        try:
            gc.collect()
            base, _ = tracemalloc.get_traced_memory()
            retained = []
            for _ in range(3):
                await batch(COUNT)
                gc.collect()
                current, peak = tracemalloc.get_traced_memory()
                retained.append(current-base)
        finally:
            tracemalloc.stop()
        # The warm allocation windows exclude memory already allocated
        # before tracemalloc.start(). Count the retained cache separately,
        # including its immutable rows and encoded-content signature.
        def deep_size(value, seen):
            if id(value) in seen:
                return 0
            seen.add(id(value))
            size = sys.getsizeof(value)
            if isinstance(value, dict):
                size += sum(deep_size(k,seen)+deep_size(v,seen) for k,v in value.items())
            elif isinstance(value,(tuple,list,set)):
                size += sum(deep_size(x,seen) for x in value)
            return size
        cache = getattr(c.reader,"list_cache",None)
        retained_cache_bytes = deep_size(vars(cache),set()) if cache is not None else 0
        result = {
            "retained_cache_estimated_bytes": retained_cache_bytes,
            "fixture_channels": count, "mode": "standby" if standby else "live_tv",
            "snapshots_per_cpu_window": COUNT,
            "process_cpu_ms_per_snapshot": round(cpu*1000/COUNT,4),
            "wall_ms_per_snapshot": round(wall*1000/COUNT,4),
            "outbound_bytes_per_snapshot": (after["totals"]["command_utf8_bytes"] -
                                            before["totals"]["command_utf8_bytes"])/COUNT,
            "inbound_bytes_per_snapshot": (after["totals"]["response_utf8_bytes"] -
                                           before["totals"]["response_utf8_bytes"])/COUNT,
            "profile": measured,
            "top_own_cpu": hotspots[:10],
            "traced_retained_delta_bytes_after_80_160_240": retained,
            "traced_peak_delta_bytes": peak-base,
            "event_buffer_sizes": [len(c.event_policy.seen),len(c.event_policy.tuner)],
        }
        print("RESOURCE_BASELINE " + json.dumps(result,sort_keys=True),flush=True)


async def main():
    for count, standby in ((10,False),(1049,False),(1049,True)):
        await measure(count,standby)


if __name__ == "__main__":
    asyncio.run(main())
