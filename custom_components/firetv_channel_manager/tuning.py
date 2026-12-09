"""Tune via tested numeric remote input, using only verified export data."""
import base64
import csv
import hashlib
import io
import re
from time import monotonic

from homeassistant.exceptions import HomeAssistantError
from .guide_sync import select_stations
from .inventory import parse_broadcast_export
from .operations import control_access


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
    if data.get("broadcast_experimental_active"):
        snapshot = data.get("broadcast_tuning") or {}
        if not snapshot.get("verified"):
            raise HomeAssistantError("Keine aktuelle geprüfte Broadcast-Senderliste.")
        try:
            raw = base64.b64decode(snapshot["base64"], validate=True)
            if hashlib.sha256(raw).hexdigest() != snapshot["sha256"]:
                raise ValueError("checksum")
            fmt, records = parse_broadcast_export(
                {"label": snapshot["group"], "channel_count": snapshot["channel_count"]}, raw)
            if fmt != snapshot["format"]:
                raise ValueError("format")
        except (KeyError, ValueError, csv.Error) as exc:
            raise HomeAssistantError("Geprüfte Broadcast-Senderliste ungültig.") from exc
        return [["", str(r["number"]), "", r["native_id"], r["name"], "", ""] for r in records]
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
    chosen, _ = select_stations(rows, [guide_channel])
    if len(chosen) != 1:
        raise HomeAssistantError("Sender ist in der verifizierten TV-Liste nicht zugeordnet.")
    row = rows[chosen[0]]
    return int(row[1]), row[4]


def numeric_command(number):
    if type(number) is not int or not 1 <= number <= 99999:
        raise HomeAssistantError("Ungültige Programmplatznummer.")
    return "; sleep 0.15; ".join("input keyevent KEYCODE_" + digit for digit in str(number))


def guide_context(manager):
    """Use HA config-entry settings, not the expensive catalogue action."""
    entries = [entry for entry in manager.hass.config_entries.async_entries("tv_guide")
               if getattr(entry.state, "value", entry.state) == "loaded"]
    if len(entries) != 1:
        return None, None
    entry = entries[0]
    country = entry.options.get("country", entry.data.get("country"))
    return entry.entry_id, country


async def guide_channel_for_tuning(manager, data, channel_id):
    """Resolve synchronized personal IDs locally, cache remaining catalogue IDs."""
    entry_id, country = guide_context(manager)
    if entry_id is None:
        raise HomeAssistantError("TV Guide nicht eindeutig eingerichtet.")
    # The saved order contains canonical IDs and names from the last sync.
    # A raw main-channel ID is scoped to the currently configured country.
    saved = data.get("guide_order") or []
    if ":" in channel_id or country is not None:
        try:
            return resolve_guide_id({"country": country, "channels": saved}, channel_id)
        except HomeAssistantError:
            pass

    # Main channels that have never been synchronized are still selectable.
    # Cache only the small ID/name projection, never programmes or logos.
    # Scope the cache to the current entry and country.
    now = monotonic()
    key = (entry_id, country)
    cached = getattr(manager, "_tuning_catalogue", None)
    if cached and cached[0] == key and now < cached[1]:
        try:
            return resolve_guide_id(cached[2], channel_id)
        except HomeAssistantError:
            pass
    payload = await manager.hass.services.async_call(
        "tv_guide", "get_personal_channels", {}, blocking=True, return_response=True
    )
    slim = {
        "country": payload.get("country"),
        "countries": payload.get("countries", []),
        "channels": [{"id": item["id"], "name": item["name"]}
                     for item in payload.get("channels", [])
                     if isinstance(item, dict) and isinstance(item.get("id"), str)
                     and isinstance(item.get("name"), str)],
    }
    manager._tuning_catalogue = (key, monotonic() + 300, slim)
    return resolve_guide_id(slim, channel_id)


async def tune_channel(manager, channel_id):
    async with control_access(manager):
        manager.cancel = False
        data = await manager.store.async_load() or {}
        guide_channel = await guide_channel_for_tuning(manager, data, channel_id)
        number, name = resolve_channel(data, guide_channel)
        return await tune_verified(manager, number, name, channel_id)


async def tune_number(manager, number):
    """Direct programme number, validated against the last verified export."""
    numeric_command(number)
    async with control_access(manager):
        manager.cancel = False
        rows = verified_rows(await manager.store.async_load() or {})
        matches = [row for row in rows if int(row[1]) == number]
        if len(matches) != 1:
            raise HomeAssistantError("Programmplatz nicht in der verifizierten Senderliste.")
        return await tune_verified(manager, number, matches[0][4], None)


async def step_programme(manager, direction):
    """Use only the verified order and confirmed playback position.

    The caller owns control_access. A short-lived dispatch cursor supports
    consecutive button presses between regular read-only status samples.
    It is never published as the actual TV state.
    """
    from .playback import verified_list_kind
    if direction not in (-1, 1):
        raise HomeAssistantError("Ungültige Programmrichtung.")
    report = getattr(manager, "playback_report", {}) or {}
    current = report.get("number")
    if (report.get("status") != "live_tv" or
            report.get("number_source") != "verified_channel_list" or
            type(current) is not int):
        manager._step_cursor = None
        raise HomeAssistantError("Aktueller Programmplatz noch nicht eindeutig erkannt.")
    data = await manager.store.async_load() or {}
    if verified_list_kind(data) != report.get("reception"):
        manager._step_cursor = None
        raise HomeAssistantError("Empfangsart stimmt nicht mit der verifizierten Senderliste überein.")
    rows = sorted(verified_rows(data), key=lambda row: int(row[1]))
    positions = [int(row[1]) for row in rows]
    if current not in positions:
        manager._step_cursor = None
        raise HomeAssistantError("Aktueller Programmplatz nicht in der verifizierten Senderliste.")
    # Use the last requested target only while the identical observed slot
    # remains unchanged and the acknowledgement is recent. A new confirmed
    # position (including external changes) always wins.
    cursor = getattr(manager, "_step_cursor", None)
    if (cursor and cursor[0] == report.get("reception") and cursor[1] == current
            and cursor[2] in positions and monotonic() - cursor[3] < 15):
        origin = cursor[2]
    else:
        origin = current
    target = rows[(positions.index(origin) + direction) % len(rows)]
    number = int(target[1])
    manager.cancel = False
    result = await tune_verified(manager, number, target[4], None)
    manager._step_cursor = (report.get("reception"), current, number, monotonic())
    return result


def live_tv_guard():
    """Same existing power/foreground check for both command transports."""
    return (
        "if ! dumpsys power | grep -qE 'mWakefulness=(Awake|Dreaming)'; then echo TV_OFF; "
        "elif ! dumpsys activity activities | grep -E 'mResumedActivity|topResumedActivity' "
        "| grep -qE 'com\\.amazon\\.tv\\.livetv/\\.TvChannelsPlayerActivity(Alias)?([[:space:]}]|$)'; "
        "then echo NOT_LIVE_TV; else "
    )


def fast_tune_command(number):
    """Check power and Live TV, then send all digits in one ADB call."""
    numeric_command(number)
    keys = " && sleep 0.15 && ".join("input keyevent KEYCODE_" + d for d in str(number))
    return live_tv_guard() + keys + " && echo SENT; fi"


async def tune_verified(manager, number, name, channel_id):
    """Use a verified channel list; acknowledge key dispatch, not playback."""
    if manager.cancel:
        raise HomeAssistantError("Senderwahl abgebrochen.")
    numeric_command(number)
    manager._step_cursor = None
    https = getattr(manager, "remote_number_https", None)
    if https is None or not await https(number):
        raise HomeAssistantError("HTTPS-Programmwahl nicht verfügbar. Kein ADB-Ersatzbefehl.")
    return {"sent": True, "channel_id": channel_id, "number": number, "name": name}
