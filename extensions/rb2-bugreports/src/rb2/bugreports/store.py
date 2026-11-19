"""redb store for filed reports. This extension owns the ``bugreports/*`` tables; core never
touches them — conversation erasure reaches them only through the extension's ``on_erase`` seam.

The whole insert (ownership check, flood-guard count, id allocation, row + index writes) is ONE
write transaction. redb's process-wide exclusive writer replaces the old
``pg_advisory_xact_lock``: no two inserts can interleave between the count and the write, so the
check-then-insert guard actually holds under a concurrent flood.

An insert names its scope — ``Context(tenant_id, conversation_id)`` (ADR 0033); the conversation is
``None`` for a report filed about the app rather than about one conversation, which is exactly what
the context allows.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from rb2.db import (
    Context,
    Database,
    KeyColumn,
    ModuleHandle,
    ReadView,
    Schema,
    WriteView,
    pack_key,
    prefix_range,
)
from rb2.ext.record import CONVERSATIONS, DependentConversation, Erased, now_utc, owned_by, to_us

#: The extension id — durable, spelled once (ADR 0020): the entry point, ``Extension.id``
#: and the storage module handle all read it.
EXTENSION_ID = "bugreports"
BUGREPORTS_MODULE = ModuleHandle(EXTENSION_ID)

# -> {kind, conversation_id, message_id, message_ids, user_id, category, description,
#     include_conversation, diagnostics, status, external_ref, created_at, updated_at}
# report_id replaces the SQL identity column: last key in the tenant prefix + 1, allocated inside
# the insert's write transaction. `message_id` is the one message the report is about; it is
# written with a conversation (ADR 0115) and read back by the console. `message_ids` is the
# selection the filer chose to share — empty is no selection, so consent covers the whole
# conversation; non-empty, only those messages' turns (ADR 0180). A row filed before the field
# existed has no key: read it with `.get("message_ids")`. `category` is legacy (always `None`,
# kept for shape parity with shipped rows); `status` is the triage lifecycle (new | triaged |
# closed, open set); `external_ref` is the tracker handle the first delivery produced.
REPORTS = BUGREPORTS_MODULE.table("bug_reports", key=("tenant_id", KeyColumn("report_id", "int")))
# (index) -> {} — the per-user flood-guard range count (user_id "" buckets ownerless reports,
# mirroring user_id IS NULL). Maintained ONLY by insert_bug_report and erase_conversation.
BY_USER = BUGREPORTS_MODULE.table(
    "bug_reports_by_user",
    key=(
        "tenant_id",
        "user_id",
        KeyColumn("created_at_ms", "int"),
        KeyColumn("report_id", "int"),
    ),
    replicate=False,
)
# (index) -> {} — "what was reported about this conversation", the erase-time scrub sweep.
# Maintained ONLY by insert_bug_report and erase_conversation.
BY_CONV = BUGREPORTS_MODULE.table(
    "bug_reports_by_conv",
    key=("tenant_id", "conversation_id", KeyColumn("report_id", "int")),
    replicate=False,
)

# (index) -> {report_id, created_at} — "which excerpts were made of this source conversation" (ADR 0185):
# the discovery behind the delete-time question "also delete the excerpts?". Rows outlive the source's
# erasure on purpose (an excerpt survives its source unless its owner chooses otherwise), and go when the
# excerpt is erased. Neither index replicates: the report row carries `excerpt_conversation_id`, and the
# excerpt conversation carries its provenance in its metadata, so both can be rebuilt from replicated rows.
EXCERPTS = BUGREPORTS_MODULE.table(
    "report_excerpts", key=("tenant_id", "source_conversation_id", "excerpt_id"), replicate=False
)
# (index) -> {source_conversation_id, report_id} — the reverse of EXCERPTS: what erasing an excerpt unlinks.
EXCERPTS_BY_ID = BUGREPORTS_MODULE.table("report_excerpts_by_id", key=("tenant_id", "excerpt_id"), replicate=False)

# Adding tables needs no version bump: the data format of the existing rows did not change, and a report
# row filed before an excerpt existed has no `excerpt_conversation_id` key (read it with `.get`).
SCHEMA = Schema(version=1, tables=[REPORTS, BY_USER, BY_CONV, EXCERPTS, EXCERPTS_BY_ID])


class BugReportThrottled(Exception):
    """The user has filed too many reports this hour. Raised by the store, mapped to 429.

    An exception rather than a sentinel return value: the store already signals "no such
    conversation" by returning ``None``, and a second failure mode squeezed into the same return
    type would force every caller to destructure a union to find out what went wrong.
    """


def erase_conversation(view: WriteView, tenant_id: str, conversation_id: str) -> Erased:
    """The extension's ``on_erase`` hook. The conversation may be the *source* of reports, an
    *excerpt* made for one, or neither; the two roles are handled separately and their counts added.

    **Source** (:func:`scrub_source_reports`): a bug report is an operational record with its own
    triage lifecycle, filed *to* the team, so it is SCRUBBED and kept — and, unlike a rating
    (ADR 0064), it keeps the filer's own words. Every conversation-linking/identifying field is
    cleared (``conversation_id``, ``message_id``, ``message_ids``, ``include_conversation`` and
    ``user_id``), same as the old retention pass: the reviewer's consent, whole or partial, dies with
    the transcript. The report keeps ``excerpt_conversation_id``: an excerpt is a separate conversation
    that outlives its source unless its owner erases it too (ADR 0185).

    **Excerpt** (:func:`unlink_excerpt`): the filer took the share back, so the index rows go and the
    report forgets the conversation it pointed at."""
    scrubbed = scrub_source_reports(view, tenant_id, conversation_id)
    unlinked = unlink_excerpt(view, tenant_id, conversation_id)
    return Erased(counts={**scrubbed.counts, **unlinked.counts}, survivors=[*scrubbed.survivors, *unlinked.survivors])


def scrub_source_reports(view: WriteView, tenant_id: str, conversation_id: str) -> Erased:
    """Scrub the reports filed about ``conversation_id``; the flood-guard index entry moves to the
    ownerless bucket to match the nulled ``user_id``, and the by-conversation index rows are deleted
    outright (their key IS the link being erased)."""
    index_rows = view.prefix(BY_CONV, tenant_id, conversation_id)
    now = now_utc()
    scrubbed = 0
    # The scrubbed rows travel with the erase command: the aggregate clears the whole scope, so a
    # report kept here and not named there is a report the two copies disagree about (ADR 0063).
    survivors: list[dict] = []
    for key, _ in index_rows:
        report_id = key[2]
        row = view.get(REPORTS, (tenant_id, report_id))
        if row is not None:
            old_user = row.get("user_id")
            row.update(
                conversation_id=None,
                message_id=None,
                message_ids=[],
                include_conversation=False,
                user_id=None,
                updated_at=now,
            )
            view.put(REPORTS, (tenant_id, report_id), row)
            survivors.append({"table": REPORTS.name, "key": [tenant_id, report_id], "value": row})
            if old_user is not None:
                created_us = to_us(row["created_at"])
                view.delete(BY_USER, (tenant_id, old_user, created_us, report_id))
                view.put(BY_USER, (tenant_id, "", created_us, report_id), {})
            scrubbed += 1
        view.delete(BY_CONV, key)
    return Erased(counts={REPORTS.name: scrubbed, BY_CONV.name: len(index_rows)}, survivors=survivors)


def unlink_excerpt(view: WriteView, tenant_id: str, conversation_id: str) -> Erased:
    """When ``conversation_id`` is an excerpt of a report, drop its index rows and clear the report's
    ``excerpt_conversation_id``; a conversation that is no excerpt changes nothing."""
    link = view.get(EXCERPTS_BY_ID, (tenant_id, conversation_id))
    if link is None:
        return Erased(counts={}, survivors=[])
    survivors: list[dict] = []
    row = view.get(REPORTS, (tenant_id, link["report_id"]))
    if row is not None and row.get("excerpt_conversation_id") == conversation_id:
        row.update(excerpt_conversation_id=None, updated_at=now_utc())
        view.put(REPORTS, (tenant_id, link["report_id"]), row)
        survivors.append({"table": REPORTS.name, "key": [tenant_id, link["report_id"]], "value": row})
    view.delete(EXCERPTS, (tenant_id, link["source_conversation_id"], conversation_id))
    view.delete(EXCERPTS_BY_ID, (tenant_id, conversation_id))
    return Erased(counts={EXCERPTS.name: 1, EXCERPTS_BY_ID.name: 1}, survivors=survivors)


def erase_tenant(view: WriteView, tenant_id: str) -> dict[str, int]:
    """The extension's ``on_tenant_erase`` hook: every report of one tenant and its index rows,
    deleted outright.

    Not the scrub :func:`erase_conversation` does. A report survives its source conversation
    because it was filed *to* the tenant's team (ADR 0064); a tenant erase removes that team's
    tenant, so there is nobody left to triage it. The excerpt conversations themselves are core
    conversations of the tenant and go with core's sweep. Every table is led by tenant — one prefix
    sweep each."""
    return {
        table.name: view.delete_prefix(table, tenant_id)
        for table in (REPORTS, BY_USER, BY_CONV, EXCERPTS, EXCERPTS_BY_ID)
    }


#: The ``kind`` an excerpt has in :class:`~rb2.history.retention.DependentConversation`.
EXCERPT_KIND = "report_excerpt"


def excerpt_dependents(view: ReadView, tenant_id: str, conversation_id: str) -> list[DependentConversation]:
    """The extension's ``dependents`` hook (ADR 0184): the excerpts made of ``conversation_id`` that
    still exist, oldest first. Answered from the index and writes nothing; core checks that each one
    has the source's owner before it erases anything."""
    found: list[tuple[object, DependentConversation]] = []
    for key, link in view.prefix(EXCERPTS, tenant_id, conversation_id):
        row = view.get(CONVERSATIONS, (tenant_id, key[2]))
        if row is not None and row.get("status") != "deleted":
            found.append((link["created_at"], DependentConversation(key[2], EXCERPT_KIND, row.get("title"))))
    found.sort(key=lambda item: (item[0], item[1].conversation_id))
    return [dependent for _, dependent in found]


class BugReportStore:
    """Takes the app's :class:`rb2.db.Database`; ``ainsert_bug_report`` is the async surface
    the route uses (one write transaction on a worker thread)."""

    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    def _insert_in(
        txn: WriteView,
        tenant_id: str,
        *,
        user_id: str | None,
        kind: str,
        description: str,
        conversation_id: str | None,
        include_conversation: bool,
        diagnostics: dict | None,
        hourly_limit: int,
        allow_null_owner: bool,
        message_id: str | None = None,
        message_ids: Sequence[str] = (),
        created_at: datetime | None = None,
        check_ownership: bool = True,
    ) -> int | None:
        if conversation_id is not None and check_ownership:
            row = txn.get(CONVERSATIONS, (tenant_id, conversation_id))
            if (
                row is None
                or row.get("status") == "deleted"
                or not owned_by(row.get("user_id"), user_id, allow_null_owner=allow_null_owner)
            ):
                return None

        now = created_at or now_utc()
        if now.utcoffset() is None:
            raise ValueError("Report creation time must include a timezone")
        if hourly_limit:
            # Count this user's reports over the trailing hour straight off the BY_USER index:
            # lo = the hour-ago boundary inside the (tenant, user) prefix, hi = the prefix's end.
            # The exclusive write transaction holds to commit, so the count cannot go stale
            # before the insert lands — the advisory lock's job, structurally.
            user_key = user_id or ""
            lo = pack_key(tenant_id, user_key, to_us(now - timedelta(hours=1)))
            hi = prefix_range(tenant_id, user_key)[1]
            if len(txn.range(BY_USER, lo=lo, hi=hi)) >= hourly_limit:
                raise BugReportThrottled

        last = txn.last(REPORTS, tenant_id)
        report_id = (last[0][1] + 1) if last is not None else 1
        txn.put(
            REPORTS,
            (tenant_id, report_id),
            {
                "kind": kind,
                "conversation_id": conversation_id,
                # Only ever set alongside a conversation: a message with no conversation is a
                # client bug, and the request model already coerced it away.
                "message_id": message_id if conversation_id is not None else None,
                # A selection is a share of that conversation, so it needs the conversation and
                # the consent; the request model coerces both away already, this keeps the store
                # from recording a share its row does not consent to.
                "message_ids": list(message_ids) if conversation_id is not None and include_conversation else [],
                "user_id": user_id,
                "category": None,
                "description": description,
                "include_conversation": include_conversation,
                "diagnostics": diagnostics,
                "status": "new",
                "external_ref": None,
                "created_at": now,
                "updated_at": now,
            },
        )
        txn.put(BY_USER, (tenant_id, user_id or "", to_us(now), report_id), {})
        if conversation_id is not None:
            txn.put(BY_CONV, (tenant_id, conversation_id, report_id), {})
        return report_id

    @staticmethod
    def import_report_in(
        txn: WriteView,
        tenant_id: str,
        *,
        user_id: str | None,
        kind: str,
        description: str,
        conversation_id: str | None,
        include_conversation: bool,
        created_at: datetime,
        message_id: str | None = None,
    ) -> int:
        """Import an existing operational record without delivery or a new filing timestamp.

        The caller verifies source ownership and commits its source-ID marker in this
        transaction. Historical imports bypass the new-submission rate-limit check.
        """
        report_id = BugReportStore._insert_in(
            txn,
            tenant_id,
            user_id=user_id,
            kind=kind,
            description=description,
            conversation_id=conversation_id,
            include_conversation=include_conversation if conversation_id else False,
            diagnostics=None,
            hourly_limit=0,
            allow_null_owner=False,
            message_id=message_id,
            created_at=created_at,
            check_ownership=False,
        )
        assert report_id is not None
        return report_id

    def insert_bug_report(
        self,
        tenant_id: str,
        *,
        user_id: str | None,
        kind: str,
        description: str,
        conversation_id: str | None = None,
        include_conversation: bool = False,
        diagnostics: dict | None = None,
        hourly_limit: int = 0,
        allow_null_owner: bool = False,
        message_id: str | None = None,
        message_ids: Sequence[str] = (),
    ) -> int | None:
        """File a header report (a bug or a feature idea); returns its id, or ``None`` when a
        named conversation isn't ``user_id``'s. This is the report handler: it validates
        ownership, throttles, and writes one row (plus its two index entries).

        The conversation check is not merely a 404 nicety, regardless of ``include_conversation``:
        that flag grants a reviewer permission to read the attached transcript later, so an
        unchecked (or merely tenant-checked) id would let a user attach — and eventually get a
        human to open — a transcript belonging to someone else. This is the one place that consent
        is granted; it must never be looser than "the filer owned the conversation."

        ``hourly_limit`` (0 disables) throttles the user, raising ``BugReportThrottled``. The
        count and the insert share ONE write transaction, and redb has exactly one writer at a
        time — so a concurrent flood cannot read the same under-limit count and all insert, which
        is the only situation the guard exists for.
        """
        with self.db.write_sync(BUGREPORTS_MODULE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
            return self._insert_in(
                txn,
                tenant_id,
                user_id=user_id,
                kind=kind,
                description=description,
                conversation_id=conversation_id,
                include_conversation=include_conversation,
                diagnostics=diagnostics,
                hourly_limit=hourly_limit,
                allow_null_owner=allow_null_owner,
                message_id=message_id,
                message_ids=message_ids,
            )

    async def ainsert_bug_report(
        self,
        tenant_id: str,
        *,
        user_id: str | None,
        kind: str,
        description: str,
        conversation_id: str | None = None,
        include_conversation: bool = False,
        diagnostics: dict | None = None,
        hourly_limit: int = 0,
        allow_null_owner: bool = False,
        message_id: str | None = None,
        message_ids: Sequence[str] = (),
    ) -> int | None:
        return await self.db.awrite(
            lambda txn: self._insert_in(
                txn,
                tenant_id,
                user_id=user_id,
                kind=kind,
                description=description,
                conversation_id=conversation_id,
                include_conversation=include_conversation,
                diagnostics=diagnostics,
                hourly_limit=hourly_limit,
                allow_null_owner=allow_null_owner,
                message_id=message_id,
                message_ids=message_ids,
            ),
            BUGREPORTS_MODULE.module_id,
            replicate=Context(tenant_id, conversation_id),
        )

    def get_report(self, tenant_id: str, report_id: int) -> dict | None:
        with self.db.read() as view:
            return view.get(REPORTS, (tenant_id, report_id))

    async def aget_report(self, tenant_id: str, report_id: int) -> dict | None:
        return await self.db.aread(lambda view: view.get(REPORTS, (tenant_id, report_id)))

    @staticmethod
    def _set_external_ref_in(txn: WriteView, tenant_id: str, report_id: int, external_ref: str) -> bool:
        row = txn.get(REPORTS, (tenant_id, report_id))
        if row is None:
            return False
        row["external_ref"] = external_ref
        row["updated_at"] = now_utc()
        txn.put(REPORTS, (tenant_id, report_id), row)
        return True

    async def aset_external_ref(self, tenant_id: str, report_id: int, external_ref: str) -> bool:
        """Record the tracker's handle for a filed report — what a delivery produced, written
        after the fact so the row exists (and the filing succeeded) whether or not any delivery
        did. Returns ``False`` for an unknown report."""
        return await self.db.awrite(
            lambda txn: self._set_external_ref_in(txn, tenant_id, report_id, external_ref),
            BUGREPORTS_MODULE.module_id,
            replicate=Context(tenant_id),
        )

    @staticmethod
    def record_excerpt_in(
        txn: WriteView, tenant_id: str, *, report_id: int, source_conversation_id: str, excerpt_id: str
    ) -> None:
        """Index an excerpt made for a report and point the report at it, in the caller's transaction.

        ``txn`` is a view scoped to this extension. The excerpt is written in the same transaction, so
        an excerpt exists if and only if it is indexed and its report names it."""
        now = now_utc()
        txn.put(EXCERPTS, (tenant_id, source_conversation_id, excerpt_id), {"report_id": report_id, "created_at": now})
        txn.put(
            EXCERPTS_BY_ID,
            (tenant_id, excerpt_id),
            {"source_conversation_id": source_conversation_id, "report_id": report_id},
        )
        row = txn.get(REPORTS, (tenant_id, report_id))
        if row is not None:
            row.update(excerpt_conversation_id=excerpt_id, updated_at=now)
            txn.put(REPORTS, (tenant_id, report_id), row)
