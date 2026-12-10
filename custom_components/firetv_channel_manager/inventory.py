"""Inspect native Broadcast-Sender groups only; never modify channels."""
import asyncio
import re
import xml.etree.ElementTree as ET
from homeassistant.exceptions import HomeAssistantError

MANAGE = "Sender hinzufügen und verwalten"
COUNT = re.compile(r"(?<!\d)(\d{1,3}(?:[.,\u00a0 ]\d{3})+|\d+)\s+Sender\b", re.I)


def displayed_counts(label):
    return [int(re.sub(r"[.,\u00a0 ]", "", value))
            for value in COUNT.findall(label)]


def menu_root(xml):
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise HomeAssistantError("Senderverwaltungsmenü nicht lesbar.") from exc
    return root


def label_for(node):
    return " ".join(dict.fromkeys(
        value.strip() for child in node.iter("node")
        for value in (child.get("text", ""), child.get("content-desc", ""))
        if value.strip()))


def visible_labels(root):
    return list(dict.fromkeys(
        value.strip() for node in root.iter("node")
        for value in (node.get("text", ""), node.get("content-desc", ""))
        if value.strip()))


def manage_count(xml):
    root = menu_root(xml)
    # Choose the smallest focusable menu item containing the exact title.
    rows = [n for n in root.iter("node")
            if n.get("focusable") == "true"
            and any(MANAGE in (c.get("text"), c.get("content-desc"))
                    for c in n.iter("node"))]
    rows.sort(key=lambda n: len(list(n.iter("node"))))
    if not rows:
        return None
    counts = set(displayed_counts(label_for(rows[0])))
    return next(iter(counts)) if len(counts) == 1 else None


def resource_rows(root):
    """Parse native orderable rows even when their text nodes are not focusable."""
    category = None
    current = None
    rows = []
    for node in root.iter("node"):
        if node.get("package") != "com.amazon.tv.livetv":
            continue
        ident = node.get("resource-id", "").rsplit("/", 1)[-1]
        value = node.get("text", "").strip()
        if ident in ("pinned_list_header_text", "channel_management_station_group_category_title"):
            category = value or None
            current = None
        elif ident == "orderable_row_title":
            current = None
            if value:
                current = {"label": value, "category": category, "displayed_count": None,
                           "subtitle": None, "selected": node.get("selected") == "true"}
                rows.append(current)
        elif ident == "orderable_row_subtitle" and current is not None and current["subtitle"] is None:
            current["subtitle"] = value or None
            counts = set(displayed_counts(value))
            current["displayed_count"] = next(iter(counts)) if len(counts) == 1 else None
    return rows


def parse_channel_overview(xml, total=None):
    """Use only the native broadcast section, never the global guide count."""
    root = menu_root(xml)
    rows = resource_rows(root)
    if "Broadcast-Sender" not in visible_labels(root):
        raise HomeAssistantError("Broadcast-Senderübersicht nicht erkannt.")
    broadcast = [r for r in rows if r["category"] == "Broadcast-Sender"]
    if not broadcast:
        raise HomeAssistantError("Keine Broadcast-Listen sichtbar.")
    groups = []
    for row in broadcast:
        count = row["displayed_count"]
        if row["subtitle"] == "Zum Hinzufügen auswählen":
            state = "not_configured"
        elif count is not None:
            state = "configured" if count > 0 else "empty"
        else:
            state = "unknown"
        groups.append({"label": row["label"], "channel_count": count,
                       "state": state, "native_export": "verified_hdplus" if row["label"] == "HD+" and state == "configured" else "unverified"})
    # The following section heading proves the broadcast section ended
    # within this screen, but does not prove a complete channel export.
    boundary = any(n.get("resource-id", "").endswith("/channel_management_station_group_category_title")
                   and n.get("text") == "Streaming-Sender" for n in root.iter("node"))
    complete_groups = boundary and all(g["state"] != "unknown" for g in groups)
    return {"scope": "broadcast_only", "groups": groups,
            "broadcast_count": sum(g["channel_count"] or 0 for g in groups) if complete_groups else None,
            "global_displayed_total": total, "group_overview_complete": complete_groups,
            "complete_inventory": False}


def configured_broadcast_groups(overview):
    """Reject partial/ambiguous discovery before any export or import."""
    if overview.get("scope") != "broadcast_only" or not overview.get("group_overview_complete"):
        raise HomeAssistantError("Broadcast-Senderbestand nicht vollständig erfasst.")
    groups = overview.get("groups", [])
    labels = [g.get("label") for g in groups]
    if not groups or len(set(labels)) != len(labels):
        raise HomeAssistantError("Broadcast-Senderlisten nicht eindeutig.")
    if any(g.get("state") not in ("configured", "empty", "not_configured") for g in groups):
        raise HomeAssistantError("Unbekannter Zustand einer Broadcast-Senderliste.")
    active = [g for g in groups if g["state"] == "configured"]
    if not active:
        raise HomeAssistantError("Keine eingerichtete Broadcast-Senderliste gefunden.")
    if any(type(g.get("channel_count")) is not int or g["channel_count"] < 1 for g in active):
        raise HomeAssistantError("Senderzahl nicht eindeutig.")
    if sum(g["channel_count"] for g in active) != overview.get("broadcast_count"):
        raise HomeAssistantError("Broadcast-Gesamtzahl stimmt nicht überein.")
    return active


def require_verified_sync_groups(overview):
    """Until other native formats are verified, never do a partial sync."""
    active = configured_broadcast_groups(overview)
    unsupported = [g["label"] for g in active if g["native_export"] != "verified_hdplus"]
    if unsupported:
        raise HomeAssistantError("Vollständige Synchronisierung noch nicht unterstützt: " +
                                 ", ".join(unsupported) + ". Keine Sender verändert.")
    if len(active) != 1 or active[0]["label"] != "HD+":
        raise HomeAssistantError("Senderlisten nicht eindeutig für den verifizierten Import.")
    return active[0]


def parse_broadcast_export(group, raw):
    """Recognize native layouts, not assumed import compatibility.

    Seven-column comma CSV verified on HD+; three-column semicolon TXT
    reported for Xiaomi F2 terrestrial lists. Cable remains unverified.
    """
    import csv
    import io
    try:
        text = raw.decode("utf-8-sig")
        comma = list(csv.reader(io.StringIO(text, newline=""), strict=True))
        semicolon = list(csv.reader(io.StringIO(text, newline=""), delimiter=";", strict=True))
    except (UnicodeError, csv.Error) as exc:
        raise HomeAssistantError("Nativer Broadcast-Export nicht lesbar.") from exc

    if comma and all(len(r) == 7 and r[1].isdigit() and int(r[1]) > 0 and r[3] and r[4] for r in comma):
        format_id = "native_csv7"
        records = [{"number": int(r[1]), "native_id": r[3], "name": r[4]} for r in comma]
    elif semicolon and all(len(r) == 3 and r[0].strip().isdigit() and int(r[0].strip()) > 0
                          and r[1].strip() and re.fullmatch(r"\d+-\d+-\d+", r[2].strip())
                          for r in semicolon):
        format_id = "native_txt3"
        records = [{"number": int(r[0].strip()), "native_id": r[2].strip(),
                    "name": r[1].strip()} for r in semicolon]
    else:
        raise HomeAssistantError("Nativer Broadcast-Export hat ein unbekanntes Format.")
    if group["label"] == "HD+" and format_id != "native_csv7":
        raise HomeAssistantError("HD+-Export entspricht nicht dem verifizierten Format.")
    if len(records) != group["channel_count"]:
        raise HomeAssistantError(f"Unvollständiger Export {group['label']}: "
                                 f"{len(records)} statt {group['channel_count']} Sender.")
    if len({r["number"] for r in records}) != len(records):
        raise HomeAssistantError("Doppelte Programmplätze im Broadcast-Export.")
    return format_id, records


def verify_broadcast_export(group, raw):
    return len(parse_broadcast_export(group, raw)[1])


async def read_broadcast_overview(manager):
    """Caller owns the manager lock. Stop at overview, never select a scan."""
    if await manager.power_state() != "on":
        raise HomeAssistantError("Fernseher zuerst einschalten.")
    await manager.dismiss_screensaver()
    await manager.command("am start -a android.settings.SETTINGS")
    await asyncio.sleep(3)
    await manager.select("Live-TV")
    total = manage_count(await manager.xml())
    await manager.select(MANAGE)
    for _ in range(5):
        try:
            return parse_channel_overview(await manager.xml(), total)
        except HomeAssistantError:
            await asyncio.sleep(1)
    raise HomeAssistantError("Übersicht der Senderverwaltung konnte nicht gelesen werden.")


async def inspect_channel_overview(manager):
    if manager.lock.locked():
        raise HomeAssistantError("Senderverwaltung läuft bereits.")
    async with manager.lock:
        manager.cancel = False
        transport = getattr(manager, "transport", None)
        coordinator = getattr(manager, "traffic_coordinator", None)
        isolated = False
        try:
            if transport is not None:
                await transport.begin_maintenance()
                isolated = True
                if coordinator is not None:
                    coordinator.suspend_for_maintenance()
            return await read_broadcast_overview(manager)
        finally:
            if isolated:
                transport.end_maintenance()
                if coordinator is not None:
                    coordinator.resume_after_maintenance()


async def backup_broadcast_groups(manager, overview):
    """Capture original manufacturer bytes per configured group in one HA archive.

    A matching known CSV layout establishes inventory coverage, not import
    compatibility. Unknown layouts are preserved as diagnostic samples.
    Caller holds the lock. Never overwrite the first complete backup.
    """
    import base64
    import hashlib
    from datetime import datetime, timezone
    active = configured_broadcast_groups(overview)
    archive = {"created": datetime.now(timezone.utc).isoformat(),
               "expected_count": overview["broadcast_count"], "groups": [],
               "complete": False}
    for group in active:
        if manager.cancel:
            raise HomeAssistantError("Sicherung abgebrochen.")
        entry = {"label": group["label"], "expected_count": group["channel_count"],
                 "verified_count": None, "import_verified": group["native_export"] == "verified_hdplus"}
        archive["groups"].append(entry)
        try:
            path, raw = await manager.export_current(group=group)
            entry.update(path=path, sha256=hashlib.sha256(raw).hexdigest(),
                         base64=base64.b64encode(raw).decode("ascii"))
            format_id, records = parse_broadcast_export(group, raw)
            entry["format"] = format_id
            entry["verified_count"] = len(records)
        except HomeAssistantError as exc:
            entry["error"] = str(exc)
        archive["complete"] = (len(archive["groups"]) == len(active)
                               and all(e["verified_count"] == e["expected_count"]
                                       for e in archive["groups"]))
        data = await manager.store.async_load() or {}
        data["broadcast_latest_attempt"] = archive
        # A previous plan must not appear current after a new capture.
        data.pop("broadcast_preview", None)
        data.pop("broadcast_restore_preview", None)
        data.pop("broadcast_native_targets", None)
        if archive["complete"]:
            data["broadcast_latest"] = archive
            if not data.get("broadcast_original"):
                data["broadcast_original"] = archive
        await manager.store.async_save(data)
        if manager.cancel:
            raise HomeAssistantError("Sicherung abgebrochen.")
    return archive


def broadcast_diagnostic(data):
    """Report the latest attempt, not a stale successful archive."""
    attempt = data.get("broadcast_latest_attempt")
    if not attempt:
        return ""
    original = data.get("broadcast_original") or {}
    lines = ["Broadcast-Diagnose (lokal gespeichert)",
             "Letzte Erfassung: " + attempt.get("created", "unbekannt"),
             "Vollständige Sicherung: " + ("Ja" if attempt.get("complete") else "Nein"),
             "Originalsicherung vorhanden: " + ("Ja" if original.get("complete") else "Nein")]
    verified = sum(e.get("verified_count") or 0 for e in attempt.get("groups", []))
    lines.append(f"Geprüfte Sender: {verified} / {attempt.get('expected_count', '?')}")
    for entry in attempt.get("groups", []):
        count = entry.get("verified_count")
        lines.append(f"{entry['label']}: {count if count is not None else 'ungeprüft'} / "
                     f"{entry['expected_count']}, Format: {entry.get('format', 'unbekannt')}, "
                     "Import: " + ("verifiziert" if entry.get("import_verified") else "nicht verifiziert"))
        if entry.get("path"):
            lines.append("Exportdatei: " + entry["path"])
        if entry.get("error"):
            lines.append("Fehler: " + entry["error"])
    preview = data.get("broadcast_preview")
    if preview:
        lines.append(f"TV Guide: {preview['matched']} / {preview['requested']} zugeordnet; "
                     f"{len(preview['duplicate_slots'])} doppelte Programmplätze.")
    targets = data.get("broadcast_native_targets")
    if targets:
        if targets.get("error"):
            lines.append("Gemeinsame Zielplanung: " + targets["error"])
        else:
            lines.append(f"Gemeinsame Zielplanung: {targets['count']} Sender in {len(targets['groups'])} nativen Dateien, nur Vorschau.")
    experimental = data.get("experimental_import")
    if experimental:
        lines.append("Experimenteller Import: " + experimental.get("status", "unbekannt"))
    snapshot = data.get("broadcast_tuning") or {}
    if snapshot.get("verified"):
        lines.append("Geprüfte Programmplatzliste für experimentelle Senderwahl: " + str(snapshot["channel_count"]))
    restore = data.get("broadcast_restore_preview")
    if restore:
        lines.append("Originalbestand identisch: " + ("Ja" if restore["same_inventory"] else "Nein"))
    return "\n".join(lines)
