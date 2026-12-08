"""Shared explicit maintenance actions; no extra device buttons."""
import asyncio
from homeassistant.exceptions import HomeAssistantError


async def run_operation(manager, operation):
    if operation == "cancel":
        manager.cancel = True
        return
    if operation not in ("transfer", "original", "diagnose_csv"):
        raise HomeAssistantError("Unbekannte Senderlistenaktion.")
    if manager.lock.locked():
        raise HomeAssistantError("Sicherung läuft bereits")
    async with manager.lock:
        try:
            if operation in ("transfer", "original"):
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
