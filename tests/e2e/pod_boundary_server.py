"""The agent behind the pod-boundary cancellation test — mounted over the reference image's
``/app/server.py`` so the image under test is exactly the one a provider runs, with an agent whose
teardown can be observed from outside the container.

It streams ``tick`` forever, like a real agent mid-generation, and leaves two marks in the state
directory (``RAGBITS_STATE_DIR``, the claim a provider mounts at ``/var/lib/ragbits``): ``ticks`` is
rewritten on every frame, so a reader can tell whether the work is still running; ``torn-down`` is
written only when the generator's ``finally`` ran *to completion* — the await in there stands for the
SDK teardown a real adapter does (terminating a subprocess, aborting a stream), which is the exact
await an interrupted shutdown would leave unfinished.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import uvicorn
from ag_ui.core import RunStartedEvent, TextMessageContentEvent, TextMessageStartEvent
from rb2.serve.app import build_fastapi_app
from rb2.serve.config import serve_bind_kwargs

STATE = Path(os.environ["RAGBITS_STATE_DIR"])
TICK_INTERVAL_S = 0.05
TEARDOWN_S = 0.3  # what a real SDK's teardown costs — must fit inside the grace period


class ForeverAdapter:
    sdk = "forever"

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        ticks = 0
        try:
            while True:
                ticks += 1
                (STATE / "ticks").write_text(str(ticks))
                yield TextMessageContentEvent(message_id="m1", delta="tick")
                await asyncio.sleep(TICK_INTERVAL_S)
        finally:
            await asyncio.sleep(TEARDOWN_S)
            (STATE / "torn-down").write_text(json.dumps({"ticks": ticks, "at": time.time()}))


if __name__ == "__main__":
    uvicorn.run(build_fastapi_app(adapters={"forever": ForeverAdapter()}), **serve_bind_kwargs())
