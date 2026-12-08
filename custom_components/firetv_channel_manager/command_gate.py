"""Prioritize explicit TV control over read-only sampling.

All operations still share the same lock. Never interrupt a running ADB
command or queue control behind a native import/restore.
"""
import asyncio
from contextlib import asynccontextmanager

from homeassistant.exceptions import HomeAssistantError


@asynccontextmanager
async def background_slot(manager):
    if manager.lock.locked() or getattr(manager, "_foreground_waiting", False):
        yield False
        return
    async with manager.lock:
        manager._background_active = True
        try:
            yield True
        finally:
            manager._background_active = False


@asynccontextmanager
async def foreground_slot(manager):
    if getattr(manager, "_foreground_waiting", False):
        raise HomeAssistantError("Ein TV-Steuerbefehl wird bereits bearbeitet.")
    if manager.lock.locked() and not getattr(manager, "_background_active", False):
        raise HomeAssistantError("Senderverwaltung oder TV-Steuerung läuft bereits.")
    manager._foreground_waiting = True
    acquired = False
    try:
        try:
            # Only a read-only sample can be ahead of this command.
            async with asyncio.timeout(6):
                await manager.lock.acquire()
            acquired = True
        except TimeoutError as exc:
            raise HomeAssistantError("TV-Statusabfrage dauert zu lange; bitte erneut versuchen.") from exc
        yield
    finally:
        if acquired:
            manager.lock.release()
        manager._foreground_waiting = False
