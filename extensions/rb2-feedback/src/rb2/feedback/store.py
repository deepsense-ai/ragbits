"""redb store for message ratings and conversation ratings. This extension owns the
``feedback/message_feedback`` and ``feedback/conversation_ratings`` tables;
core never touches it — conversation erasure reaches it only through the extension's ``on_erase``
seam (see ``__init__.extension``), which scrubs the rating rather than deleting it (ADR 0064).

Every write is one short transaction scoped to the ``feedback`` module: the core conversation row
is read inside it (reads may cross namespaces), the owner/gravestone predicate is applied in
Python, and the rating row is get-merged-put — the redb equivalent of the old single
``INSERT .. SELECT WHERE EXISTS .. ON CONFLICT DO UPDATE`` statement, race-free under the
database's exclusive writer.

Every write names its scope — ``Context(tenant_id, conversation_id)`` (ADR 0033). The tenant is
already in the key, but the conversation reaches the change envelope only from the context, and
without it an erase of that conversation leaves the rating's queued envelope in the outbox.
"""

from __future__ import annotations

from rb2.db import Context, Database, ModuleHandle, ReadView, Schema, WriteView
from rb2.ext.record import CONVERSATIONS, Erased, now_utc, owned_by

#: The extension id — durable, spelled once (ADR 0020): the entry point, ``Extension.id``
#: and the storage module handle all read it.
EXTENSION_ID = "feedback"
FEEDBACK_MODULE = ModuleHandle(EXTENSION_ID)

# -> {user_id, rating, category, comment, created_at, updated_at}
# message_id is the AG-UI message id (TEXT_MESSAGE_START.messageId). The key mirrors the old
# PRIMARY KEY, so per-conversation loads and erasure are one prefix scan/delete.
FEEDBACK = FEEDBACK_MODULE.table("message_feedback", key=("tenant_id", "conversation_id", "message_id"))

# -> {user_id, rating, rated_at, first_rated_at}
# A conversation rating (ADR 0287): the owner's one current 0-5 rating of a whole conversation.
# Its own table, never a message_feedback row — the thumbs keep their shape and their sinks.
CONVERSATION_RATINGS = FEEDBACK_MODULE.table("conversation_ratings", key=("tenant_id", "conversation_id"))


def _upgrade(view: WriteView, from_version: int) -> None:  # noqa: ARG001 - a new, empty table
    """v1 -> v2 adds ``conversation_ratings`` and writes nothing: no conversation gains a rating."""


SCHEMA = Schema(version=2, tables=[FEEDBACK, CONVERSATION_RATINGS], upgrade=_upgrade)


def _conversation_owned(
    view: ReadView, tenant_id: str, conversation_id: str, user_id: str | None, *, allow_null_owner: bool
) -> bool:
    """The live-and-owned conversation predicate the old ``WHERE EXISTS`` enforced: the row must
    exist, must not be an erased gravestone, and must be the caller's (``allow_null_owner`` is the
    auth-disabled escape hatch, exactly :func:`rb2.core.store.owned_by`)."""
    row = view.get(CONVERSATIONS, (tenant_id, conversation_id))
    if row is None or row.get("status") == "deleted":
        return False
    return owned_by(row.get("user_id"), user_id, allow_null_owner=allow_null_owner)


def erase_conversation(view: WriteView, tenant_id: str, conversation_id: str) -> Erased:
    """The extension's ``on_erase`` hook: the rating survives the conversation it rated, scrubbed
    exactly the way a retention purge already scrubs one — the ``comment`` goes, because the words
    a person wrote are content, and ``rating``/``category`` stay, because a closed label set with
    no free text says nothing about what was said. ``user_id`` goes with the identity.

    What is left is "somebody was happy with a message here", against a conversation that is by
    then a gravestone: no quote, no person, nothing to read. Deleting it outright — which is what
    this hook used to do — took the row out of the operator's Reports tab as well, so a thumbs-up
    somebody left last month vanished the day its author cleared their own history
    (ADR 0064). The scrubbed rows travel with the erase command so the aggregate keeps them
    too (ADR 0063)."""
    scrubbed: list[dict] = []
    for key, row in view.prefix(FEEDBACK, tenant_id, conversation_id):
        row.update(user_id=None, comment=None, updated_at=now_utc())
        view.put(FEEDBACK, key, row)
        scrubbed.append({"table": FEEDBACK.name, "key": list(key), "value": row})
    counts = {FEEDBACK.name: len(scrubbed)}
    # The conversation rating follows the same rule: a 0-5 number says nothing about what was said,
    # so it is kept, unattributed, and counted as retained (it no longer links to anything).
    rating_key = (tenant_id, conversation_id)
    rating = view.get(CONVERSATION_RATINGS, rating_key)
    counts[CONVERSATION_RATINGS.name] = 0
    if rating is not None:
        rating["user_id"] = None
        view.put(CONVERSATION_RATINGS, rating_key, rating)
        scrubbed.append({"table": CONVERSATION_RATINGS.name, "key": list(rating_key), "value": rating})
        counts[CONVERSATION_RATINGS.name] = 1
    return Erased(counts=counts, survivors=scrubbed)


def erase_tenant(view: WriteView, tenant_id: str) -> dict[str, int]:
    """The extension's ``on_tenant_erase`` hook: every rating of one tenant, deleted outright.

    Not the scrub :func:`erase_conversation` does. A rating survives the conversation it rated so
    the *tenant's* operator keeps stable thumbs rates (ADR 0064); a tenant erase removes that
    operator's tenant, gravestones and all, so there is no aggregate left for a scrubbed row to
    count towards and nothing for it to point at. The table is led by tenant — one prefix sweep."""
    return {
        FEEDBACK.name: view.delete_prefix(FEEDBACK, tenant_id),
        CONVERSATION_RATINGS.name: view.delete_prefix(CONVERSATION_RATINGS, tenant_id),
    }


class FeedbackStore:
    """Takes the app's :class:`rb2.db.Database`; the ``a*`` methods are the async surface the
    routes/hooks use (each runs its ``_in`` body inside one transaction on a worker thread)."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # --- transaction bodies (never open their own transaction — see rb2.db's write discipline)

    @staticmethod
    def _upsert_in(
        txn: WriteView,
        tenant_id: str,
        conversation_id: str,
        message_id: str,
        *,
        user_id: str | None,
        rating: str,
        category: str | None,
        comment: str | None,
        apply_detail: bool,
        allow_null_owner: bool,
    ) -> bool:
        if not _conversation_owned(txn, tenant_id, conversation_id, user_id, allow_null_owner=allow_null_owner):
            return False
        key = (tenant_id, conversation_id, message_id)
        now = now_utc()
        row = txn.get(FEEDBACK, key)
        if row is None:
            row = {
                "user_id": user_id,
                "rating": rating,
                "category": category if apply_detail else None,
                "comment": comment if apply_detail else None,
                "created_at": now,
                "updated_at": now,
            }
        else:
            row["rating"] = rating
            row["user_id"] = user_id
            row["updated_at"] = now
            if apply_detail:
                row["category"] = category
                row["comment"] = comment
        txn.put(FEEDBACK, key, row)
        return True

    @staticmethod
    def _delete_in(
        txn: WriteView,
        tenant_id: str,
        conversation_id: str,
        message_id: str,
        user_id: str | None,
        *,
        allow_null_owner: bool,
    ) -> int:
        if not _conversation_owned(txn, tenant_id, conversation_id, user_id, allow_null_owner=allow_null_owner):
            return 0
        return int(txn.delete(FEEDBACK, (tenant_id, conversation_id, message_id)))

    @staticmethod
    def _load_in(view: ReadView, tenant_id: str, conversation_id: str) -> list[dict]:
        return [
            {
                "message_id": key[2],
                "rating": row["rating"],
                "category": row.get("category"),
                "comment": row.get("comment"),
            }
            for key, row in view.prefix(FEEDBACK, tenant_id, conversation_id)
        ]

    # --- public surface -----------------------------------------------------------------------

    def upsert_feedback(
        self,
        tenant_id: str,
        conversation_id: str,
        message_id: str,
        *,
        user_id: str | None,
        rating: str,
        category: str | None,
        comment: str | None,
        apply_detail: bool,
        allow_null_owner: bool = False,
    ) -> bool:
        """Record (or overwrite) the user's rating of one message. False => no such conversation,
        or one that isn't ``user_id``'s — the two read identically, same as every other
        conversation-scoped route.

        ``apply_detail`` decides what happens to an existing note. False (a bare thumb press) keeps
        the stored ``category``/``comment`` untouched; True (the note form saving) writes whatever
        was sent, including Nones, which is how a note gets cleared. That distinction is what stops
        the feature from eating the user's own text: two writes for one message can be in flight at
        once (press 👎, then immediately save the note), and HTTP gives no ordering guarantee —
        preserving on absence makes the two writes commutative, so the order stops mattering.

        The ownership check and the write share one transaction, so there is no window in which
        the conversation could be erased between the check and the write. ``message_id`` is
        deliberately NOT validated against the event log — the log is buffered to the end of a
        run, so a thumb pressed the instant a reply finishes would be rejected for rating a
        message the user is looking at.
        """
        with self.db.write_sync(FEEDBACK.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
            return self._upsert_in(
                txn,
                tenant_id,
                conversation_id,
                message_id,
                user_id=user_id,
                rating=rating,
                category=category,
                comment=comment,
                apply_detail=apply_detail,
                allow_null_owner=allow_null_owner,
            )

    async def aupsert_feedback(
        self,
        tenant_id: str,
        conversation_id: str,
        message_id: str,
        *,
        user_id: str | None,
        rating: str,
        category: str | None,
        comment: str | None,
        apply_detail: bool,
        allow_null_owner: bool = False,
    ) -> bool:
        return await self.db.awrite(
            lambda txn: self._upsert_in(
                txn,
                tenant_id,
                conversation_id,
                message_id,
                user_id=user_id,
                rating=rating,
                category=category,
                comment=comment,
                apply_detail=apply_detail,
                allow_null_owner=allow_null_owner,
            ),
            FEEDBACK.module_id,
            replicate=Context(tenant_id, conversation_id),
        )

    def delete_feedback(
        self,
        tenant_id: str,
        conversation_id: str,
        message_id: str,
        user_id: str | None,
        *,
        allow_null_owner: bool = False,
    ) -> int:
        """Un-vote. Idempotent: deleting a rating that isn't there — or isn't ``user_id``'s
        conversation — is a no-op, not an error (a non-owner's request must not even reveal
        whether a rating exists)."""
        with self.db.write_sync(FEEDBACK.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
            return self._delete_in(
                txn, tenant_id, conversation_id, message_id, user_id, allow_null_owner=allow_null_owner
            )

    async def adelete_feedback(
        self,
        tenant_id: str,
        conversation_id: str,
        message_id: str,
        user_id: str | None,
        *,
        allow_null_owner: bool = False,
    ) -> int:
        return await self.db.awrite(
            lambda txn: self._delete_in(
                txn, tenant_id, conversation_id, message_id, user_id, allow_null_owner=allow_null_owner
            ),
            FEEDBACK.module_id,
            replicate=Context(tenant_id, conversation_id),
        )

    def load_feedback(self, tenant_id: str, conversation_id: str) -> list[dict]:
        """Every rating in one conversation — the widget seeds its thumbs from this on replay.

        Deliberately not owner-scoped itself: its only call site (the ``augment_conversation``
        hook) runs after the core read path has already 404'd a non-owner, and gates on the
        payload's ``owned`` flag besides."""
        with self.db.read() as view:
            return self._load_in(view, tenant_id, conversation_id)

    async def aload_feedback(self, tenant_id: str, conversation_id: str) -> list[dict]:
        return await self.db.aread(lambda view: self._load_in(view, tenant_id, conversation_id))


def _rating_answer(conversation_id: str, row: dict | None) -> dict:
    """The wire shape of one conversation's rating: ``rating``/``rated_at`` both null when unrated."""
    if row is None:
        return {"conversation_id": conversation_id, "rating": None, "rated_at": None}
    return {"conversation_id": conversation_id, "rating": row["rating"], "rated_at": _iso(row["rated_at"])}


def _iso(value) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else value


class ConversationRatingStore:
    """The owner's one current 0-5 rating of a whole conversation (ADR 0287), one row per
    ``(tenant_id, conversation_id)`` in ``feedback/conversation_ratings``.

    Every write checks the live-and-owned predicate inside its own transaction (the same one the
    message thumbs use), so a share recipient, another user or another tenant is told exactly what a
    missing conversation tells them. ``None`` from a write means "no such conversation of yours".
    Value validation (an integer 0-5) is the route's; this store keeps whatever integer it is given.
    """

    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    def _set_in(
        txn: WriteView,
        tenant_id: str,
        conversation_id: str,
        *,
        user_id: str | None,
        rating: int,
        allow_null_owner: bool,
    ) -> dict | None:
        if not _conversation_owned(txn, tenant_id, conversation_id, user_id, allow_null_owner=allow_null_owner):
            return None
        key = (tenant_id, conversation_id)
        now = now_utc()
        row = txn.get(CONVERSATION_RATINGS, key)
        row = {
            "user_id": user_id,
            "rating": rating,
            "rated_at": now,
            "first_rated_at": now if row is None else row.get("first_rated_at", now),
        }
        txn.put(CONVERSATION_RATINGS, key, row)
        return _rating_answer(conversation_id, row)

    @staticmethod
    def _clear_in(
        txn: WriteView, tenant_id: str, conversation_id: str, *, user_id: str | None, allow_null_owner: bool
    ) -> dict | None:
        if not _conversation_owned(txn, tenant_id, conversation_id, user_id, allow_null_owner=allow_null_owner):
            return None
        txn.delete(CONVERSATION_RATINGS, (tenant_id, conversation_id))
        return _rating_answer(conversation_id, None)

    @staticmethod
    def _get_in(view: ReadView, tenant_id: str, conversation_id: str) -> dict | None:
        row = view.get(CONVERSATION_RATINGS, (tenant_id, conversation_id))
        if row is None:
            return None
        return {"rating": row["rating"], "rated_at": _iso(row["rated_at"])}

    async def aset(
        self, tenant_id: str, conversation_id: str, *, user_id: str | None, rating: int, allow_null_owner: bool = False
    ) -> dict | None:
        """Create or replace the rating; ``first_rated_at`` keeps the first time it was given."""
        return await self.db.awrite(
            lambda txn: self._set_in(
                txn, tenant_id, conversation_id, user_id=user_id, rating=rating, allow_null_owner=allow_null_owner
            ),
            CONVERSATION_RATINGS.module_id,
            replicate=Context(tenant_id, conversation_id),
        )

    async def aclear(
        self, tenant_id: str, conversation_id: str, *, user_id: str | None, allow_null_owner: bool = False
    ) -> dict | None:
        """Remove the rating. Idempotent for the owner; ``None`` for anyone else."""
        return await self.db.awrite(
            lambda txn: self._clear_in(
                txn, tenant_id, conversation_id, user_id=user_id, allow_null_owner=allow_null_owner
            ),
            CONVERSATION_RATINGS.module_id,
            replicate=Context(tenant_id, conversation_id),
        )

    async def aget(self, tenant_id: str, conversation_id: str) -> dict | None:
        """``{"rating", "rated_at"}`` or ``None`` when unrated. Not owner-scoped: the replay hook
        that calls it gates on the payload's ``owned`` flag."""
        return await self.db.aread(lambda view: self._get_in(view, tenant_id, conversation_id))
