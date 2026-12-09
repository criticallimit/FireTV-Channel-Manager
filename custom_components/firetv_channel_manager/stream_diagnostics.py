"""Bounded opt-in test of logical ADB streams over one existing transport."""
import asyncio
from contextlib import aclosing
from time import monotonic

from homeassistant.exceptions import HomeAssistantError
from .operations import control_access
from .playback import native_channel_event
from .tuner_diagnostics import log_command, summarize, TAGS

STREAM_SECONDS = 20
PROBE_DELAY_SECONDS = 2
STREAM_COMMAND = (
    "echo FCM_STREAM_START:$(date +%s); timeout 20 "
    "logcat -T 1 -v epoch -s tvsdk_HbbTvTisSession:I StationTuner:I 2>/dev/null; "
    "echo FCM_STREAM_EXIT:$?"
)


# Only an optional, bounded experiment. Each heartbeat is two payload bytes.
# The finite loop also ends if the client disconnects; no installed TV process.
HEARTBEAT_STREAM_COMMAND = (
    "echo FCM_STREAM_START:$(date +%s); "
    "(i=0; while [ \"$i\" -lt 20 ]; do sleep 1; echo H; i=$((i+1)); done) & hb=$!; "
    "timeout 20 logcat -T 1 -v epoch -s tvsdk_HbbTvTisSession:I StationTuner:I 2>/dev/null; "
    "rc=$?; kill \"$hb\" 2>/dev/null; wait \"$hb\" 2>/dev/null; echo FCM_STREAM_EXIT:$rc"
)


async def _inspect_device(device, *, heartbeat=False):
    # Preflight a bounded shell utility before launching the listener.
    async def shell(command):
        return await device.shell(command, transport_timeout_s=27,
                                  read_timeout_s=28, timeout_s=29)

    preflight = await shell("timeout 2 sh -c 'echo FCM_TIMEOUT_OK'")
    if "FCM_TIMEOUT_OK" not in preflight.splitlines():
        return {"supported": False, "reason": "device_timeout_unavailable"}
    start = monotonic()
    ready = asyncio.Event()
    events = []
    info = {"device_epoch": None, "stream_exit_code": None,
            "stream_elapsed_ms": None, "response_utf8_bytes": 0,
            "heartbeat_count": 0}
    stream_finished = None

    async def stream():
        nonlocal stream_finished
        buffer = b""
        try:
            async with aclosing(device.streaming_shell(
                    HEARTBEAT_STREAM_COMMAND if heartbeat else STREAM_COMMAND,
                    transport_timeout_s=27,
                    read_timeout_s=28, decode=False)) as chunks:
                async for chunk in chunks:
                    info["response_utf8_bytes"] += len(chunk)
                    lines = (buffer + chunk).split(b"\n")
                    buffer = lines.pop()
                    if len(buffer) > 32768:
                        buffer = b""
                    for raw in lines:
                        if len(raw) > 32768:
                            continue
                        line = raw.decode("utf-8", errors="replace").strip()
                        if line == "H" and heartbeat:
                            info["heartbeat_count"] += 1
                            continue
                        if line.startswith("FCM_STREAM_START:"):
                            value = line.partition(":")[2]
                            if value.isdigit() and int(value) >= 1000000000:
                                info["device_epoch"] = int(value)
                                ready.set()
                            continue
                        if line.startswith("FCM_STREAM_EXIT:"):
                            value = line.partition(":")[2]
                            if value.isdigit():
                                info["stream_exit_code"] = int(value)
                            continue
                        if info["device_epoch"] is None:
                            continue
                        for kind in ("satellite", "cable", "terrestrial"):
                            found = native_channel_event(line, kind)
                            if found:
                                stamp, event = found
                                if stamp >= info["device_epoch"] and len(events) < 80:
                                    events.append({"timestamp": stamp, "name": event["name"],
                                                   "native_number": event["number"], "reception": kind,
                                                   "received_ms": round((monotonic() - start) * 1000)})
                                break
        finally:
            stream_finished = monotonic()
            info["stream_elapsed_ms"] = round((stream_finished - start) * 1000)
            ready.set()

    async def probe():
        await ready.wait()
        if info["device_epoch"] is None:
            return {"sent": False, "reason": "stream_start_not_seen"}
        await asyncio.sleep(PROBE_DELAY_SECONDS)
        if stream_finished is not None:
            return {"sent": False, "reason": "stream_ended_before_probe"}
        before = monotonic()
        result = await shell("echo FCM_CONCURRENT_OK")
        after = monotonic()
        return {"sent": True, "acknowledged": "FCM_CONCURRENT_OK" in result.splitlines(),
                "elapsed_ms": round((after - before) * 1000),
                "completed_before_stream_end": stream_finished is None or after < stream_finished}

    tasks = (asyncio.create_task(stream()), asyncio.create_task(probe()))
    try:
        async with asyncio.timeout(34):
            results = await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise HomeAssistantError("Gemeinsamer ADB-Stream fehlgeschlagen: " +
                                     type(result).__name__)
    # Verify the same device remains usable after both logical streams end.
    after = await shell("echo FCM_AFTER_OK")
    after_ok = "FCM_AFTER_OK" in after.splitlines()
    ref = []
    reference_ok = False
    if info["device_epoch"] is not None and after_ok:
        reference = summarize(await shell(log_command(
            f"-d -t '{info['device_epoch']}.000' -v epoch " + TAGS)),
            info["device_epoch"])
        reference_ok = reference["exit_code"] == 0
        ref = reference["recent_native_events"]
    keys = ("timestamp", "name", "native_number", "reception")
    seen = [{k: item[k] for k in keys} for item in events]
    # The reference read occurs after the stream; extra later events may occur.
    return {"supported": True, "duration_seconds_requested": STREAM_SECONDS,
            "same_adb_transport": True, "heartbeat_enabled": heartbeat,
            "stream": info, "events": events,
            "concurrent_read": results[1], "after_stream_ok": after_ok,
            "reference_ok": reference_ok, "reference_events": ref,
            "all_reference_events_received": bool(ref) and reference_ok and
                all(item in seen for item in ref),
            "note": "Opt-in test only. Reference follows stream; do not switch after the test interval."}


async def inspect_event_stream(manager, *, heartbeat=False):
    transport = getattr(manager, "transport", None)
    if transport is None:
        raise HomeAssistantError("Direkte ADB-Verbindung erforderlich.")
    # Reserve existing manager and transport; no second device/TCP connection.
    # No production read or control can interleave with this explicit test.
    async with control_access(manager):
        async with transport.lock:
            try:
                if getattr(transport, "event_stream", None) is not None:
                    return {"supported": False, "reason": "production_event_stream_active"}
                async with asyncio.timeout(45):
                    await transport._connect()
                return await _inspect_device(transport.device, heartbeat=heartbeat)
            except asyncio.CancelledError:
                await transport._close()
                raise
            except Exception as exc:
                # A partially closed logical stream must never contaminate the
                # normal command path. Reconnect on the next ordinary call.
                await transport._close()
                raise HomeAssistantError("Ereignisdiagnose fehlgeschlagen: " +
                                         type(exc).__name__ + ": " +
                                         (str(exc) if isinstance(exc, HomeAssistantError) else "")) from exc
