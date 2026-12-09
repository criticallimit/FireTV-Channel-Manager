"""Short read-only confirmation after explicit TV controls; never replay a key."""
import asyncio
from time import monotonic

DELAYS = (0.5, 0.75, 1.0, 1.5)
DEADLINE_SECONDS = 8.0


def selection(report):
    if not isinstance(report, dict) or report.get("status") != "live_tv":
        return None
    return (report.get("number"), report.get("name"))


def confirmed(report, *, kind, number, name, before):
    current = selection(report)
    if current is None or current == (None, None):
        return False
    if kind == "number":
        # The verified user programme slot is authoritative when available.
        if current[0] is not None:
            return current[0] == number
        return bool(name and current[1] == name)
    if kind == "live_tv":
        return True
    # Channel +/- must show a different actual station. Never assume that the
    # requested key was acted on merely because ADB acknowledged dispatch.
    return before is not None and current != before


class ControlFollowup:
    def __init__(self, *, refresh, observed, spawn, sleep=asyncio.sleep, clock=monotonic,
                 refresh_if=None):
        self.refresh = refresh
        self.refresh_if = refresh_if
        self.observed = observed
        self.spawn = spawn
        self.sleep = sleep
        self.clock = clock
        self.task = None
        self.generation = 0
        self.closed = False
        self.requests = self.reads = self.confirmed = self.expired = 0
        self.pending = None

    def request(self, *, kind, number=None, name=None):
        if self.closed:
            return
        self.requests += 1
        self.generation += 1
        self.pending = (self.generation, kind, number, name,
                        selection(self.observed()), self.clock())
        # Latest command wins, but do not cancel a running ADB read. It may
        # own the transport. One worker consumes the latest pending request.
        if self.task is None or self.task.done():
            self.task = self.spawn(self._run())

    def close(self):
        self.closed = True
        self.generation += 1
        self.pending = None
        # Entry shutdown owns task cancellation. Do not interrupt a read here.

    async def _run(self):
        while not self.closed and self.pending is not None:
            generation, kind, number, name, before, start = self.pending
            self.pending = None
            for delay in DELAYS:
                if self.closed or generation != self.generation:
                    break
                await self.sleep(delay)
                if self.closed or generation != self.generation:
                    break
                if self.clock() - start >= DEADLINE_SECONDS:
                    self.expired += 1
                    break
                # A normal poll may already have confirmed the new selection.
                if confirmed(self.observed(), kind=kind, number=number, name=name, before=before):
                    self.confirmed += 1
                    break
                def needs_read():
                    return (not self.closed and generation == self.generation
                            and self.clock() - start < DEADLINE_SECONDS
                            and not confirmed(self.observed(), kind=kind, number=number,
                                              name=name, before=before))

                if self.refresh_if is None:
                    self.reads += 1
                    await self.refresh()
                elif await self.refresh_if(needs_read):
                    self.reads += 1
                if self.closed or generation != self.generation:
                    break
                if confirmed(self.observed(), kind=kind, number=number, name=name, before=before):
                    self.confirmed += 1
                    break
                if self.clock() - start >= DEADLINE_SECONDS:
                    self.expired += 1
                    break
            else:
                self.expired += 1
