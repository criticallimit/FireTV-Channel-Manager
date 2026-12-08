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


def parse_favorites_editor(xml):
    """Read the visible shared editor without assuming a complete list."""
    root = menu_root(xml)
    prefix = "com.amazon.tv.livetv:id/"
    def nodes(parent, resource):
        return [n for n in parent.iter("node") if n.get("resource-id") == prefix + resource]
    if not nodes(root, "layout_channel_management_custom_station_editor_root"):
        raise HomeAssistantError("Gemeinsame Favoritenverwaltung nicht erkannt.")
    tabs = [{"label": n.get("text", ""), "selected": n.get("selected") == "true"}
            for n in nodes(root, "favorite_manager_tab_text") if n.get("text")]
    selected = [tab["label"] for tab in tabs if tab["selected"]]
    if len(selected) != 1:
        raise HomeAssistantError("Ausgewählte Sendergruppe nicht eindeutig.")
    title = nodes(root, "select_all_row_title")
    heading = title[0].get("text", "") if len(title) == 1 else ""
    rows = []
    for row in nodes(root, "layout_channel_management_station_row_root"):
        def field(resource):
            matches = nodes(row, resource)
            return matches[0].get("text", "").strip() if len(matches) == 1 else ""
        number, name, provider = (field("station_row_number"), field("station_row_title"),
                                  field("station_row_provider_name_title"))
        if not name:
            continue
        description = row.get("text", "")
        selected_flag = (True if "Kontrollkästchen ausgewählt" in description else
                         False if "Kontrollkästchen nicht ausgewählt" in description else None)
        # Keep the original display title and number, not an assumed tuning ID.
        rows.append({"display_number": number or None, "display_title": name,
                     "provider": provider or None, "favorite": selected_flag,
                     "encrypted": "Verschlüsselt" in description})
    total_match = re.fullmatch(r"Alle Favoriten \((\d+)\)", heading)
    return {"tabs": tabs, "selected_tab": selected[0], "heading": heading,
            "favorite_total": int(total_match.group(1)) if total_match else None,
            "can_reorder_visible": bool(nodes(root, "change_order_button")),
            "rows": rows, "scope": "visible_editor_only", "complete_inventory": False}


def parse_provider_editor(xml):
    """Read numbered and unnumbered station rows; never invent tuning numbers."""
    root = menu_root(xml)
    prefix = "com.amazon.tv.livetv:id/"
    def nodes(parent, resource):
        return [n for n in parent.iter("node") if n.get("resource-id") == prefix + resource]
    def field(parent, resource):
        matches = nodes(parent, resource)
        return matches[0].get("text", "").strip() if len(matches) == 1 else ""
    if not nodes(root, "layout_channel_management_station_list_editor_root"):
        raise HomeAssistantError("Sendergruppenverwaltung nicht erkannt.")
    provider = field(root, "station_list_editor_station_group_name")
    if not provider:
        raise HomeAssistantError("Sendergruppe nicht eindeutig.")
    heading = field(root, "select_all_row_title")
    counts = re.fullmatch(r"Alle auswählen \((\d+) von (\d+)\)", heading)
    rows = []
    skipped = 0
    for row in nodes(root, "layout_channel_management_station_row_root"):
        name = field(row, "station_row_title")
        if not name:
            skipped += 1
            continue
        description = row.get("text", "")
        rows.append({"display_number": field(row, "station_row_number") or None,
                     "display_title": name,
                     "provider": field(row, "station_row_provider_name_title") or provider,
                     "selected_for_edit": True if "Kontrollkästchen ausgewählt" in description else
                     False if "Kontrollkästchen nicht ausgewählt" in description else None,
                     "tuning_id": None})
    return {"provider": provider, "displayed_count": int(counts.group(2)) if counts else None,
            "selected_for_edit_count": int(counts.group(1)) if counts else None,
            "sorting": field(root, "select_all_row_sorting_method") or None,
            "advanced_options_visible": bool(nodes(root, "advanced_option_hint")),
            "rows": rows, "clipped_rows": skipped,
            "scope": "visible_provider_editor_only", "complete_inventory": False}
