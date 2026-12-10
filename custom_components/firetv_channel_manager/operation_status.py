"""Bounded in-memory operation status for the management frontend."""
from datetime import datetime, timezone

EVENT = "firetv_channel_manager_operation"


class OperationStatus:
    def __init__(self, hass, entry_id):
        self.hass = hass
        self.entry_id = entry_id
        self.sequence = 0
        self.state = {"operation": None, "status": "idle", "message": "", "history": [],
                      "sequence": 0, "updated": None}

    def publish(self, message, *, status=None, operation=None):
        self.sequence += 1
        stamp = datetime.now(timezone.utc).isoformat()
        history = [] if operation is not None else list(self.state["history"])
        history.append({"message": str(message), "time": stamp})
        self.state = {
            "operation": operation if operation is not None else self.state["operation"],
            "status": status if status is not None else self.state["status"],
            "message": str(message),
            "history": history[-80:],
            "sequence": self.sequence,
            "updated": stamp,
        }
        self.hass.bus.async_fire(EVENT, {"entry_id": self.entry_id, **self.snapshot()})

    def snapshot(self):
        return {**self.state, "history": [dict(item) for item in self.state["history"]]}
