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
        status = getattr(manager, "operation_status", None)
        if status is not None and status.state["status"] == "running":
            status.publish("Abbruch angefordert.", status="cancelling")
        return
    if operation != "transfer":
        raise HomeAssistantError("Unbekannte Senderlistenaktion.")
    if manager.lock.locked():
        raise HomeAssistantError("Synchronisierung läuft bereits")
    async with manager.lock:
        transport = getattr(manager, "transport", None)
        coordinator = getattr(manager, "traffic_coordinator", None)
        isolated = False
        status = getattr(manager, "operation_status", None)
        if status is not None:
            status.publish("Vorgang gestartet.", status="running", operation=operation)
        try:
            if transport is not None:
                await transport.begin_maintenance()
                isolated = True
                if coordinator is not None:
                    coordinator.suspend_for_maintenance()
            manager.cancel = False
            try:
                await asyncio.wait_for(
                    manager.synchronize(original=False), timeout=900
                )
            finally:
                refresh = getattr(manager, "programme_refresh", None)
                if refresh is not None:
                    await refresh()
            if status is not None:
                status.publish(status.state["message"], status="completed")
                result = getattr(manager, "notify_result", None)
                if result is not None:
                    result(status.state["message"])
        except asyncio.CancelledError:
            if status is not None:
                status.publish("Vorgang unterbrochen; Ergebnis nicht bestätigt.", status="cancelled")
            raise
        except Exception as exc:
            manager.notify("Synchronisierung gestoppt: " + str(exc))
            result = getattr(manager, "notify_result", None)
            if result is not None:
                result("Synchronisierung fehlgeschlagen: " + str(exc))
            if status is not None:
                status.publish(str(exc), status="error")
            raise HomeAssistantError(str(exc)) from exc
        finally:
            if isolated:
                transport.end_maintenance()
                if coordinator is not None:
                    coordinator.resume_after_maintenance()
