"""Read-only common DVB catalog and TV Guide preview; no native writes."""
import base64
import hashlib
from collections import Counter, defaultdict
from homeassistant.exceptions import HomeAssistantError
from .guide_sync import station_key, quality
from .inventory import parse_broadcast_export
from .broadcast_experimental import compare_native
from .guide_sync import native_candidate
import csv
import io
import re


def broadcast_catalog(archive):
    if not archive.get("complete") or not archive.get("groups"):
        raise HomeAssistantError("Vollständige Broadcast-Sicherung fehlt.")
    records = []
    seen = set()
    for group in archive["groups"]:
        label = group["label"]
        if label in seen:
            raise HomeAssistantError("Doppelte Broadcast-Senderliste.")
        seen.add(label)
        try:
            raw = base64.b64decode(group["base64"], validate=True)
        except (ValueError, KeyError) as exc:
            raise HomeAssistantError("Broadcast-Sicherung nicht lesbar.") from exc
        if hashlib.sha256(raw).hexdigest() != group.get("sha256"):
            raise HomeAssistantError("Broadcast-Sicherung: Prüfsumme falsch.")
        format_id, parsed = parse_broadcast_export(
            {"label": label, "channel_count": group["expected_count"]}, raw)
        if group.get("format") and group["format"] != format_id:
            raise HomeAssistantError("Gespeichertes Broadcast-Format stimmt nicht überein.")
        records.extend({"group": label, **row} for row in parsed)
    if len(records) != archive.get("expected_count"):
        raise HomeAssistantError("Broadcast-Gesamtbestand unvollständig.")
    return records


def plan_broadcast(archive, guide):
    records = broadcast_catalog(archive)
    by_name = defaultdict(list)
    for record in records:
        by_name[station_key(record["name"])].append(record)
    duplicate_slots = sorted(n for n, count in Counter(r["number"] for r in records).items() if count > 1)
    result = []
    used = set()
    for position, item in enumerate(guide, 1):
        candidates = by_name.get(station_key(item["name"]), [])
        best = [r for r in candidates if quality(r["name"]) == max(quality(c["name"]) for c in candidates)] if candidates else []
        # Never choose arbitrarily between equal-quality alternatives or
        # assume a native programme number is unique across source groups.
        chosen = best[0] if len(best) == 1 else None
        identity = (chosen["group"], chosen["number"], chosen["native_id"]) if chosen else None
        status = "matched" if chosen and identity not in used else "ambiguous" if candidates else "missing"
        if status == "matched":
            used.add(identity)
        result.append({"guide_id": item["id"], "name": item["name"],
                       "guide_position": position, "status": status,
                       "station": chosen if status == "matched" else None,
                       "alternatives": best if status == "ambiguous" else []})
    return {"scope": "broadcast_only", "count": len(records),
            "matched": sum(r["status"] == "matched" for r in result),
            "requested": len(guide), "duplicate_slots": duplicate_slots,
            "entries": result, "import_ready": False}


async def save_broadcast_preview(manager, archive):
    if not manager.hass.services.has_service("tv_guide", "get_personal_channels"):
        raise HomeAssistantError("TV Guide ist nicht geladen.")
    payload = await manager.hass.services.async_call(
        "tv_guide", "get_personal_channels", {}, blocking=True, return_response=True)
    order = payload.get("order", [])
    channels = {c["id"]: c["name"] for c in payload.get("channels", [])
                if isinstance(c, dict) and isinstance(c.get("id"), str) and isinstance(c.get("name"), str)}
    if not order or not all(i in channels for i in order):
        raise HomeAssistantError("Persönliche TV-Guide-Liste fehlt oder ist unvollständig.")
    report = plan_broadcast(archive, [{"id": i, "name": channels[i]} for i in order])
    data = await manager.store.async_load() or {}
    data["broadcast_preview"] = report
    if len(archive["groups"]) > 1:
        try:
            data["broadcast_native_targets"] = plan_native_targets(archive, report)
        except HomeAssistantError as exc:
            data["broadcast_native_targets"] = {"import_ready": False, "error": str(exc)}
    await manager.store.async_save(data)
    return report


def plan_broadcast_restore(original, current):
    """Validate all original bytes and station identities before any restore.

    This is a local readiness report, not a native import authorization.
    """
    before = broadcast_catalog(original)
    now = broadcast_catalog(current)
    original_groups = {g["label"]: g for g in original["groups"]}
    current_groups = {g["label"]: g for g in current["groups"]}
    labels = sorted(set(original_groups) | set(current_groups))
    groups = []
    for label in labels:
        old_group, new_group = original_groups.get(label), current_groups.get(label)
        old_records = [r for r in before if r["group"] == label]
        new_records = [r for r in now if r["group"] == label]
        # Compare all native columns other than programme number, not just
        # channel names or guessed cross-provider identities.
        def inventory(group):
            import csv
            import io
            if group is None:
                return None, Counter()
            raw = base64.b64decode(group["base64"], validate=True)
            fmt, _ = parse_broadcast_export(
                {"label": label, "channel_count": group["expected_count"]}, raw)
            rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""),
                                   delimiter=";" if fmt == "native_txt3" else ",", strict=True))
            slot = 0 if fmt == "native_txt3" else 1
            return fmt, Counter(tuple(r[:slot] + r[slot+1:]) for r in rows)

        old_format, old_inventory = inventory(old_group)
        new_format, new_inventory = inventory(new_group)
        unchanged = (old_group is not None and new_group is not None and
                     old_format == new_format and old_inventory == new_inventory)
        groups.append({"label": label, "original_count": len(old_records),
                       "current_count": len(new_records), "same_inventory": unchanged,
                       "removed_records": sum((old_inventory - new_inventory).values()),
                       "added_records": sum((new_inventory - old_inventory).values()),
                       "original_sha256": old_group.get("sha256") if old_group else None,
                       "import_verified": bool(old_group and new_group and
                                               old_group.get("import_verified") and
                                               new_group.get("import_verified"))})
    return {"scope": "broadcast_only", "original_count": len(before),
            "current_count": len(now), "groups": groups,
            "same_inventory": all(g["same_inventory"] for g in groups),
            "import_ready": False}


def plan_native_targets(archive, preview):
    """Build local per-group candidate files for a hypothetical shared order.

    This does NOT establish that Fire TV supports a common numbering space.
    No file is written to the television.
    """
    records = broadcast_catalog(archive)
    def identity(r):
        return r["group"], r["number"], r["native_id"]
    indexed = {identity(r): r for r in records}
    if len(indexed) != len(records):
        raise HomeAssistantError("Senderbestand nicht eindeutig.")
    chosen = []
    used = set()
    for entry in preview["entries"]:
        if entry["status"] != "matched":
            continue
        key = identity(entry["station"])
        if key not in indexed or key in used:
            raise HomeAssistantError("TV-Guide-Zuordnung nicht eindeutig.")
        chosen.append(indexed[key])
        used.add(key)
    remaining = sorted((r for r in records if identity(r) not in used),
                       key=lambda r: (r["number"], r["group"], r["native_id"]))
    order = chosen + remaining
    targets = defaultdict(dict)
    for position, row in enumerate(order, 1):
        targets[row["group"]][row["number"]] = position
    files = []
    all_slots = []
    for group in archive["groups"]:
        label = group["label"]
        raw = base64.b64decode(group["base64"], validate=True)
        meta = {"label": label, "channel_count": group["expected_count"]}
        fmt, parsed = parse_broadcast_export(meta, raw)
        mapping = targets[label]
        if set(mapping) != {r["number"] for r in parsed}:
            raise HomeAssistantError("Zielplätze unvollständig.")
        if fmt == "native_csv7":
            rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True))
            for row in rows:
                row[1] = str(mapping[int(row[1])])
            rows.sort(key=lambda row: int(row[1]))
            result = native_candidate(raw, rows)
        else:
            bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
            body = raw[len(bom):]
            lines = body.splitlines(keepends=True)
            endings = {line[len(line.rstrip(b"\r\n")):] for line in lines} - {b""}
            if len(lines) != len(parsed) or len(endings) > 1:
                raise HomeAssistantError("Unbekannte native TXT-Zeilenstruktur.")
            ending = next(iter(endings), b"\n")
            rewritten = []
            for line in lines:
                match = re.fullmatch(rb"([0-9]+)(;.*)", line.rstrip(b"\r\n"))
                if not match:
                    raise HomeAssistantError("Native TXT-Programmplatzspalte nicht eindeutig.")
                slot = mapping[int(match[1])]
                rewritten.append((slot, str(slot).encode("ascii") + match[2]))
            result = bom + ending.join(line for _, line in sorted(rewritten))
            if body.endswith(b"\n"):
                result += ending
        _, after = parse_broadcast_export(meta, result)
        if not compare_native(meta, raw, result, inventory_only=True):
            raise HomeAssistantError("Native Senderdaten verändert.")
        if Counter((mapping[r["number"]], r["native_id"], r["name"]) for r in parsed) != Counter(
                (r["number"], r["native_id"], r["name"]) for r in after):
            raise HomeAssistantError("Native Zielplätze stimmen nicht überein.")
        all_slots.extend(r["number"] for r in after)
        files.append({"group": label, "format": fmt, "count": len(after),
                      "source_sha256": group["sha256"],
                      "sha256": hashlib.sha256(result).hexdigest(),
                      "candidate_base64": base64.b64encode(result).decode("ascii")})
    if sorted(all_slots) != list(range(1, len(records) + 1)):
        raise HomeAssistantError("Gemeinsame Zielplätze nicht eindeutig.")
    return {"count": len(records), "matched": len(chosen), "groups": files,
            "numbering_model": "hypothetical_global", "import_ready": False}
