"""In-memory traffic counters. No I/O, raw command storage, or payload logging."""
from datetime import datetime, timezone
from time import monotonic

CATEGORIES = ("playback_regular", "playback_history_or_diagnostic", "power_status", "other")
COUNTERS = ("attempts", "shell_calls", "succeeded", "failed", "cancelled",
            "command_utf8_bytes", "response_utf8_bytes", "elapsed_ms")


def category(command):
    if command.startswith("echo FCM_POWER;") and "logcat" not in command:
        return "power_status"
    if command.startswith("echo FCM_POWER;"):
        return ("playback_regular" if ("logcat -d -t 3000 -v epoch" in command
                or ("logcat -d -t '" in command and "tvsdk_HbbTvTisSession:I" in command))
                else "playback_history_or_diagnostic")
    if command in ("dumpsys power", "dumpsys power | grep -E 'mWakefulness=' | head -n 4"):
        return "power_status"
    return "other"


class TrafficCounters:
    def __init__(self):
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.started = monotonic()
        self.counts = {key: dict.fromkeys(COUNTERS, 0) for key in CATEGORIES}
        self.errors = {"connect": {}, "shell": {}}

    def record_error(self, stage, exc):
        # Exception class only, no message, addresses, payload or credentials.
        types = self.errors[stage]
        name = type(exc).__name__
        if name not in types and len(types) >= 16:
            name = "Other"
        types[name] = types.get(name, 0) + 1

    def begin(self, command):
        key = category(command)
        self.counts[key]["attempts"] += 1
        return key, monotonic()

    def shell_started(self, measurement, command):
        row = self.counts[measurement[0]]
        row["shell_calls"] += 1
        row["command_utf8_bytes"] += len(command.encode("utf-8", errors="replace"))

    def finish(self, measurement, outcome, response):
        key, start = measurement
        row = self.counts[key]
        row[outcome] += 1
        row["elapsed_ms"] += max(0, round((monotonic() - start) * 1000))
        if isinstance(response, str):
            row["response_utf8_bytes"] += len(response.encode("utf-8", errors="replace"))
        elif isinstance(response, bytes):
            row["response_utf8_bytes"] += len(response)

    def snapshot(self):
        categories = {key: dict(row) for key, row in self.counts.items()}
        totals = {key: sum(row[key] for row in categories.values()) for key in COUNTERS}
        for row in (*categories.values(), totals):
            row["in_progress"] = row["attempts"] - row["succeeded"] - row["failed"] - row["cancelled"]
        return {"since_utc": self.started_at, "elapsed_seconds": round(monotonic() - self.started, 1),
                "scope": "direct_adb_shell_and_local_epg", "byte_unit": "utf8_application_payload_estimate",
                "totals": totals, "categories": categories,
                "error_types_by_stage": {stage: dict(counts) for stage, counts in self.errors.items()}}
