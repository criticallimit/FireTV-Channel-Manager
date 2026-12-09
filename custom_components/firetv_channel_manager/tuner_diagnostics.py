"""Explicit, read-only log comparison; never used by routine polling."""
from time import monotonic
import re

from homeassistant.exceptions import HomeAssistantError
from .operations import control_access
from .playback import NATIVE_EVENT, EVENT, native_channel_event

WINDOW_SECONDS = 180
TAGS = "-s tvsdk_HbbTvTisSession:I StationTuner:I"
MATCH = "tvsdk_HbbTvTisSession.*onChannelChanged|StationTuner.*Tune to|^FCM_LOG_EXIT:[0-9]+$"


def log_command(options):
    # The exit marker comes from logcat, not grep/tail. No buffer is cleared.
    return ("(logcat " + options + " 2>&1; echo FCM_LOG_EXIT:$?) "
            "| grep -E '" + MATCH + "' | tail -n 81")


def summarize(raw, since):
    events = []
    requests = []
    for line in raw.splitlines():
        for kind in ("satellite", "cable", "terrestrial"):
            found = native_channel_event(line, kind)
            if found:
                stamp, event = found
                events.append({"timestamp": stamp, "name": event["name"], "native_number": event["number"],
                               "reception": kind})
                break
        else:
            match = EVENT.fullmatch(line)
            if match:
                requests.append({"timestamp": float(match[1]), "name": match[3]})
    exits = re.findall(r"(?m)^FCM_LOG_EXIT:(\d+)$", raw)
    recent = [item for item in events if item["timestamp"] >= since]
    return {"exit_code": int(exits[0]) if len(exits) == 1 else None,
            "native_events": len(events), "recent_native_events": recent,
            "latest_native": max(events, key=lambda item: item["timestamp"]) if events else None,
            "latest_station_tuner_request": max(requests, key=lambda item: item["timestamp"]) if requests else None}


async def inspect_tuner_log(manager):
    # Respect the existing exclusive ADB path; no second transport or persistent stream.
    async with control_access(manager):
        clock = (await manager.command("date +%s")).strip()
        if not clock.isdigit() or int(clock) < 1000000000:
            raise HomeAssistantError("TV-Zeit für Logvergleich nicht verfügbar.")
        since = int(clock) - WINDOW_SECONDS
        options = {
            "short_global_3000": "-d -t 3000 -v epoch",
            "retained_reference": "-d -v epoch",
            "native_tags": "-d -v epoch " + TAGS,
            "native_tags_epoch_window": f"-d -t '{since}.000' -v epoch " + TAGS,
        }
        reports = {}
        # A local timestamp variant is useful on firmware that rejects epoch input.
        # Validate the device's own formatted time before inserting it in a command.
        local = (await manager.command(f"date -d '@{since}' '+%m-%d %H:%M:%S.000'")).strip()
        if re.fullmatch(r"\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}", local):
            options["native_tags_local_window"] = f"-d -t '{local}' -v epoch " + TAGS
        else:
            reports["native_tags_local_window"] = {"supported": False, "reason": "device_date_format_unavailable"}
        for label, args in options.items():
            start = monotonic()
            raw = await manager.command(log_command(args))
            reports[label] = {**summarize(raw, since),
                              "elapsed_ms": round((monotonic() - start) * 1000),
                              "response_utf8_bytes": len(raw.encode("utf-8", errors="replace"))}
        reference = reports["retained_reference"]
        for label, result in reports.items():
            if label == "retained_reference" or "exit_code" not in result:
                continue
            result["matches_reference_recent_events"] = (
                result["exit_code"] == reference["exit_code"] == 0
                and result["recent_native_events"] == reference["recent_native_events"])
        current = getattr(manager, "playback_report", {}) or {}
        return {"device_epoch": int(clock), "window_seconds": WINDOW_SECONDS,
                "sensor": {key: current.get(key) for key in ("name", "number", "status")},
                "reports": reports,
                "note": "Sequential samples; keep channel unchanged. Empty reference is not proof of event coverage."}
