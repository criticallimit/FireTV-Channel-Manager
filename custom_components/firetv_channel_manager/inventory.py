"""Inspect the native channel-management overview without modifying channels.

A total shown by the TV is not the sum of arbitrary groups: favourites,
provider groups and broadcast lists can overlap. Keep the labels observed
on the device, and never infer that a single native export covers all.
"""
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
    root = menu_root(xml)
    labels = visible_labels(root)
    if not any(n.get("package") == "com.amazon.tv.livetv" for n in root.iter("node")):
        raise HomeAssistantError("Native Fire-TV-Senderverwaltung nicht erkannt.")
    # These are actual observed headings, not a whitelist of source providers.
    if not any(v in labels for v in ("Live-TV-Quellen", "Meine Listen", "Broadcast-Sender", "Alle Sender verwalten")):
        raise HomeAssistantError("Übersicht der Senderverwaltung nicht eindeutig erkannt.")
    native_rows = resource_rows(root)
    if native_rows:
        return {"displayed_total": total, "visible_entries": native_rows, "visible_labels": labels,
                "scope": "visible_overview_only", "complete_inventory": False}
    rows = []
    for node in root.iter("node"):
        if node.get("focusable") != "true" or node.get("enabled") != "true":
            continue
        if any(c is not node and c.get("focusable") == "true" for c in node.iter("node")):
            continue
        label = label_for(node)
        if not label:
            continue
        counts = set(displayed_counts(label))
        record = {"label": label, "displayed_count": next(iter(counts)) if len(counts) == 1 else None}
        if record not in rows:
            rows.append(record)
    if not rows:
        raise HomeAssistantError("Keine auswählbaren Einträge in der Senderübersicht erkannt.")
    return {"displayed_total": total, "visible_entries": rows, "visible_labels": labels,
            "scope": "visible_overview_only", "complete_inventory": False}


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
