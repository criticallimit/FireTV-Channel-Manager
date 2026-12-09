"""Shared explicit maintenance actions; no extra device buttons."""
import asyncio
from contextlib import asynccontextmanager
from homeassistant.exceptions import HomeAssistantError


@asynccontextmanager
async def control_access(manager):
    """Wait for a routine read; never interrupt maintenance or run in parallel."""
    if manager.lock.locked() and not getattr(manager, "playback_reading", False):
        raise HomeAssistantError("TV-Vorgang läuft bereits. Steuerung vorübergehend gesperrt.")
    async with manager.lock:
        yield


async def run_operation(manager, operation):
    if operation == "cancel":
        manager.cancel = True
        return
    if operation not in ("transfer", "original", "diagnose_csv"):
        raise HomeAssistantError("Unbekannte Senderlistenaktion.")
    if manager.lock.locked():
        raise HomeAssistantError("Sicherung läuft bereits")
    async with manager.lock:
        transport = getattr(manager, "transport", None)
        coordinator = getattr(manager, "traffic_coordinator", None)
        isolated = False
        try:
            if operation in ("transfer", "original"):
                if transport is not None:
                    await transport.begin_maintenance()
                    isolated = True
                    if coordinator is not None:
                        coordinator.suspend_for_maintenance()
                manager.cancel = False
                try:
                    await asyncio.wait_for(
                        manager.synchronize(original=operation == "original"), timeout=900
                    )
                finally:
                    refresh = getattr(manager, "programme_refresh", None)
                    if refresh is not None:
                        await refresh()
            else:
                await manager.diagnosis()
        except Exception as exc:
            manager.notify("Sicherung gestoppt: " + str(exc))
            raise HomeAssistantError(str(exc)) from exc
        finally:
            if isolated:
                transport.end_maintenance()
                if coordinator is not None:
                    coordinator.resume_after_maintenance()
