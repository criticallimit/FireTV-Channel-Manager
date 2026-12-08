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


async def inspect_channel_overview(manager):
    """Use the proven Settings route; stop at overview, no source selection."""
    if manager.lock.locked():
        raise HomeAssistantError("Senderverwaltung läuft bereits.")
    async with manager.lock:
        manager.cancel = False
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


