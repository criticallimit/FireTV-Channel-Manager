"""On-demand management of native HD+ exports; never format a volume."""
import asyncio
import base64
import hashlib
import re
import shlex

from homeassistant.exceptions import HomeAssistantError

VOLUME = re.compile(r"(?m)^public:[0-9,]+\s+mounted\s+([A-Fa-f0-9]{4}-[A-Fa-f0-9]{4})\s*$")
CHANNEL_FILE = re.compile(r"HD\+_channel_order_\d{14}(?:_TVGuide)?\.csv(?:\.part)?")
MARKER = "FCM_USB_LIST_END"


def valid_copy(record, content_key, hash_key):
    try:
        raw = base64.b64decode(record[content_key], validate=True)
        return bool(raw) and hashlib.sha256(raw).hexdigest() == record[hash_key]
    except (KeyError, TypeError, ValueError):
        return False


def verified_current(data):
    """Retire TV copies only with verified local original, target and actual."""
    if data.get("broadcast_experimental_active"):
        return None
    original = data.get("native_original") or {}
    staged = data.get("staged") or {}
    verification = data.get("last_verification") or {}
    trace = data.get("import_trace") or {}
    path = verification.get("path", "")
    if (not verification.get("verified") or not verification.get("same_inventory")
            or not verification.get("unique_slots") or verification.get("differences")
            or verification.get("expected_sha256") != staged.get("sha256")
            or not isinstance(path, str)
            or not re.fullmatch(r"/storage/[A-Fa-f0-9]{4}-[A-Fa-f0-9]{4}/(?:FireTVChannelManager/)?HD\+_channel_order_\d{14}(?:_TVGuide)?\.csv", path)):
        return None
    if (trace.get("sha256") == staged.get("sha256") and trace.get("status") != "completed"
            and (trace.get("captured") or trace.get("created") or "") > (verification.get("created") or "")):
        return None
    if not (valid_copy(original, "base64", "sha256")
            and valid_copy(verification, "actual_base64", "sha256")
            and valid_copy(verification, "expected_base64", "expected_sha256")):
        return None
    return path, verification["sha256"]


async def snapshot(manager):
    volumes = sorted(set(VOLUME.findall(await manager.command("sm list-volumes public"))))
    if len(volumes) != 1:
        raise HomeAssistantError("USB-Datenträger nicht eindeutig. Keine Datei verändert.")
    root = "/storage/" + volumes[0]
    async def names(folder):
        result = await manager.command("ls -1A " + shlex.quote(folder) + " && echo " + MARKER)
        lines = result.splitlines()
        if not lines or lines[-1] != MARKER:
            raise HomeAssistantError("USB-Datenträger konnte nicht gelesen werden.")
        return [line for line in lines[:-1] if line and "/" not in line and line not in (".", "..")]
    entries = [(root, name) for name in await names(root)]
    sub = root + "/FireTVChannelManager"
    if (root, "FireTVChannelManager") in entries:
        q = shlex.quote(sub)
        if (await manager.command(f"test -d {q} && test ! -L {q} && echo FCM_DIR")).strip() == "FCM_DIR":
            entries += [(sub, name) for name in await names(sub)]
    data = await manager.store.async_load() or {}
    current = verified_current(data)
    paths = {folder + "/" + name for folder, name in entries}
    keep = current[0] if current and current[0] in paths else None
    if keep is not None:
        q = shlex.quote(keep)
        parent = shlex.quote(keep.rsplit("/", 1)[0])
        response = await manager.command(f"test -d {parent} && test ! -L {parent} && test -f {q} && test ! -L {q} && sha256sum {q}")
        if response.split()[:1] != [current[1]]:
            keep = None
    result = []
    for folder, name in sorted(set(entries)):
        path = folder + "/" + name
        status = ("current" if path == keep else
                  ("old_channel_file" if keep else "protected") if CHANNEL_FILE.fullmatch(name) else "other")
        result.append({"name": name, "path": path, "status": status,
                       "deletable": status == "old_channel_file"})
    return {"volume": root, "current": keep, "entries": result}, data


async def remove_file(manager, path, digest=None):
    """The caller must select an exact, currently listed eligible path."""
    q = shlex.quote(path)
    parent = shlex.quote(path.rsplit("/", 1)[0])
    guard = f"test -d {parent} && test ! -L {parent} && test -f {q} && test ! -L {q}"
    if digest is not None:
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            return False
        # Automatic cleanup must not remove a replacement with different bytes.
        guard += f" && test \"$(sha256sum {q} | cut -d ' ' -f 1)\" = {digest}"
    result = await manager.command(f"{guard} && rm -f {q} && echo FCM_USB_DELETED")
    return result.strip() == "FCM_USB_DELETED"


async def usb_action(manager, action, *, path=None, confirm=False):
    if manager.lock.locked():
        raise HomeAssistantError("TV-Vorgang läuft. Keine USB-Datei verändert.")
    async with manager.lock:
        report, _ = await snapshot(manager)
        if action == "list":
            return report
        eligible = [entry["path"] for entry in report["entries"] if entry["deletable"]]
        if action == "delete":
            if path not in eligible:
                raise HomeAssistantError("Datei nicht gefunden oder geschützt. Keine Datei verändert.")
            eligible = [path]
        elif action != "cleanup":
            raise HomeAssistantError("Unbekannte USB-Aktion.")
        if confirm and not report["current"]:
            raise HomeAssistantError("Kein aktueller, vollständig verifizierter Export mit Originalsicherung. Keine Datei gelöscht.")
        if not confirm:
            return {"volume": report["volume"], "preview": True, "candidates": eligible}
        deleted, skipped = [], []
        for candidate in eligible:
            (deleted if await remove_file(manager, candidate) else skipped).append(candidate)
        return {"volume": report["volume"], "preview": False, "deleted": deleted, "skipped": skipped}


async def cleanup_after_verified_sync(manager):
    """Existing operation lock is held; never touch HA backups or unrelated files."""
    report, _ = await snapshot(manager)
    if not report["current"]:
        raise HomeAssistantError("Aktueller Export oder lokale Sicherung nicht verifiziert.")
    deleted, skipped = [], []
    for entry in report["entries"]:
        if manager.cancel:
            raise HomeAssistantError("USB-Bereinigung abgebrochen.")
        if entry["deletable"]:
            path = entry["path"]
            (deleted if await remove_file(manager, path) else skipped).append(path)
    if skipped:
        raise HomeAssistantError(f"{len(deleted)} entfernt, {len(skipped)} nicht gelöscht.")
    return len(deleted)


def format_usb_report(report):
    labels = {"current": "Aktuell – bleibt erhalten", "protected": "Geschützt",
              "old_channel_file": "Alt – löschbar", "other": "Unverändert"}
    if "entries" in report:
        lines = [report["volume"], "Aktueller Export: " + (report["current"] or "nicht verifiziert"), ""]
        lines.extend(f"{labels[entry['status']]}: {entry['path']}" for entry in report["entries"])
        return "\n".join(lines)
    return (f"{len(report['deleted'])} alte Dateien gelöscht. "
            f"{len(report['skipped'])} nicht gelöscht.\n" + "\n".join(report["deleted"] + report["skipped"]))

async def storage_status(manager):
    """Read storage manager state without modifying a disk."""
    result = {}
    for key, command in (("virtual_enabled", "getprop persist.sys.virtual_disk"),
                         ("disks", "sm list-disks"),
                         ("volumes", "sm list-volumes all")):
        raw = await manager.command(command + " && echo FCM_STORAGE_OK")
        lines = raw.splitlines()
        if not lines or lines[-1].strip() != "FCM_STORAGE_OK":
            raise HomeAssistantError("Speicherstatus nicht eindeutig lesbar.")
        result[key] = "\n".join(lines[:-1]).strip()
    result["mounted_public"] = sorted(set(VOLUME.findall(result["volumes"])))
    return result


def virtual_mount_identity(report):
    """Match the exact virtual disk and its current private volume in dumpsys."""
    disk = report.get("disks", "")
    details = report.get("mount_details") or ""
    if not re.fullmatch(r"disk:\d+,\d+", disk):
        return False
    if report.get("virtual_enabled") != "true":
        return False
    # Historical Records are not evidence of an attached disk.
    current = details.split("\nRecords:", 1)[0]
    sections = re.split(r"(?m)^\s*(DiskInfo|VolumeInfo)\{([^}]+)\}:\s*$", current)
    blocks = [(sections[i], sections[i+1], sections[i+2])
              for i in range(1, len(sections)-2, 3)]
    disks = [(key, body) for kind, key, body in blocks if kind == "DiskInfo"]
    if len(disks) != 1 or disks[0][0] != disk:
        return False
    body = disks[0][1]
    if not (re.search(r"(?:^|\s)size=536870912(?:\s|$)", body)
            and re.search(r"(?:^|\s)label=Virtual(?:\s|$)", body)
            and re.search(r"(?:^|\s)sysPath=/sys/virtual(?:\s|$)", body)):
        return False
    live = re.findall(r"(?m)^(private:\d+,\d+)\s+mounted\s+([0-9a-fA-F-]{36})\s*$",
                      report.get("volumes", ""))
    if len(live) != 1 or report.get("private_uuids") != [live[0][1]]:
        return False
    volume_id, uuid = live[0]
    matches = [body for kind, key, body in blocks
               if kind == "VolumeInfo" and key == volume_id]
    if len(matches) != 1:
        return False
    body = matches[0]
    return all(re.search(r"(?:^|\s)" + re.escape(value) + r"(?:\s|$)", body)
               for value in ("type=PRIVATE", "diskId=" + disk, "state=MOUNTED",
                             "fsUuid=" + uuid, "path=/mnt/expand/" + uuid))


async def private_storage_diagnostics(manager, report):
    """Report evidence only; absence of package paths does not prove emptiness."""
    for key, command in (("primary_storage_uuid", "sm get-primary-storage-uuid"),
                         ("package_paths", "pm list packages -f"),
                         ("mount_details", "dumpsys mount")):
        try:
            raw = await manager.command(command + " && echo FCM_STORAGE_OK")
            lines = raw.splitlines()
            report[key] = ("\n".join(lines[:-1]).strip()
                           if lines and lines[-1].strip() == "FCM_STORAGE_OK" else None)
        except Exception:
            report[key] = None
    private_uuids = re.findall(r"(?m)^private:[0-9,]+\s+\S+\s+([0-9a-fA-F-]{36})\s*$", report["volumes"])
    paths = report.pop("package_paths")
    report["private_uuids"] = private_uuids
    report["packages_on_private"] = (None if paths is None else [
        line for line in paths.splitlines()
        if any("/mnt/expand/" + uuid + "/" in line for uuid in private_uuids)])
    report["primary_on_private"] = (None if not report["primary_storage_uuid"] else
        report["primary_storage_uuid"] in private_uuids)
    # Verify the kernel device and its backing file, not just a disk number.
    # A missing or restricted sysfs entry is unknown, never positive evidence.
    report["virtual_disk_identity"] = None
    disk = re.fullmatch(r"disk:([0-9]+),([0-9]+)", report["disks"])
    if disk and report["virtual_enabled"] == "true":
        node = "/sys/dev/block/" + disk[1] + ":" + disk[2]
        try:
            raw = await manager.command(
                f"cat {node}/loop/backing_file && echo FCM_STORAGE_OK")
            lines = raw.splitlines()
            if lines and lines[-1].strip() == "FCM_STORAGE_OK":
                backing = "\n".join(lines[:-1]).strip()
                report["virtual_disk_identity"] = (
                    backing == "/data/misc/vold/virtual_disk")
        except Exception:
            pass
    report["virtual_mount_identity"] = virtual_mount_identity(report)
    report["safe_to_format"] = False
    return report


async def convert_virtual_disk(manager, report, *, confirm_uuid, accept_data_loss):
    """Explicit destructive conversion of an identified, non-primary virtual disk."""
    report = await private_storage_diagnostics(manager, report)
    disk = re.fullmatch(r"disk:([0-9]+),([0-9]+)", report["disks"])
    uuids = report["private_uuids"]
    # No claim of emptiness: shell cannot inspect every adopted-storage file.
    # Require explicit acknowledgement of loss, even with no visible apps.
    eligible = (
        disk is not None
        and (report["virtual_disk_identity"] is True
             or (report["virtual_disk_identity"] is None and report["virtual_mount_identity"]))
        and report["virtual_enabled"] == "true"
        and len(uuids) == 1
        and report["primary_storage_uuid"] == "null"
        and report["primary_on_private"] is False
        and report["packages_on_private"] == []
        and bool(report["mount_details"])
        and not any(line.startswith("public:") for line in report["volumes"].splitlines())
    )
    if not eligible or accept_data_loss is not True or confirm_uuid != uuids[0]:
        return {**report, "changed": False, "status": "conversion_blocked",
                "conversion_eligible": eligible}
    # Recheck storage inventory and backing file immediately before dispatch.
    latest = await storage_status(manager)
    if any(latest[key] != report[key] for key in ("virtual_enabled", "disks", "volumes")):
        raise HomeAssistantError("Speicherzustand geändert. Keine Formatierung.")
    node = "/sys/dev/block/" + disk[1] + ":" + disk[2]
    # Revalidate the chosen identity source and exact live inventory at dispatch.
    if report["virtual_disk_identity"] is True:
        identity_guard = f'test "$(cat {node}/loop/backing_file)" = /data/misc/vold/virtual_disk'
    else:
        latest = await private_storage_diagnostics(manager, latest)
        if (not latest["virtual_mount_identity"]
                or latest["virtual_disk_identity"] is False
                or latest["primary_storage_uuid"] != "null"
                or latest["packages_on_private"] != []):
            raise HomeAssistantError("Speicheridentität geändert. Keine Formatierung.")
        # Compare the live disk/volume section, not timestamps in historical records.
        live_details = latest["mount_details"].split("\nRecords:", 1)[0].rstrip()
        identity_guard = ('test "$(dumpsys mount | sed \'/^Records:/,$d\' | sed \'s/[[:space:]]*$//\')" = '
                          + shlex.quote("\n".join(line.rstrip() for line in live_details.splitlines())))
    command = (identity_guard
               + f' && test "$(sm list-disks)" = {shlex.quote(report["disks"])}'
               + f' && test "$(sm list-volumes all)" = {shlex.quote(report["volumes"])}'
               + f' && test "$(sm get-primary-storage-uuid)" = null'
               + f' && sm partition {disk[0]} public && echo FCM_STORAGE_OK')
    raw = await manager.command(command)
    if raw.strip() != "FCM_STORAGE_OK":
        raise HomeAssistantError("Umwandlung nicht bestätigt. Nicht automatisch wiederholt.")
    for _ in range(10):
        await asyncio.sleep(1)
        latest = await storage_status(manager)
        if (latest["disks"] == report["disks"]
                and len(latest["mounted_public"]) == 1
                and not any(line.startswith("private:") for line in latest["volumes"].splitlines())):
            root = "/storage/" + latest["mounted_public"][0]
            raw = await manager.command(f"test -d {shlex.quote(root)} && test -w {shlex.quote(root)} && echo FCM_STORAGE_OK")
            if raw.strip() == "FCM_STORAGE_OK":
                return {**latest, "changed": True, "status": "converted", "volume": root}
    return {**latest, "changed": True, "status": "conversion_mount_unconfirmed"}


async def usb_provision(manager, *, create=False, confirm_uuid=None, accept_data_loss=False):
    """Enable a virtual disk or explicitly request a guarded public conversion."""
    if manager.lock.locked():
        raise HomeAssistantError("TV-Vorgang läuft. Kein Datenträger verändert.")
    async with manager.lock:
        report = await storage_status(manager)
        if not create:
            if any(line.startswith("private:") for line in report["volumes"].splitlines()):
                return await private_storage_diagnostics(manager, report)
            return report
        if report["mounted_public"]:
            return {**report, "changed": False, "status": "existing_public"}
        if confirm_uuid is not None or accept_data_loss:
            return await convert_virtual_disk(manager, report, confirm_uuid=confirm_uuid,
                                              accept_data_loss=accept_data_loss)
        if report["virtual_enabled"] not in ("", "0", "false"):
            return {**report, "changed": False, "status": "already_enabled_or_unknown"}
        if report["disks"] or any(line.startswith("public:") for line in report["volumes"].splitlines()):
            raise HomeAssistantError("Vorhandener Datenträger erkannt. Keine Änderung.")
        raw = await manager.command("sm set-virtual-disk true && echo FCM_STORAGE_OK")
        if raw.strip() != "FCM_STORAGE_OK":
            raise HomeAssistantError("Aktivierung nicht bestätigt. Nicht automatisch wiederholt.")
        for _ in range(5):
            await asyncio.sleep(1)
            report = await storage_status(manager)
            if report["mounted_public"]:
                return {**report, "changed": True, "status": "mounted"}
        return {**report, "changed": True, "status": "enabled_mount_unconfirmed"}


async def ensure_sync_storage(manager):
    """Prepare storage within the existing exclusive synchronization operation.

    Never convert a pre-existing private volume without explicit consent.
    """
    def cancelled():
        if getattr(manager, "cancel", False):
            raise HomeAssistantError("Synchronisierung abgebrochen.")

    cancelled()
    report = await storage_status(manager)
    created = False
    if not report["mounted_public"]:
        if report["disks"] or report["virtual_enabled"] not in ("", "0", "false"):
            raise HomeAssistantError(
                "USB-Speicher nicht öffentlich eingebunden. USB-Speicherstatus prüfen; "
                "eine bestehende private Partition darf nur ausdrücklich bestätigt umgewandelt werden.")
        if any(line.startswith(("public:", "private:")) for line in report["volumes"].splitlines()):
            raise HomeAssistantError("Vorhandene Partition erkannt. Keine automatische Änderung.")
        cancelled()
        raw = await manager.command(
            'test -z "$(sm list-disks)" && sm set-virtual-disk true && echo FCM_STORAGE_OK')
        if raw.strip() != "FCM_STORAGE_OK":
            raise HomeAssistantError("USB-Aktivierung nicht bestätigt. Keine Wiederholung.")
        created = True
        for _ in range(10):
            await asyncio.sleep(1)
            cancelled()
            report = await storage_status(manager)
            if report["mounted_public"] or any(line.startswith("private:") for line in report["volumes"].splitlines()):
                break
    if len(report["mounted_public"]) != 1:
        raise HomeAssistantError("Kein eindeutig eingebundener öffentlicher USB-Speicher. "
                                 "USB-Speicherstatus prüfen; keine automatische Formatierung.")
    root = "/storage/" + report["mounted_public"][0]
    cancelled()
    raw = await manager.command(
        f"test -d {shlex.quote(root)} && test -w {shlex.quote(root)} && echo FCM_STORAGE_OK")
    if raw.strip() != "FCM_STORAGE_OK":
        raise HomeAssistantError("USB-Speicher nicht beschreibbar. Keine Sender verändert.")
    return {"volume": root, "created": created}
