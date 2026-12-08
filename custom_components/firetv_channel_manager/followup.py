"""Bounded follow-up of explicit TV control, without optimistic states."""

def position(report):
    report = report or {}
    return (report.get("status"), report.get("name"), report.get("number"))


def confirmed(report, baseline, expected_number=None):
    report = report or {}
    status = report.get("status")
    if status in (None, "busy", "unknown", "unknown_channel", "unavailable"):
        return False
    if expected_number is not None:
        return status == "live_tv" and report.get("number") == expected_number
    return position(report) != baseline


def immediate_report(previous, report):
    """Only publish early on a real position/status change; clear old EPG."""
    if position(previous) == position(report):
        return None
    return {**report, "programme": None}


def observed_power(report):
    """Only explicit playback observations establish the switch state."""
    status = (report or {}).get("status")
    if status == "off":
        return False
    if status in ("live_tv", "unknown_channel", "not_live_tv", "not_broadcast"):
        return True
    return None
