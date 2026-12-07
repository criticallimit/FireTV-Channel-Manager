"""Read the manufacturer's exported CSV and the personal TV Guide order."""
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

async def prepare(manager):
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
    files = []
    for uuid in uuids:
        found = await manager.command("ls -1 /storage/" + uuid)
        for name in found.splitlines():
            if re.fullmatch(r"HD\+_channel_order_\d{14}\.csv", name.strip()):
                files.append((name.strip(), uuid))
    if not files:
        raise HomeAssistantError("Noch keine native HD+-Exportdatei gefunden.")
    name, uuid = max(files)
    path = "/storage/" + uuid + "/" + name
    quoted = shlex.quote(path)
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
    existing = await manager.store.async_load() or {}
    record = {"name": name, "path": path, "sha256": digest, "base64": base64.b64encode(raw).decode("ascii"), "created": datetime.now(timezone.utc).isoformat()}
    existing["native_original"] = existing.get("native_original") or record
    existing["native_latest"] = record
    existing["guide_order"] = [{"id": i, "name": channels[i]} for i in order]
    await manager.store.async_save(existing)
    # Exact-name matching only; report candidates without changing TV data.
    wanted = {normalized(channels[i]) for i in order}
    scores = {}
    for row in rows:
        for index, value in enumerate(row):
            if normalized(value) in wanted:
                scores[index] = scores.get(index, 0) + 1
    preview = []
    if scores:
        col = max(scores, key=scores.get)
        by_name = {}
        for row in rows:
            if len(row) > col:
                by_name.setdefault(normalized(row[col]), []).append(row[col])
        for pos, i in enumerate(order, 1):
            matches = by_name.get(normalized(channels[i]), [])
            preview.append(f"{pos}. {channels[i]}: " + ("eindeutig" if len(matches)==1 else "mehrdeutig" if matches else "nicht gefunden"))
    manager.notify(f"Original-CSV gesichert: {name}, {size} Bytes, {len(rows)} CSV-Zeilen.\nTV Guide: {len(order)} Sender.\nTrennzeichen: {dialect.delimiter!r}\nErste CSV-Zeilen: {rows[:3]!r}\n" + "\n".join(preview) + "\nNur Vorbereitung; kein Import ausgeführt.")
