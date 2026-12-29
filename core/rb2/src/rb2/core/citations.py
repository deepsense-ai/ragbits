"""Document sources a tool cites for the answer its turn produces.

A tool cannot emit ``ragbits.document_source`` itself: the name is reserved for the runtime, and the
event needs an assistant message id that does not exist while the tool runs. So it cites onto a
per-turn collector, and the runtime binds what it collected to the next assistant message it sees.
"""

from __future__ import annotations

import contextvars
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from .events import require_text

logger = logging.getLogger("serve")


@dataclass(frozen=True)
class PendingCitation:
    document_id: str
    title: str
    metadata: dict[str, Any] | None = None


@dataclass
class TurnCitations:
    """One turn's cited sources, waiting for the answer they belong to."""

    items: list[PendingCitation] = field(default_factory=list)

    def push(self, citation: PendingCitation) -> None:
        self.items.append(citation)

    def take(self) -> list[PendingCitation]:
        taken, self.items = self.items, []
        return taken


_current: contextvars.ContextVar[TurnCitations | None] = contextvars.ContextVar("rb2_turn_citations", default=None)


def set_turn_citations(citations: TurnCitations) -> contextvars.Token:
    return _current.set(citations)


def reset_turn_citations(token: contextvars.Token) -> None:
    _current.reset(token)


def _reject_keys_json_cannot_keep(value: Any, *, path: str = "metadata", seen: frozenset[int] = frozenset()) -> None:
    """Refuse a mapping key that is not a string.

    ``json.dumps`` coerces bool/int/float/None keys to strings rather than failing, so
    ``{True: "a", "true": "b"}`` silently becomes one entry. ``seen`` names a cycle as a cycle
    instead of letting it surface as a depth error.
    """
    if not isinstance(value, (dict, list, tuple)):
        return
    if id(value) in seen:
        raise ValueError(f"{path} contains a cycle, which JSON cannot represent")
    seen = seen | {id(value)}
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{path} has a non-string key JSON would coerce and merge: {key!r}")
            _reject_keys_json_cannot_keep(item, path=f"{path}[{key!r}]", seen=seen)
    else:
        for index, item in enumerate(value):
            _reject_keys_json_cannot_keep(item, path=f"{path}[{index}]", seen=seen)


def cite_document(document_id: str, title: str, *, metadata: dict[str, Any] | None = None) -> bool:
    """Cite a document for the answer this turn produces (exported as ``rb2.cite_document``).

    ``metadata`` holds public locator details only — a recorded locator grants no access
    — and is kept as a deep JSON copy, so later mutation of the caller's dict cannot rewrite it.

    Raises :class:`ValueError` when the call is wrong: a blank ``document_id`` or ``title``, or
    ``metadata`` JSON cannot carry. Returns ``False``, with a warning, outside a served turn, so the
    same tool runs unchanged in a script or a test.
    """
    require_text(document_id=document_id, title=title)
    if metadata is not None:
        try:
            _reject_keys_json_cannot_keep(metadata)
            # allow_nan=False: the default writes bare NaN/Infinity, which reach the wire as null.
            metadata = json.loads(json.dumps(metadata, allow_nan=False))
        except RecursionError as exc:
            # RecursionError descends from RuntimeError, so the clause below would not see it.
            raise ValueError(f"metadata nests deeper than JSON can carry ({exc})") from exc
        except (TypeError, ValueError) as exc:
            raise ValueError(f"metadata must be JSON-serializable — {exc}") from exc
    pending = _current.get()
    if pending is None:
        logger.warning("cite_document(%r) called outside a served turn, ignored", document_id)
        return False
    pending.push(PendingCitation(document_id=document_id, title=title, metadata=metadata))
    return True


__all__ = [
    "PendingCitation",
    "TurnCitations",
    "cite_document",
    "reset_turn_citations",
    "set_turn_citations",
]
