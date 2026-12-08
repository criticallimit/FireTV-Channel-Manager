"""Tune via tested numeric remote input, using only verified export data."""
import asyncio
import base64
import csv
import hashlib
import io
import re
import uuid

from homeassistant.exceptions import HomeAssistantError
from .guide_sync import build_preview, normalized


def resolve_guide_id(payload, channel_id):
    """Main channels use raw IDs; personal channels use country-prefixed IDs."""
    channels = [item for item in payload.get("channels", [])
                if isinstance(item, dict) and isinstance(item.get("id"), str)]
    # For older/raw XMLTV catalogues the exact ID is already canonical.
    matches = [item for item in channels if item["id"] == channel_id]
    if not matches and ":" not in channel_id:
        country = payload.get("country")
        if not country:
            countries = payload.get("countries", [])
            if len(countries) == 1:
                country = countries[0]
        if isinstance(country, str) and country:
            canonical = country + ":" + channel_id
            matches = [item for item in channels if item["id"] == canonical]
    # The catalogue contains all supported channels; personal order is not
    # a restriction for tuning main channels. Never guess across countries.
    if len(matches) != 1 or not isinstance(matches[0].get("name"), str) or not matches[0]["name"].strip():
        raise HomeAssistantError("Sender nicht eindeutig im TV-Guide-Senderkatalog.")
    return matches[0]


def verified_rows(data):
    verification = data.get("last_verification") or {}
    staged = data.get("staged") or {}
    if not verification.get("verified") or verification.get("expected_sha256") != staged.get("sha256"):
        raise HomeAssistantError("Keine aktuelle verifizierte Senderliste. Bitte TV Guide synchronisieren.")
    trace = data.get("import_trace") or {}
    if (trace.get("sha256") == staged.get("sha256") and trace.get("status") != "completed"
            and (trace.get("captured") or trace.get("created") or "") > (verification.get("created") or "")):
        raise HomeAssistantError("Senderimport nicht eindeutig abgeschlossen.")
    try:
        raw = base64.b64decode(verification["actual_base64"], validate=True)
        if hashlib.sha256(raw).hexdigest() != verification["sha256"]:
            raise ValueError("checksum")
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True))
    except (KeyError, ValueError, csv.Error) as exc:
        raise HomeAssistantError("Verifizierte Senderliste ungültig.") from exc
    if not rows or any(len(row) != 7 or not row[1].isdigit() or int(row[1]) < 1 or not row[3] or not row[4] for row in rows):
        raise HomeAssistantError("Verifizierte Senderliste ungültig.")
    if len({int(row[1]) for row in rows}) != len(rows):
        raise HomeAssistantError("Verifizierte Senderliste enthält doppelte Programmplätze.")
    return rows


def resolve_channel(data, guide_channel):
    rows = verified_rows(data)
    chosen, _, _ = build_preview(rows, [guide_channel])
    if len(chosen) != 1:
        raise HomeAssistantError("Sender ist in der verifizierten TV-Liste nicht zugeordnet.")
    row = rows[chosen[0]]
    return int(row[1]), row[4]


def numeric_command(number):
    if type(number) is not int or not 1 <= number <= 99999:
        raise HomeAssistantError("Ungültige Programmplatznummer.")
    return "; sleep 0.15; ".join("input keyevent KEYCODE_" + digit for digit in str(number))


def parse_tuner_log(raw):
    # The Vewd native tuner logs both name and number on the same line.
    matches = re.findall(r"(?m)^([0-9]+)\t([^\r\n]+)$", raw)
    return (int(matches[-1][0]), matches[-1][1]) if matches else None


async def tune_channel(manager, channel_id):
    if manager.lock.locked():
        raise HomeAssistantError("Senderverwaltung läuft bereits.")
    async with manager.lock:
        manager.cancel = False
        data = await manager.store.async_load() or {}
        payload = await manager.hass.services.async_call(
            "tv_guide", "get_personal_channels", {}, blocking=True, return_response=True
        )
        guide_channel = resolve_guide_id(payload, channel_id)
        number, name = resolve_channel(data, guide_channel)
        return await tune_verified(manager, number, name, channel_id)


async def tune_number(manager, number):
    """Direct programme number, validated against the last verified export."""
    numeric_command(number)
    if manager.lock.locked():
        raise HomeAssistantError("Senderverwaltung läuft bereits.")
    async with manager.lock:
        manager.cancel = False
        rows = verified_rows(await manager.store.async_load() or {})
        matches = [row for row in rows if int(row[1]) == number]
        if len(matches) != 1:
            raise HomeAssistantError("Programmplatz nicht in der verifizierten Senderliste.")
        return await tune_verified(manager, number, matches[0][4], None)


def fast_tune_command(number, marker):
    """Check power and foreground activity before sending any key, in one ADB call."""
    if not re.fullmatch(r"FCM_[a-f0-9]{32}", marker):
        raise ValueError("Invalid log marker")
    keys = " && sleep 0.15 && ".join("input keyevent KEYCODE_" + d for d in str(number))
    numeric_command(number)
    return (
        "if ! dumpsys power | grep -qE 'mWakefulness=(Awake|Dreaming)'; then echo TV_OFF; "
        "elif ! dumpsys activity activities | grep -E 'mResumedActivity|topResumedActivity' "
        "| grep -qE 'com\\.amazon\\.tv\\.livetv/\\.TvChannelsPlayerActivity(Alias)?([[:space:]}]|$)'; "
        "then echo NOT_LIVE_TV; else log -t FireTVChannelManager " + marker
        + " && " + keys + " && echo SENT; fi"
    )


def fresh_tuner_command(marker):
    if not re.fullmatch(r"FCM_[a-f0-9]{32}", marker):
        raise ValueError("Invalid log marker")
    # Use standard Android shell grep/sed, not awk (which is absent on some Fire OS builds).
    # Output only the marker and concise name/number pairs, not entire verbose tuner records.
    return (
        "logcat -d -v brief -s FireTVChannelManager:I tvsdk_HbbTvTisSession:I "
        "| sed -n '/" + marker + "/,$p' "
        "| sed -nE '/" + marker + "/s/.*/MARKER_OK/p; "
        "/tuneToChannel;.*display_name=/s/.*display_name=(.*) display_number=([0-9]+).*/TUNER|\\2|\\1/p'"
    )


def parse_fresh_tuner_log(raw):
    if "MARKER_OK" not in raw.splitlines():
        return None
    matches = re.findall(r"(?m)^TUNER\|([0-9]+)\|([^\r\n]+)$", raw)
    return (int(matches[-1][0]), matches[-1][1]) if matches else None


async def tune_verified(manager, number, name, channel_id):
    """Shared tune implementation; caller holds the manager lock."""
    if manager.cancel:
        raise HomeAssistantError("Senderwahl abgebrochen.")
    marker = "FCM_" + uuid.uuid4().hex
    result = await manager.command(fast_tune_command(number, marker))
    lines = result.splitlines()
    if "TV_OFF" in lines:
        raise HomeAssistantError("Fernseher zuerst einschalten.")
    if "NOT_LIVE_TV" in lines:
        raise HomeAssistantError("Bitte zuerst Live-TV öffnen. Kein Tastendruck gesendet.")
    if "SENT" not in lines:
        raise HomeAssistantError("Senderbefehl konnte nicht bestätigt werden.")

    # Check immediately, then wait only while a fresh matching event is absent.
    # No unconditional two-second wait; no additional key presses on timeout.
    deadline = asyncio.get_running_loop().time() + 6
    observed = None
    command = fresh_tuner_command(marker)
    while True:
        if manager.cancel:
            raise HomeAssistantError("Senderwahl abgebrochen.")
        raw = await manager.command(command)
        current = parse_fresh_tuner_log(raw)
        if current:
            observed = current
            if observed[0] == number and normalized(observed[1]) == normalized(name):
                return {"confirmed": True, "channel_id": channel_id, "number": number, "name": name}
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        await asyncio.sleep(min(0.35, remaining))
    detail = f" Tuner meldet {observed[0]} – {observed[1]}." if observed else ""
    raise HomeAssistantError(f"Senderbefehl {number} – {name} gesendet, aber nicht verifiziert." + detail)
