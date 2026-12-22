"""Observe persisted task state across the web, MCP and worker processes."""

import asyncio
from contextlib import aclosing

from watchfiles import awatch

ANALYSIS_PREVIEW_PREFIX = "openquantlab:analysis-preview:"
ANALYSIS_REASONING_PREFIX = "openquantlab:analysis-reasoning:"
ANALYSIS_THINKING_PREFIX = "openquantlab:analysis-thinking:"
CRON_LOG_PREFIX = "openquantlab:cron-log:"
SCHEDULED_LOG_STATE_PREFIX = "openquantlab:scheduled-log-state:"


async def stream_state(directory, read, *, active, matches):
    # Read once for reconnects and already-finished jobs. A bounded server-side
    # recheck covers writes before the watcher starts and a crashed worker.
    async with aclosing(awatch(
        directory, watch_filter=lambda _change, path: matches(path),
        debounce=100, step=50, rust_timeout=1_000, yield_on_timeout=True,
    )) as changes:
        previous = object()
        while True:
            current = await asyncio.to_thread(read)
            if current != previous:
                yield current
                previous = current
            if current.get("status") not in active:
                return
            await anext(changes)
