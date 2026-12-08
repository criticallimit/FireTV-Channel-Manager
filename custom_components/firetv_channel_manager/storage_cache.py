"""Revision tracking for the existing HA channel archive, not a second archive."""

class RevisionStore:
    """Expose the underlying Store API and invalidate derived snapshots on writes."""
    def __init__(self, store):
        self.store = store
        self.revision = 0

    async def async_load(self):
        return await self.store.async_load()

    async def async_save(self, data):
        # A failed or concurrent write must invalidate any derived snapshot too.
        self.revision += 1
        try:
            return await self.store.async_save(data)
        finally:
            self.revision += 1
