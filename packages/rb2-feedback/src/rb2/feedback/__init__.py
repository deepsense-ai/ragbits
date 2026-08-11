"""Message ratings for the ragbits serving layer — a serve extension.

Thumbs up/down on ONE assistant message, with an optional reason. High volume, idempotent:
re-voting overwrites, un-voting deletes. It is a quality *signal* — a deliberately different
record from a filed bug report (see ``rb2-bugreports``), which is append-only and carries a
triage lifecycle.

Installing this distribution turns the feature on: the ``rb2.extensions`` entry point below
contributes the ``feedback/message_feedback`` table (a :class:`rb2.db.Schema`), the
``/api/feedback`` routes, the ``features.feedback`` announcement the widget renders its thumbs
from, the ``augment_conversation`` hook that seeds those thumbs on replay, and the ``on_erase``
hook that deletes a conversation's ratings inside core's erase transaction.

Everything a client sends crosses a trust boundary here: ``extra="forbid"`` on the request body —
a client cannot smuggle a ``tenant_id``/``user_id`` past the endpoint (identity comes from the
``Principal``, never the payload); ``category`` is a ``Literal`` rather than a CHECK constraint,
so widening the set stays a code change.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator
from rb2.serve.extensions import Extension, TurnHooks

from .store import SCHEMA, FeedbackStore, erase_conversation

Rating = Literal["up", "down"]

#: Why a reply was rated down. Open set by design — widen it here, not in the DDL.
FeedbackCategory = Literal["incorrect", "incomplete", "unsafe", "unhelpful", "slow", "other"]

COMMENT_MAX_CHARS = 4_000
_ID_MAX_CHARS = 200


def _blank_to_none(value: str | None) -> str | None:
    """Whitespace-only text is absence, not content — store NULL rather than '   '."""
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


class FeedbackRequest(BaseModel):
    """A thumbs up/down on one assistant message, with an optional reason and note.

    ``category``/``comment`` distinguish **absent** from **explicitly null**, and the difference is
    load-bearing:

    - *absent* (the widget pressing a thumb) means "set the rating, leave any note I already wrote
      alone". Without this, pressing 👎 a second time — or a rating-only write landing after the
      note it raced — silently destroys text the user typed.
    - *explicitly null* (the note form saving with the fields cleared) means "remove the note".

    They move as a unit: naming either one in the body applies both, because the only client that
    sends them sends them together. ``detail_provided`` is what the store keys the UPDATE off.
    """

    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(min_length=1, max_length=_ID_MAX_CHARS)
    message_id: str = Field(min_length=1, max_length=_ID_MAX_CHARS)
    rating: Rating
    category: FeedbackCategory | None = None
    comment: str | None = Field(default=None, max_length=COMMENT_MAX_CHARS)

    @field_validator("comment")
    @classmethod
    def _normalize_comment(cls, value: str | None) -> str | None:
        return _blank_to_none(value)

    @property
    def detail_provided(self) -> bool:
        """Did the caller speak about the note at all (as opposed to only rating the message)?"""
        return bool({"category", "comment"} & self.model_fields_set)


class _FeedbackHooks(TurnHooks):
    async def augment_conversation(self, principal: Any, db: Any, payload: dict) -> dict:
        """Merge the owner's stored ratings into the replay payload (keyed by message id), so a
        reloaded conversation shows the thumbs the user already gave. Owner-private: a share
        recipient sees none — the owner's ratings are the owner's, not part of what a share
        grants."""
        if not payload.get("owned"):
            payload["feedback"] = {}  # key presence says the feature is on; the ratings stay the owner's
            return payload
        rows = await FeedbackStore(db).aload_feedback(principal.tenant_key, payload["conversation_id"])
        payload["feedback"] = {
            row["message_id"]: {"rating": row["rating"], "category": row["category"], "comment": row["comment"]}
            for row in rows
        }
        return payload


def _config() -> dict:
    return {
        "like": {"enabled": True, "form": None},
        "dislike": {"enabled": True, "form": None},
        # The server owns the reason vocabulary (it validates it on the way in), so the widget
        # renders the choices it is given instead of hardcoding a copy that can drift.
        "categories": list(get_args(FeedbackCategory)),
    }


def extension() -> Extension:
    from .router import router

    return Extension(
        id="feedback",
        schema=SCHEMA,
        on_erase=erase_conversation,
        routers=[router],
        hooks=_FeedbackHooks(),
        ui_dir=Path(__file__).parent / "ui",
        config=_config,
    )


__all__ = [
    "FeedbackCategory",
    "FeedbackRequest",
    "FeedbackStore",
    "Rating",
    "extension",
]
