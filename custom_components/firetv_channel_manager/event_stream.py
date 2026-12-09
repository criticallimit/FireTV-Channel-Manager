"""Filtered native logcat stream over the existing authenticated ADB connection."""
import asyncio
from contextlib import aclosing
START_TIMEOUT_SECONDS = 8

COMMAND = (
    "echo FCM_STREAM_START:$(date +%s); exec logcat -T 1 "
    "-b main -b system -b events -v epoch -s "
    "tvsdk_HbbTvTisSession:I power_screen_state:I power_screen_broadcast_done:I "
    "wm_resume_activity:I wm_pause_activity:I am_resume_activity:I am_pause_activity:I"
)


class NativeEventStream:
    def __init__(self, device, on_ready, on_line, on_lost):
        self.device = device
        self.on_ready, self.on_line, self.on_lost = on_ready, on_line, on_lost
        self.task = None
        self.stopping = False
        self.ready = False
        self.bytes = 0

    def start(self):
        self.task = asyncio.create_task(self.run())

    async def run(self):
        buffer = b""
        try:
            async with aclosing(self.device.streaming_shell(
                    COMMAND, read_timeout_s=float("inf"), decode=False)) as stream:
                # Only startup has a deadline; an established quiet stream
                # can wait indefinitely. Failure discards the connection.
                deadline = asyncio.get_running_loop().time() + START_TIMEOUT_SECONDS
                while True:
                    try:
                        if self.ready:
                            chunk = await anext(stream)
                        else:
                            async with asyncio.timeout_at(deadline):
                                chunk = await anext(stream)
                    except StopAsyncIteration:
                        break
                    self.bytes += len(chunk)
                    lines = (buffer + chunk).split(b"\n")
                    buffer = lines.pop()
                    if len(buffer) > 32768:
                        raise ValueError("Oversized event")
                    for raw in lines:
                        if len(raw) > 32768:
                            raise ValueError("Oversized event")
                        line = raw.decode("utf-8", errors="replace").strip()
                        if line.startswith("FCM_STREAM_START:") and not self.ready:
                            value = line.partition(":")[2]
                            if value.isdigit() and int(value) >= 1000000000:
                                self.ready = True
                                self.on_ready(int(value))
                            else:
                                raise ValueError("Invalid device clock")
                        elif self.ready:
                            self.on_line(line)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            self.ready = False
            if not self.stopping:
                self.on_lost()

    async def stop(self):
        self.stopping = True
        if self.task is not None:
            if not self.task.done():
                self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
