"""Reading this instance's configured dimensions back from its launcher.

The launcher owns the record and cannot push it: its only channels into a running instance are the
environment at spawn and a relay that reaches one healthy instance rather than all of them. So the
instance pulls — once at boot, then on a timer — and replicas converge on their own.

The loop is deliberately dull, because it runs beside a serving process and must never be the reason
one is slow or loud:

- the read is conditional on the document's revision (``If-None-Match``), so a quiet deployment
  costs one small request per interval and no parsing at all;
- the last good set stands through anything — an unreachable launcher, a 500, a document this
  version cannot read. The alternative, dropping to no dimensions, would silently stop annotating a
  conversation because a network blipped;
- a failure is logged once per distinct message rather than once per attempt, so a launcher that is
  down for an hour does not write two thousand identical lines.

Applying is a reference swap on :class:`~rb2.annotations.serve.DimensionProvider`, so a turn in
flight keeps the taxonomy it started with (see that module).
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import httpx

from .llm import AnnotationsDocument

if TYPE_CHECKING:
    from .serve import DimensionProvider

logger = logging.getLogger("annotations")

#: The launcher route this reads. One project's own configuration; the credential says which.
ROUTE = "/ragbits/project/annotations"

#: How long one read may take. Short: the launcher answers out of its own embedded database, and a
#: read that has not landed in five seconds is better retried on the next tick than waited on.
REQUEST_TIMEOUT_S = 5.0


class DimensionPoller:
    """Keeps a :class:`DimensionProvider`'s configured half in step with the launcher's record."""

    def __init__(
        self,
        provider: DimensionProvider,
        url: str,
        token: str,
        *,
        interval_s: float,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._provider = provider
        self._interval_s = interval_s
        self._etag: str | None = None
        self._last_complaint: str | None = None
        # The credential is sent per request rather than configured on the client: the client is
        # injectable so a test can drive the loop over a transport instead of a socket, and a seam
        # that can be substituted must not be one that can silently drop the authorization.
        self._auth = f"Bearer {token}"
        self._http = client or httpx.AsyncClient(
            base_url=url,
            timeout=httpx.Timeout(REQUEST_TIMEOUT_S, connect=REQUEST_TIMEOUT_S),
        )

    async def run(self) -> None:
        """Fetch now, then every ``interval_s`` until cancelled.

        Guarded once more here, over and above :meth:`refresh_once`'s own promise: a bug in one tick
        must cost that tick, not every tick after it. A task that dies quietly leaves an instance
        polling nothing for the rest of its life with one "exception was never retrieved" line at
        shutdown, which is the failure nobody finds. Cancellation is not an exception here and passes
        straight through — it is how the lifespan stops the loop.
        """
        while True:
            try:
                await self.refresh_once()
            except Exception:
                logger.exception("annotation dimension refresh failed; trying again next tick")
            await asyncio.sleep(self._interval_s)

    async def refresh_once(self) -> bool:
        """One conditional read. ``True`` when a new document was applied.

        Never raises: this runs as a background task beside a serving process, and there is no
        failure here worth taking that process down for.
        """
        try:
            headers = {"Authorization": self._auth}
            if self._etag:
                headers["If-None-Match"] = self._etag
            response = await self._http.get(ROUTE, headers=headers)
            if response.status_code == 304:
                return False
            if response.status_code != 200:
                self._complain(f"the launcher answered {response.status_code} for {ROUTE}")
                return False
            document = AnnotationsDocument.model_validate(response.json())
            self._provider.apply_document(document)
        except httpx.HTTPError as exc:
            self._complain(f"could not reach the launcher for {ROUTE}: {exc}")
            return False
        except Exception as exc:  # a document this version cannot read, malformed JSON, or a build bug
            self._complain(f"could not read or apply the annotation dimensions the launcher sent: {exc}")
            return False
        self._etag = response.headers.get("ETag")
        self._last_complaint = None
        logger.info(
            "annotation dimensions revision %s applied (%d configured)",
            document.revision,
            len(document.dimensions),
        )
        return True

    async def aclose(self) -> None:
        await self._http.aclose()

    def _complain(self, message: str) -> None:
        """Log a failure once, not once per tick. A launcher that is unreachable for an hour is one
        line and a stale-but-working taxonomy, not two thousand lines."""
        if message != self._last_complaint:
            self._last_complaint = message
            logger.warning("%s — keeping the dimensions already loaded", message)
