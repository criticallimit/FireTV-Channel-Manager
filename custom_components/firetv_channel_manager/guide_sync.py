"""Read the manufacturer's exported CSV and the personal TV Guide order."""
from collections import Counter
import base64
import csv
import hashlib
import io
import re
import shlex
import unicodedata
from datetime import datetime, timezone
from homeassistant.exceptions import HomeAssistantError

def normalized(name):
    return "".join(c for c in unicodedata.normalize("NFKC", name).casefold() if c.isalnum())


def station_key(name):
    name = unicodedata.normalize("NFKC", name).casefold().strip()
    name = re.sub(r"\s+(?:uhd|hd|sd)$", "", name)
    aliases = {"ard": "daserste", "radiobremenfernsehen": "radiobrementv", "radiobremen": "radiobrementv", "euronewsgermansdpal": "euronews", "prosiebenmaxx": "pro7maxx"}
    key = normalized(name)
    return aliases.get(key, key)

def quality(name):
    return 2 if re.search(r"\sHD$", name, re.I) else 0 if re.search(r"\sUHD$", name, re.I) else 1

def select_stations(rows, guide):
    if not rows or any(len(row) != 7 or not row[1].isdigit() or not row[3] or not row[4] for row in rows):
        raise HomeAssistantError("Unbekanntes HD+-CSV-Format; keine Änderung.")
    if len({int(row[1]) for row in rows}) != len(rows) or any(int(row[1]) < 1 for row in rows):
        raise HomeAssistantError("Doppelte Programmplätze; keine Änderung.")
    regional = {"ndr": "NDR FS NDS HD", "wdr": "WDR HD Duisburg", "mdr": "MDR Thüringen HD", "rbb": "rbb Berlin HD", "br": "BR Fernsehen Süd HD", "swr": "SWR BW HD", "hr": "hr-fernsehen HD"}
    keys = [station_key(row[4]) for row in rows]
    names = [normalized(row[4]) for row in rows]
    chosen = []
    preview = []
    used = set()
    used_ids = set()
    used_keys = set()
    for pos, channel in enumerate(guide, 1):
        name = channel["name"]
        key = station_key(name)
        matches = [i for i, value in enumerate(keys) if value == key]
        if key in regional:
            preferred_name = normalized(regional[key])
            preferred = [i for i, value in enumerate(names) if value == preferred_name]
            if preferred:
                matches = preferred
        if not matches and key in {"wdr", "ndr", "mdr", "rbb", "br", "swr", "hr", "srfernsehen"}:
            candidates = [i for i, value in enumerate(keys) if value.startswith(key)]
            preview.append(f"{pos}. {name}: Regionalvarianten: " + ", ".join(dict.fromkeys(rows[i][4] for i in candidates))[:600] if candidates else f"{pos}. {name}: nicht gefunden")
            continue
        if not matches:
            hints = {"radiobrementv": ("bremen",), "euronews": ("euronews",), "pro7maxx": ("maxx",), "weltderwunder": ("wunder",)}.get(key, ())
            candidates = [row[4] for row, value in zip(rows, names) if any(h in value for h in hints)]
            preview.append(f"{pos}. {name}: nicht gefunden" + ("; mögliche Alternativen: " + ", ".join(dict.fromkeys(candidates))[:600] if candidates else ""))
            continue
        best_quality = max(quality(rows[i][4]) for i in matches)
        best = [i for i in matches if quality(rows[i][4]) == best_quality]
        best.sort(key=lambda i: int(rows[i][1]))
        if best[0] in used or rows[best[0]][3] in used_ids or key in used_keys:
            preview.append(f"{pos}. {name}: mehrdeutig: " + ", ".join(f"{rows[i][4]} ({rows[i][1]}, {rows[i][3]})" for i in best)[:600])
            continue
        idx = best[0]
        used.add(idx)
        used_ids.add(rows[idx][3])
        used_keys.add(key)
        chosen.append(idx)
        note = " [Regionalvorgabe]" if key in regional else " [bisher niedrigster Programmplatz]" if len(best) > 1 else ""
        preview.append(f"{pos}. {name} -> {rows[idx][4]} (bisher {rows[idx][1]})" + note)
    return chosen, preview


def build_preview(rows, guide):
    chosen, preview = select_stations(rows, guide)
    used = set(chosen)
    # Rebuild the entire permutation, not just selected examples.
    remaining = sorted((i for i in range(len(rows)) if i not in used), key=lambda i: int(rows[i][1]))
    permutation = chosen + remaining
    if len(permutation) != len(rows) or set(permutation) != set(range(len(rows))):
        raise HomeAssistantError("Senderbestand der Sortierung ungültig.")
    # Keep existing tail slots where possible. If the original has gaps within
    # the preferred range, allocate the missing tail slots beyond the maximum.
    slots = list(range(1, len(chosen) + 1))
    tail = sorted(int(row[1]) for row in rows if int(row[1]) > len(chosen))
    needed = len(remaining)
    if len(tail) < needed:
        highest = max([len(chosen)] + tail)
        tail.extend(range(highest + 1, highest + 1 + needed - len(tail)))
    slots.extend(tail[:needed])
    result = []
    for pos, idx in zip(slots, permutation):
        row = rows[idx].copy()
        row[1] = str(pos)
        result.append(row)
    if len(result) != len(rows) or len({int(row[1]) for row in result}) != len(rows):
        raise HomeAssistantError("Programmplatzbestand ungültig.")
    if Counter(tuple(row[:1] + row[2:]) for row in result) != Counter(tuple(row[:1] + row[2:]) for row in rows):
        raise HomeAssistantError("Senderbestand verändert; keine Änderung.")
    if any(result[i][3] != rows[idx][3] or int(result[i][1]) != i + 1 for i, idx in enumerate(chosen)):
        raise HomeAssistantError("TV-Guide-Reihenfolge ungültig.")
    if len({row[3] for row in result[:len(chosen)]}) != len(chosen):
        raise HomeAssistantError("Doppelte DVB-Kennung im bevorzugten Bereich.")
    if [tuple(row[:1] + row[2:]) for row in result[len(chosen):]] != [tuple(rows[i][:1] + rows[i][2:]) for i in remaining]:
        raise HomeAssistantError("Restliche Senderreihenfolge verändert.")
    return chosen, preview, result


def native_candidate(raw, planned):
    """Preserve native record bytes, changing only column 2 and row order."""
    bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    body = raw[len(bom):]
    # Native exports use one physical line per station. Reject unfamiliar layouts
    # rather than silently changing the manufacturer's serialization.
    records = body.splitlines(keepends=True)
    by_id = {}
    for record in records:
        payload = record.rstrip(b"\r\n")
        ending = record[len(payload):]
        if ending not in (b"\n", b"\r\n", b""):
            raise HomeAssistantError("Unbekannter nativer Zeilenumbruch.")
        fields = list(csv.reader([payload.decode("utf-8")], strict=True))
        if len(fields) != 1 or len(fields[0]) != 7:
            raise HomeAssistantError("Nativer CSV-Datensatz nicht eindeutig.")
        row = fields[0]
        match = re.fullmatch(rb'([^,\r\n]*,)([0-9]+)(,.*)', payload)
        if not match or int(match.group(2)) != int(row[1]):
            raise HomeAssistantError("Native Programmplatzspalte nicht eindeutig.")
        key = tuple(row[:1] + row[2:])
        if key in by_id:
            raise HomeAssistantError("Native Datensätze nicht eindeutig.")
        by_id[key] = (match.group(1), match.group(3), ending)
    if len(by_id) != len(planned):
        raise HomeAssistantError("Nativer Senderbestand stimmt nicht überein.")
    result = []
    used = set()
    default_ending = next((v[2] for v in by_id.values() if v[2]), b"\n")
    for i, row in enumerate(planned):
        key = tuple(row[:1] + row[2:])
        if key not in by_id or key in used or not re.fullmatch(r"[0-9]+", row[1]):
            raise HomeAssistantError("Nativer Datensatz nicht eindeutig zuordenbar.")
        used.add(key)
        prefix, suffix, ending = by_id[key]
        # An unterminated original final record must not merge with its successor.
        if i < len(planned)-1 and not ending:
            ending = default_ending
        if i == len(planned)-1:
            ending = default_ending if body.endswith(b"\n") and not ending else ending
            if not body.endswith(b"\n"):
                ending = b""
        result.append(prefix + row[1].encode("ascii") + suffix + ending)
    candidate = bom + b"".join(result)
    if list(csv.reader(io.StringIO(candidate.decode("utf-8-sig"), newline=""))) != planned:
        raise HomeAssistantError("Native CSV-Rückprüfung fehlgeschlagen.")
    return candidate

async def prepare(manager, notify=True, source_path=None, source_raw=None, *, work_store=None):
    store = work_store if work_store is not None else manager.store
    if not manager.hass.services.has_service("tv_guide", "get_personal_channels"):
        raise HomeAssistantError("TV Guide ist nicht geladen.")
    payload = await manager.hass.services.async_call("tv_guide", "get_personal_channels", {}, blocking=True, return_response=True)
    order = payload.get("order", [])
    channels = {c["id"]: c["name"] for c in payload.get("channels", []) if isinstance(c, dict) and isinstance(c.get("id"), str) and isinstance(c.get("name"), str)}
    if not order or not all(i in channels for i in order):
        raise HomeAssistantError("Persönliche TV-Guide-Liste fehlt oder ist unvollständig.")
    volumes = await manager.command("sm list-volumes public")
    uuids = re.findall(r"(?m)^public:[0-9,]+\s+mounted\s+([A-Fa-f0-9]{4}-[A-Fa-f0-9]{4})\s*$", volumes)
    if not uuids:
        raise HomeAssistantError("Kein öffentlicher virtueller Datenträger gefunden.")
    existing = await store.async_load() or {}
    staged_names = set(existing.get("generated_names", []))
    if existing.get("staged"):
        staged_names.add(existing["staged"]["path"].rsplit("/", 1)[-1])
    files = []
    for uuid in uuids:
        found = await manager.command("ls -1 /storage/" + uuid)
        for name in found.splitlines():
            if name.strip() not in staged_names and re.fullmatch(r"HD\+_channel_order_\d{14}\.csv", name.strip()):
                files.append((name.strip(), uuid))
    if not files:
        raise HomeAssistantError("Noch keine native HD+-Exportdatei gefunden.")
    if source_path is not None:
        files = [(name, uuid) for name, uuid in files if "/storage/" + uuid + "/" + name == source_path]
        if len(files) != 1:
            raise HomeAssistantError("Frischer nativer Export nicht eindeutig verfügbar.")
    name, uuid = max(files)
    path = "/storage/" + uuid + "/" + name
    quoted = shlex.quote(path)
    if source_raw is None:
        size_raw = (await manager.command("wc -c < " + quoted)).strip()
        if not size_raw.isdecimal() or not 0 < int(size_raw) <= 2_000_000:
            raise HomeAssistantError("Ungültige CSV-Dateigröße.")
        size = int(size_raw)
        parts = []
        for offset in range(0, size, 3072):
            if manager.cancel:
                raise HomeAssistantError("Vorgang abgebrochen.")
            value = await manager.command(f"dd if={quoted} bs=3072 skip={offset // 3072} count=1 2>/dev/null | base64")
            try:
                part = base64.b64decode("".join(value.split()), validate=True)
            except ValueError as exc:
                raise HomeAssistantError("CSV-Übertragung fehlgeschlagen.") from exc
            if len(part) != min(3072, size - offset):
                raise HomeAssistantError("CSV-Übertragung unvollständig.")
            parts.append(part)
        raw = b"".join(parts)
    else:
        # The caller just read this exact export with read_verified().
        # Keep the independent remote checksum below; do not download it twice.
        if source_path != path or not isinstance(source_raw, bytes) or not 0 < len(source_raw) <= 2_000_000:
            raise HomeAssistantError("Geprüfter Export nicht eindeutig.")
        if manager.cancel:
            raise HomeAssistantError("Vorgang abgebrochen.")
        raw = source_raw
    digest = hashlib.sha256(raw).hexdigest()
    remote = await manager.command("sha256sum " + quoted)
    if not remote.split() or remote.split()[0].lower() != digest:
        raise HomeAssistantError("Prüfsumme der Exportdatei stimmt nicht überein.")
    text = raw.decode("utf-8-sig")
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t")
        rows = list(csv.reader(io.StringIO(text, newline=""), dialect))
    except csv.Error as exc:
        raise HomeAssistantError("CSV-Format konnte nicht erkannt werden.") from exc
    if not rows:
        raise HomeAssistantError("CSV ist leer.")
    existing = await store.async_load() or {}
    record = {"name": name, "path": path, "sha256": digest, "base64": base64.b64encode(raw).decode("ascii"), "created": datetime.now(timezone.utc).isoformat()}
    existing["native_original"] = existing.get("native_original") or record
    existing["native_latest"] = record
    existing["guide_order"] = [{"id": i, "name": channels[i]} for i in order]
    await store.async_save(existing)
    chosen, preview, planned = build_preview(rows, existing["guide_order"])
    # Preview only: do not place a candidate on the TV before validating import semantics.
    candidate = native_candidate(raw, planned)
    existing["guide_preview"] = {"matched": len(chosen), "requested": len(order), "lines": preview, "candidate_base64": base64.b64encode(candidate).decode("ascii"), "native_format": True, "source_sha256": digest, "expected_prefix": [{"number": int(row[1]), "name": row[4], "dvb_id": row[3]} for row in planned[:len(chosen)]]}
    await store.async_save(existing)
    if notify:
        manager.notify(f"Original-CSV gesichert: {len(rows)} Sender.\nTV Guide: {len(order)} Sender; {len(chosen)} eindeutig zugeordnet.\n" + "\n".join(preview) + "\nVorschau lokal gespeichert; kein Import ausgeführt.")


async def stage(manager, original=False, *, work_store=None):
    """Transfer a verified copy, never overwrite a manufacturer export."""
    store = work_store if work_store is not None else manager.store
    data = await store.async_load() or {}
    record = data.get("native_original")
    preview = data.get("guide_preview")
    if not record:
        raise HomeAssistantError("Original-CSV fehlt. Zuerst TV Guide abgleichen.")
    if not original and not preview:
        raise HomeAssistantError("Keine aktuelle TV-Guide-Vorschau vorhanden.")
    if not original and not preview.get("native_format"):
        raise HomeAssistantError("Alte CSV-Vorschau. Bitte TV Guide CSV erneut übertragen.")
    if not original and not preview.get("matched"):
        raise HomeAssistantError("Keine Sender eindeutig zugeordnet.")
    if not original and preview.get("source_sha256") != data.get("native_latest", {}).get("sha256"):
        raise HomeAssistantError("Vorschau veraltet.")
    if not original:
        payload = await manager.hass.services.async_call("tv_guide", "get_personal_channels", {}, blocking=True, return_response=True)
        if payload.get("order") != [item["id"] for item in data.get("guide_order", [])]:
            raise HomeAssistantError("TV Guide wurde geändert. Bitte neu abgleichen.")
    raw = base64.b64decode(record["base64"] if original else preview["candidate_base64"], validate=True)
    source = base64.b64decode(record["base64"] if original else data["native_latest"]["base64"], validate=True)
    if original and hashlib.sha256(raw).hexdigest() != record["sha256"]:
        raise HomeAssistantError("Original-Prüfsumme ungültig.")
    def parsed(value):
        text = value.decode("utf-8-sig")
        return list(csv.reader(io.StringIO(text, newline=""), csv.Sniffer().sniff(text[:8192], delimiters=",;\t")))
    from collections import Counter
    before, after = parsed(source), parsed(raw)
    if Counter(tuple(row[:1] + row[2:]) for row in before) != Counter(tuple(row[:1] + row[2:]) for row in after):
        raise HomeAssistantError("Senderdaten wurden verändert; Übertragung abgebrochen.")
    if len({int(row[1]) for row in after}) != len(after) or any(int(row[1]) < 1 for row in after):
        raise HomeAssistantError("Ungültige oder doppelte Programmplätze; Übertragung abgebrochen.")
    if not original and any(int(row[1]) != i for i, row in enumerate(after[:preview["matched"]], 1)):
        raise HomeAssistantError("TV-Guide-Zielplätze nicht fortlaufend.")
    volumes = await manager.command("sm list-volumes public")
    uuids = re.findall(r"(?m)^public:[0-9,]+\s+mounted\s+([A-Fa-f0-9]{4}-[A-Fa-f0-9]{4})\s*$", volumes)
    if len(uuids) != 1:
        raise HomeAssistantError("Öffentlicher Datenträger nicht eindeutig. Keine Formatierung vorgenommen.")
    uuid = uuids[0]
    stamp = (await manager.command("date +%Y%m%d%H%M%S")).strip()
    if not re.fullmatch(r"\d{14}", stamp):
        raise HomeAssistantError("TV-Zeitstempel ungültig.")
    name = "HD+_channel_order_" + stamp + ".csv"
    # Use the same volume root as the manufacturer export. Never overwrite an existing file.
    directory = "/storage/" + uuid
    path = directory + "/" + name
    temp = path + ".part"
    q = shlex.quote(temp)
    digest = hashlib.sha256(raw).hexdigest()
    result = await manager.command("mkdir -p " + shlex.quote(directory) + " && test ! -e " + shlex.quote(path) + " && test ! -e " + q + " && : > " + q + " && echo READY")
    if result.strip() != "READY":
        raise HomeAssistantError("Zieldatei nicht eindeutig oder nicht beschreibbar.")
    data["generated_names"] = sorted(set(data.get("generated_names", [])) | {name})
    await store.async_save(data)
    try:
        for offset in range(0, len(raw), 2048):
            manager.notify(f"CSV-Übertragung: {offset} / {len(raw)} Bytes")
            if manager.cancel:
                raise HomeAssistantError("Übertragung abgebrochen.")
            block = base64.b64encode(raw[offset:offset+2048]).decode("ascii")
            result = await manager.command("printf %s " + shlex.quote(block) + " | base64 -d >> " + q + " && echo OK")
            if result.strip() != "OK":
                raise HomeAssistantError("Dateiübertragung fehlgeschlagen.")
        result = await manager.command("sha256sum " + q)
        if not result.split() or result.split()[0].lower() != digest:
            raise HomeAssistantError("Prüfsumme auf dem Fernseher stimmt nicht.")
        result = await manager.command("test ! -e " + shlex.quote(path) + " && mv " + q + " " + shlex.quote(path) + " && echo OK")
        if result.strip() != "OK":
            raise HomeAssistantError("Datei konnte nicht abgeschlossen werden.")
    finally:
        await manager.command("rm -f " + q)
    data["staged"] = {"path": path, "sha256": digest, "original": original, "native_format": True, "count": len(after), "expected_prefix": [{"number": int(row[1]), "name": row[4], "dvb_id": row[3]} for row in after[:(50 if original else preview["matched"])]]}
    await store.async_save(data)
    manager.notify(f"{len(after)} Sender auf virtuellen Datenträger übertragen und per SHA-256 geprüft.\nDatei: {path}\n" + ("Originalsenderliste bereit." if original else f"TV Guide: {preview['matched']} von {preview['requested']} zugeordnet.") + "\nNoch nicht importiert. Die Senderreihenfolge am TV bleibt unverändert.")


async def export_paths(manager, all_broadcast=False):
    volumes = await manager.command("sm list-volumes public")
    uuids = re.findall(r"(?m)^public:[0-9,]+\s+mounted\s+([A-Fa-f0-9]{4}-[A-Fa-f0-9]{4})\s*$", volumes)
    if len(uuids) != 1:
        raise HomeAssistantError("Öffentlicher Datenträger nicht eindeutig.")
    folder = "/storage/" + uuids[0]
    result = await manager.command("ls -1 " + shlex.quote(folder) + " && echo LIST_OK")
    if "LIST_OK" not in result.splitlines():
        raise HomeAssistantError("Datenträger konnte nicht gelesen werden.")
    pattern = r"[^/\\\x00-\x1f]+\.(?:csv|txt)" if all_broadcast else r"HD\+_channel_order_\d{14}\.csv"
    return {folder + "/" + n.strip() for n in result.splitlines() if re.fullmatch(pattern, n.strip(), re.I if all_broadcast else 0)}

async def read_verified(manager, path):
    q = shlex.quote(path)
    size = (await manager.command("wc -c < " + q)).strip()
    if not size.isdecimal() or not 0 < int(size) <= 2_000_000:
        raise HomeAssistantError("Ungültige Exportgröße.")
    size = int(size)
    parts = []
    for offset in range(0, size, 3072):
        if manager.cancel:
            raise HomeAssistantError("Vorgang abgebrochen.")
        response = await manager.command(f"dd if={q} bs=3072 skip={offset // 3072} count=1 2>/dev/null | base64")
        part = base64.b64decode("".join(response.split()), validate=True)
        if len(part) != min(3072, size-offset):
            raise HomeAssistantError("Export unvollständig.")
        parts.append(part)
    raw = b"".join(parts)
    digest = hashlib.sha256(raw).hexdigest()
    remote = (await manager.command("sha256sum " + q)).split()
    if not remote or remote[0].lower() != digest:
        raise HomeAssistantError("Export-Prüfsumme falsch.")
    return raw

def compare_exports(expected, actual):
    def parse(raw):
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline="")))
        if not rows or any(len(r) != 7 or not r[1].isdigit() or not r[3] or not r[4] for r in rows):
            raise HomeAssistantError("Unbekanntes CSV-Format.")
        return rows
    wanted, observed = parse(expected), parse(actual)
    def keyed(rows):
        return {int(r[1]): (r[3], r[4]) for r in rows}
    w, a = keyed(wanted), keyed(observed)
    diffs = []
    for slot in sorted(set(w) | set(a)):
        if w.get(slot) != a.get(slot):
            diffs.append(f"{slot}: Soll {w.get(slot, ('-', '-'))[1]} [{w.get(slot, ('-', '-'))[0]}] | Ist {a.get(slot, ('-', '-'))[1]} [{a.get(slot, ('-', '-'))[0]}]")
    same_inventory = Counter(r[3] for r in wanted) == Counter(r[3] for r in observed)
    unique_slots = len(w) == len(wanted) and len(a) == len(observed)
    return {"expected_count": len(wanted), "actual_count": len(observed), "same_inventory": same_inventory, "unique_slots": unique_slots, "differences": diffs, "verified": same_inventory and unique_slots and not diffs}


def diagnose_csv(original, target, actual):
    """Compare complete native records without assigning undocumented column meanings."""
    def parse(raw):
        text = raw.decode("utf-8-sig")
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t")
        rows = list(csv.reader(io.StringIO(text, newline=""), dialect))
        if not rows or any(len(row) != 7 or not row[1].isdigit() or not row[3] for row in rows):
            raise HomeAssistantError("Unbekanntes CSV-Format.")
        return rows
    sources = {"original": parse(original), "target": parse(target), "actual": parse(actual)}
    def compare(a, b):
        left, right = sources[a], sources[b]
        by_left, by_right = {}, {}
        for rows, dest in ((left, by_left), (right, by_right)):
            for row in rows:
                dest.setdefault(row[3], []).append(row)
        keys = sorted(set(by_left) & set(by_right))
        unique = [key for key in keys if len(by_left[key]) == len(by_right[key]) == 1]
        changes = [0] * 7
        details = []
        for key in unique:
            x, y = by_left[key][0], by_right[key][0]
            changed = [i+1 for i in range(7) if x[i] != y[i]]
            for i in changed:
                changes[i-1] += 1
            if changed:
                details.append({"id": key, "before": x, "after": y, "columns": changed})
        return {"counts": [len(left),len(right)], "inventory_equal": Counter(r[3] for r in left) == Counter(r[3] for r in right), "unique_ids": len(unique), "ambiguous_ids": len(keys)-len(unique), "column_changes": changes, "same_records": Counter(map(tuple,left)) == Counter(map(tuple,right)), "same_number_order": [r[3] for r in sorted(left,key=lambda r:int(r[1]))] == [r[3] for r in sorted(right,key=lambda r:int(r[1]))], "same_file_order": [r[3] for r in left] == [r[3] for r in right], "details": details}
    return {a+"_"+b:compare(a,b) for a,b in (("original","target"),("original","actual"),("target","actual"))}

async def diagnose_saved(manager, notify=True):
    data = await manager.store.async_load() or {}
    original = data.get("native_original") or {}
    verification = data.get("last_verification") or {}
    staged = data.get("staged") or {}
    if not original.get("base64") or not verification.get("actual_base64") or not staged.get("sha256"):
        raise HomeAssistantError("Original, Importdatei oder gespeicherter TV-Export fehlt.")
    # Prefer the exact verified target snapshot. Older releases saved only the hash.
    expected64 = verification.get("expected_base64")
    if not expected64:
        candidates = [(data.get("guide_preview") or {}).get("candidate_base64"), original.get("base64")]
        expected64 = next((v for v in candidates if v and hashlib.sha256(base64.b64decode(v)).hexdigest() == staged["sha256"]), None)
        if not expected64:
            raise HomeAssistantError("Exakte Soll-Datei nicht lokal vorhanden; zuerst aktuellen Soll-Ist-Vergleich erstellen.")
    raw = [base64.b64decode(x, validate=True) for x in (original["base64"], expected64, verification["actual_base64"])]
    expected_hash = verification.get("expected_sha256") or staged["sha256"]
    for value, digest in zip(raw, (original["sha256"], expected_hash, verification["sha256"])):
        if hashlib.sha256(value).hexdigest() != digest:
            raise HomeAssistantError("Gespeicherte CSV-Prüfsumme falsch.")
    report = diagnose_csv(*raw)
    data["csv_diagnosis"] = report
    await manager.store.async_save(data)
    lines = ["CSV-Diagnose (gespeicherte Dateien, kein TV-Zugriff)", "TV-Export: " + verification.get("path", "?")]
    for key, title in (("original_target","Original → Soll"),("original_actual","Original → Ist"),("target_actual","Soll → Ist")):
        v = report[key]
        lines.append(f"{title}: {v['counts']}; DVB-Bestand gleich: {v['inventory_equal']}; eindeutige DVB-Zuordnungen: {v['unique_ids']}; mehrdeutig: {v['ambiguous_ids']}; identische Datensätze: {v['same_records']}; gleiche Nummernreihenfolge: {v['same_number_order']}; gleiche Dateizeilenreihenfolge: {v['same_file_order']}; Änderungen Spalten 1–7: {v['column_changes']}")
    if report["original_actual"]["same_records"] and not report["target_actual"]["same_records"]:
        lines.append("Ist entspricht exakt dem Original, nicht der Soll-Datei. Importwirkung nicht nachgewiesen.")
    lines.append("Alle Detailabweichungen lokal gespeichert.")
    data["csv_diagnosis_text"] = "\n".join(lines)
    await manager.store.async_save(data)
    if notify:
        manager.notify(data["csv_diagnosis_text"])
