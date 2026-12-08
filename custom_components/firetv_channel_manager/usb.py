"""On-demand management of native HD+ exports; never format a volume."""
import hashlib
import re
import shlex

from homeassistant.exceptions import HomeAssistantError

VOLUME = re.compile(r"(?m)^public:[0-9,]+\s+mounted\s+([A-Fa-f0-9]{4}-[A-Fa-f0-9]{4})\s*$")
CHANNEL_FILE = re.compile(r"HD\+_channel_order_\d{14}(?:_TVGuide)?\.csv(?:\.part)?")
MARKER = "FCM_USB_LIST_END"


def protected_paths(data):
    """Keep every stored backup, import, verification and diagnostic reference."""
    paths = set()
    def visit(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key != "usb_managed_paths":
                    visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
        elif isinstance(value, str) and value.startswith("/storage/") and "\n" not in value:
            paths.add(value)
    visit(data)
    return paths | {path + ".part" for path in paths}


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
    protected = protected_paths(data)
    # Keep the newest complete native list even if it is not in HA storage.
    for folder in (root, sub):
        complete = sorted(name for parent, name in entries if parent == folder
                          and CHANNEL_FILE.fullmatch(name) and not name.endswith(".part"))
        if complete:
            protected.add(folder + "/" + complete[-1])
    result = []
    for folder, name in sorted(set(entries)):
        path = folder + "/" + name
        status = ("protected" if path in protected else
                  "old_channel_file" if CHANNEL_FILE.fullmatch(name) else "other")
        result.append({"name": name, "path": path, "status": status,
                       "deletable": status == "old_channel_file"})
    return {"volume": root, "entries": result}, data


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
        if not confirm:
            return {"volume": report["volume"], "preview": True, "candidates": eligible}
        deleted, skipped = [], []
        for candidate in eligible:
            (deleted if await remove_file(manager, candidate) else skipped).append(candidate)
        return {"volume": report["volume"], "preview": False, "deleted": deleted, "skipped": skipped}


async def cleanup_after_verified_sync(manager, fresh_path, current, data):
    """Called under the existing manager lock, only after successful HD+ verification."""
    managed = dict(data.get("usb_managed_paths") or {})
    for path, digest in (
        (fresh_path, hashlib.sha256(current).hexdigest()),
        ((data.get("staged") or {}).get("path"), (data.get("staged") or {}).get("sha256")),
        ((data.get("last_verification") or {}).get("path"), (data.get("last_verification") or {}).get("sha256")),
    ):
        if isinstance(path, str) and isinstance(digest, str):
            managed[path] = digest
    data["usb_managed_paths"] = managed
    await manager.store.async_save(data)
    report, _ = await snapshot(manager)
    deleted = 0
    for entry in report["entries"]:
        path = entry["path"]
        if manager.cancel:
            break
        if entry["deletable"] and path in managed and await remove_file(manager, path, managed[path]):
            managed.pop(path)
            deleted += 1
    data["usb_managed_paths"] = managed
    await manager.store.async_save(data)
    return deleted
