"""Explicit, read-only Turnstile diagnostic; never execute or install APKs."""
import asyncio
import hashlib
import io
import json
import re
import secrets
import shlex
import time
import zipfile
from datetime import timedelta

from homeassistant.exceptions import HomeAssistantError

PACKAGE = "com.amazon.tv.turnstile"
SYSTEM_PACKAGES = ("com.amazon.tv.devicecontrol", "com.amazon.tv.livetv", "com.vewd.core.tis")
SYSTEM_MAX_BYTES = 128 * 1024 * 1024
MAX_BYTES = 32 * 1024 * 1024
DATA_KEY = "firetv_channel_manager_apk_export"
URL = "/api/firetv_channel_manager/turnstile_export/{token}"
TTL = 600


def apk_paths(response):
    lines = [line.strip() for line in response.splitlines() if line.strip()]
    if not 1 <= len(lines) <= 8 or any(not line.startswith("package:") for line in lines):
        raise HomeAssistantError("Turnstile-Paketpfad nicht eindeutig.")
    paths = [line.removeprefix("package:") for line in lines]
    if (len(set(paths)) != len(paths) or
        any(not re.fullmatch(r"/(?:system(?:_ext)?|product|vendor|odm|data/app)/[A-Za-z0-9_./+~=\-@]+\.apk", p)
            or ".." in p.split("/") for p in paths)):
        raise HomeAssistantError("Unerwarteter APK-Pfad.")
    return paths


def build_archive(files):
    out = io.BytesIO()
    metadata = []
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as archive:
        for i, (path, raw, digest) in enumerate(files):
            if hashlib.sha256(raw).hexdigest() != digest:
                raise HomeAssistantError("APK-Prüfsumme falsch.")
            with zipfile.ZipFile(io.BytesIO(raw)) as apk:
                if "AndroidManifest.xml" not in apk.namelist():
                    raise HomeAssistantError("Kein Android-APK-Archiv.")
            name = f"{i+1:02d}_" + path.rsplit("/", 1)[-1]
            archive.writestr(name, raw)
            metadata.append({"filename": name, "bytes": len(raw), "sha256": digest})
        archive.writestr("manifest.json", json.dumps({"package": PACKAGE, "files": metadata}, indent=2))
    return out.getvalue()


async def collect_system(manager):
    """Fixed package allowlist; report missing packages without losing other APKs."""
    if manager.transport is None:
        raise HomeAssistantError("Direkte ADB-Verbindung erforderlich.")
    if manager.lock.locked():
        raise HomeAssistantError("TV-Vorgang läuft. APK-Export nicht gestartet.")
    files, errors, total = [], {}, 0
    async with manager.lock:
        for package in SYSTEM_PACKAGES:
            try:
                paths = apk_paths(await manager.command("pm path " + package))
                for path in paths:
                    remaining = SYSTEM_MAX_BYTES - total
                    if remaining <= 0:
                        raise HomeAssistantError("Gesamtgrößenlimit erreicht.")
                    digest = (await manager.command("sha256sum " + shlex.quote(path))).split()
                    if not digest or not re.fullmatch(r"[a-fA-F0-9]{64}", digest[0]):
                        raise HomeAssistantError("APK-Prüfsumme am Fernseher nicht lesbar.")
                    raw = await manager.transport.pull_apk(path, remaining)
                    if len(raw) > remaining or hashlib.sha256(raw).hexdigest() != digest[0].lower():
                        raise HomeAssistantError("APK-Übertragung oder Prüfsumme ungültig.")
                    total += len(raw)
                    files.append((package, path, raw, digest[0].lower()))
            except (HomeAssistantError, OSError, ValueError) as exc:
                errors[package] = str(exc)
    if not files:
        raise HomeAssistantError("Keine APK exportiert: " + json.dumps(errors, ensure_ascii=False))
    return await manager.hass.async_add_executor_job(build_system_archive, files, errors)


def build_system_archive(files, errors):
    out = io.BytesIO()
    metadata = []
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as archive:
        for i, (package, path, raw, digest) in enumerate(files):
            if package not in SYSTEM_PACKAGES or hashlib.sha256(raw).hexdigest() != digest:
                raise HomeAssistantError("APK-Identität oder Prüfsumme ungültig.")
            with zipfile.ZipFile(io.BytesIO(raw)) as apk:
                if "AndroidManifest.xml" not in apk.namelist():
                    raise HomeAssistantError("Kein Android-APK-Archiv.")
            name = package + "/" + f"{i+1:02d}_" + path.rsplit("/", 1)[-1]
            archive.writestr(name, raw)
            metadata.append({"package": package, "filename": name, "bytes": len(raw), "sha256": digest})
        archive.writestr("manifest.json", json.dumps({"packages": list(SYSTEM_PACKAGES),
            "files": metadata, "errors": errors}, indent=2, ensure_ascii=False))
    return out.getvalue()


async def collect(manager):
    if manager.transport is None:
        raise HomeAssistantError("Direkte ADB-Verbindung erforderlich.")
    if manager.lock.locked():
        raise HomeAssistantError("TV-Vorgang läuft. APK-Export nicht gestartet.")
    async with manager.lock:
        paths = apk_paths(await manager.command("pm path " + PACKAGE))
        files, total = [], 0
        for path in paths:
            digest = (await manager.command("sha256sum " + shlex.quote(path))).split()
            if not digest or not re.fullmatch(r"[a-fA-F0-9]{64}", digest[0]):
                raise HomeAssistantError("APK-Prüfsumme am Fernseher nicht lesbar.")
            raw = await manager.transport.pull_apk(path, MAX_BYTES - total)
            total += len(raw)
            if total > MAX_BYTES or hashlib.sha256(raw).hexdigest() != digest[0].lower():
                raise HomeAssistantError("APK-Übertragung oder Prüfsumme ungültig.")
            files.append((path, raw, digest[0].lower()))
    return await manager.hass.async_add_executor_job(build_archive, files)


def download_store(hass):
    """Register once; an expiring signed URL is used instead of public www."""
    from aiohttp import web
    from homeassistant.components.http import HomeAssistantView
    if DATA_KEY in hass.data:
        return hass.data[DATA_KEY]
    store = {}
    class DownloadView(HomeAssistantView):
        url = URL
        name = "api:firetv_channel_manager:turnstile_export"
        requires_auth = True

        async def get(self, request, token):
            if token != store.get("token") or time.monotonic() >= store.get("expires", 0):
                raise web.HTTPNotFound()
            raw = store.pop("raw", None)
            if raw is None:
                raise web.HTTPNotFound()
            filename = store.get("filename", "FireTV-Turnstile-Export.zip")
            store.clear()
            return web.Response(body=raw, content_type="application/zip", headers={
                "Content-Disposition": 'attachment; filename="' + filename + '"',
                "Cache-Control": "no-store",
            })
    hass.http.register_view(DownloadView())
    hass.data[DATA_KEY] = store
    return store


async def export_turnstile(manager, *, system=False):
    from homeassistant.components.http.auth import async_sign_path
    store = download_store(manager.hass)
    raw = await (collect_system(manager) if system else collect(manager))
    token = secrets.token_urlsafe(24)
    link = async_sign_path(manager.hass, URL.format(token=token), timedelta(seconds=TTL))
    store.clear()
    store.update(token=token, raw=raw, expires=time.monotonic()+TTL,
                 filename="FireTV-System-Export.zip" if system else "FireTV-Turnstile-Export.zip")
    # One-shot memory cleanup, no polling or background device queries.
    def expire():
        if store.get("token") == token:
            store.clear()
    asyncio.get_running_loop().call_later(TTL, expire)
    return link
