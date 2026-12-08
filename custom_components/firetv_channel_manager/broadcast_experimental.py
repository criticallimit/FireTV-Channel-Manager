"""Experimental native import for exactly one configured broadcast list."""
import base64
import csv
import hashlib
import io
import re
import shlex
import asyncio
import xml.etree.ElementTree as ET
from collections import Counter
from homeassistant.exceptions import HomeAssistantError
from .guide_sync import build_preview, native_candidate, read_verified
from .inventory import parse_broadcast_export

PATH = re.compile(r"/storage/([A-Fa-f0-9]{4}-[A-Fa-f0-9]{4})/([A-Za-z0-9_+.-]+_channel_order_)\d{14}\.(csv|txt)", re.I)


def candidate_for(group, raw, guide):
    fmt, records = parse_broadcast_export(group, raw)
    # Use the established name matching and regional rules on a projection.
    if fmt == "native_csv7":
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True))
    else:
        rows = [["", str(r["number"]), "", r["native_id"], r["name"], "", ""] for r in records]
    chosen, _, planned = build_preview(rows, guide)
    if not chosen:
        raise HomeAssistantError("Keine Sender eindeutig zugeordnet.")
    if fmt == "native_csv7":
        result = native_candidate(raw, planned)
    else:
        bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
        body = raw[len(bom):]
        lines = body.splitlines(keepends=True)
        if len(lines) != len(records):
            raise HomeAssistantError("Unbekannte native TXT-Zeilenstruktur.")
        by_number = {}
        for line in lines:
            content = line.rstrip(b"\r\n")
            match = re.fullmatch(rb"([0-9]+)(;.*)", content)
            if not match:
                raise HomeAssistantError("Native TXT-Programmplatzspalte nicht eindeutig.")
            by_number[int(match[1])] = match[2]
        order = chosen + sorted((i for i in range(len(rows)) if i not in set(chosen)),
                                key=lambda i: int(rows[i][1]))
        endings = [line[len(line.rstrip(b"\r\n")):] for line in lines]
        if len(set(e for e in endings if e)) > 1:
            raise HomeAssistantError("Uneinheitliche native TXT-Zeilenumbrüche.")
        ending = next((e for e in endings if e), b"\n")
        result = bom + ending.join(str(int(target[1])).encode("ascii") + by_number[int(rows[i][1])]
                                   for i, target in zip(order, planned))
        if body.endswith(b"\n"):
            result += ending
    if not compare_native(group, raw, result, inventory_only=True):
        raise HomeAssistantError("Senderbestand der Importdatei verändert.")
    return result, len(chosen)


def compare_native(group, expected, actual, inventory_only=False):
    a, _ = parse_broadcast_export(group, expected)
    b, _ = parse_broadcast_export(group, actual)
    if a != b:
        return False
    def rows(raw):
        return list(csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""),
                               delimiter=";" if a == "native_txt3" else ",", strict=True))
    left, right = rows(expected), rows(actual)
    slot = 0 if a == "native_txt3" else 1
    if inventory_only:
        return Counter(tuple(r[:slot] + r[slot+1:]) for r in left) == Counter(
            tuple(r[:slot] + r[slot+1:]) for r in right)
    return {int(r[slot]): tuple(r[:slot]+r[slot+1:]) for r in left} == {
        int(r[slot]): tuple(r[:slot]+r[slot+1:]) for r in right}


async def stage_experimental(manager, source_path, raw):
    match = PATH.fullmatch(source_path)
    if not match:
        raise HomeAssistantError("Nativer Dateiname für experimentellen Import nicht unterstützt.")
    stamp = (await manager.command("date +%Y%m%d%H%M%S")).strip()
    if not re.fullmatch(r"\d{14}", stamp):
        raise HomeAssistantError("TV-Zeitstempel ungültig.")
    path = "/storage/" + match[1] + "/" + match[2] + stamp + "." + match[3]
    q, tmp = shlex.quote(path), shlex.quote(path + ".part")
    if (await manager.command(f"test ! -e {q} && test ! -e {tmp} && : > {tmp} && echo READY")).strip() != "READY":
        raise HomeAssistantError("Native Zieldatei nicht frei.")
    try:
        for offset in range(0, len(raw), 2048):
            if manager.cancel:
                raise HomeAssistantError("Übertragung abgebrochen.")
            block = shlex.quote(base64.b64encode(raw[offset:offset+2048]).decode("ascii"))
            if (await manager.command(f"printf %s {block} | base64 -d >> {tmp} && echo OK")).strip() != "OK":
                raise HomeAssistantError("Dateiübertragung fehlgeschlagen.")
        digest = hashlib.sha256(raw).hexdigest()
        if (await manager.command("sha256sum " + tmp)).split()[:1] != [digest]:
            raise HomeAssistantError("Importdatei-Prüfsumme falsch.")
        if (await manager.command(f"test ! -e {q} && mv {tmp} {q} && echo OK")).strip() != "OK":
            raise HomeAssistantError("Importdatei konnte nicht abgeschlossen werden.")
    finally:
        await manager.command("rm -f " + tmp)
    return path


async def save_tuning_snapshot(manager, group, raw, path):
    fmt, records = parse_broadcast_export(group, raw)
    data = await manager.store.async_load() or {}
    data["broadcast_tuning"] = {"group": group["label"], "channel_count": len(records),
                                "format": fmt, "base64": base64.b64encode(raw).decode("ascii"),
                                "sha256": hashlib.sha256(raw).hexdigest(),
                                "path": path, "verified": True}
    await manager.store.async_save(data)


async def run_experimental(manager, group, archive, original=None, guide=None):
    if not archive.get("complete") or len(archive["groups"]) != 1 or group["label"] == "HD+":
        raise HomeAssistantError("Experimenteller Import benötigt genau eine vollständige Nicht-HD+-Liste.")
    entry = archive["groups"][0]
    if entry["label"] != group["label"]:
        raise HomeAssistantError("Broadcast-Senderliste nicht eindeutig.")
    raw = base64.b64decode(entry["base64"], validate=True)
    if hashlib.sha256(raw).hexdigest() != entry["sha256"]:
        raise HomeAssistantError("Aktuelle Sicherung verändert.")
    if original is not None:
        if not original.get("complete") or len(original["groups"]) != 1:
            raise HomeAssistantError("Originalsicherung nicht eindeutig.")
        saved = original["groups"][0]
        if saved["label"] != group["label"]:
            raise HomeAssistantError("Original stammt aus anderer Senderliste.")
        target = base64.b64decode(saved["base64"], validate=True)
        if hashlib.sha256(target).hexdigest() != saved["sha256"] or not compare_native(group, target, raw, True):
            raise HomeAssistantError("Originalsenderbestand verändert.")
    else:
        target, _ = candidate_for(group, raw, guide)
    # No changes are needed if the native programme mapping already matches.
    if compare_native(group, target, raw):
        await save_tuning_snapshot(manager, group, raw, entry["path"])
        return {"verified": True, "count": group["channel_count"], "changed": False}
    path = await stage_experimental(manager, entry["path"], target)
    await manager.open_broadcast_group(group)
    await manager.key(82)
    root = ET.fromstring(await manager.xml())
    if not any(n.get("text") == "Sender importieren" for n in root.iter("node")):
        raise HomeAssistantError("Nativer Senderimport nicht angeboten. Keine Sender verändert.")
    await manager.select("Sender importieren")
    root = ET.fromstring(await manager.xml())
    filename = path.rsplit("/", 1)[-1]
    if not any(n.get("text") == filename for n in root.iter("node")):
        raise HomeAssistantError("Native Importdatei nicht sichtbar. Keine Sender verändert.")
    if await read_verified(manager, path) != target:
        raise HomeAssistantError("Importdatei verändert.")
    data = await manager.store.async_load() or {}
    data["experimental_import"] = {"status": "started", "group": group["label"], "path": path}
    await manager.store.async_save(data)
    await manager.select(filename)
    # Only accept a known completion dialog, then a fresh native export.
    for _ in range(15):
        root = ET.fromstring(await manager.xml())
        labels = {n.get("text", "") for n in root.iter("node")}
        if {"Importieren der Sender abgeschlossen", "Datei:", filename,
            "Importierte Sender:", str(group["channel_count"]), "Fertig"}.issubset(labels):
            await manager.select("Fertig")
            break
        await asyncio.sleep(1)
    else:
        raise HomeAssistantError("Experimenteller Import nicht bestätigt. Keine weiteren Tastendrücke; Original gesichert.")
    fresh_path, actual = await manager.export_current(group=group)
    verified = compare_native(group, target, actual)
    data = await manager.store.async_load() or {}
    data["experimental_import"] = {"status": "verified" if verified else "mismatch",
                                   "group": group["label"], "path": path, "actual_path": fresh_path}
    await manager.store.async_save(data)
    if not verified:
        raise HomeAssistantError("Experimenteller Import weicht vom Soll ab. Original gesichert; Wiederherstellung prüfen.")
    await save_tuning_snapshot(manager, group, actual, fresh_path)
    return {"verified": True, "count": group["channel_count"], "changed": True}
