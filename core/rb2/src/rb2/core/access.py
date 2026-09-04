"""The access seam: how core asks who may reach a conversation, without knowing how sharing works.

Core owns the *vocabulary* of access — :class:`~rb2.core.store.Permission`, the owner stamp, the
tenant boundary — but not the answer. A conversation reaches someone who does not own it through
grants, org links and pending invites, and those live in the ``shares`` extension's own namespace
(ADR 0059). :class:`AccessPolicy` is the one thing core asks; ``rb2-shares`` is the one thing
that answers it.

**Single slot, not a chain.** At most one installed extension may contribute a policy
(:func:`resolve_access`), for the same reason :func:`~rb2.core.extension.resolve_identity`
admits one identity contributor: combining two policies is a security decision, and the
alphabetical id order the rest of the extension system runs on is exactly the wrong tiebreak for
it. Two contributors is a boot error naming both.

**Not a** :class:`~rb2.core.hooks.TurnHooks` **method**, deliberately. Hooks are many, ordered,
and *per agent* — an agent's :class:`~rb2.core.extension.ExtensionRoster` may reorder them or
drop them entirely with ``rest="skip"``. Authorization must not be something an agent's roster can
turn off while the routes keep serving.

**Sync, deliberately.** Three of the four call sites already run the decision through
``asyncio.to_thread``; the fourth (``_persist_turn``'s re-check) runs on a worker thread *inside*
an open core-scoped ``WriteView``, where there is nothing to await into. A policy called there may
take **read** views only — redb permits a read view during a write, which is what the sharing
implementation has always done.

With no contributor installed the default is :class:`OwnerOnlyAccess`: the owner has ``WRITE``,
nobody else has anything. That is not a degraded mode — it is what a deployment that never wanted
sharing should do, and it is byte-identical to the branch the anonymous principal already takes.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from .store import Permission

if TYPE_CHECKING:
    from rb2.db import Database

    from .extension import Extension
    from .identity import Principal


@runtime_checkable
class AccessPolicy(Protocol):
    """What core asks about a conversation it has already found and a caller it has already
    authenticated.

    Implementations are structural — an extension's policy need not inherit this, only match it.
    Both methods are called with the conversation's existence and liveness already established by
    the caller; a policy answers about *entitlement* alone.
    """

    def permission(self, db: Database, principal: Principal, conversation_id: str, *, is_owner: bool) -> Permission:
        """What ``principal`` may do with this conversation.

        ``is_owner`` is passed in rather than re-derived: every caller has just loaded the
        conversation row to decide it, and re-querying would cost a lookup to learn what the
        caller already knows. A policy is free to short-circuit on it.

        ``principal`` arrives whole, not as a ``(tenant_id, user_id)`` pair, so a policy can act on
        the caller's verified email — which is what lets a share invited by address resolve lazily
        on the first request that needs it, with no sign-in hook.
        """
        ...

    def blob_is_visible(self, db: Database, principal: Principal, blob_ref: str) -> bool:
        """Whether ``principal`` may download this artifact's bytes.

        Asked only after ownership has already been ruled out, so this is the "…or is it reachable
        some other way" half of the decision. Visibility follows the server-written *link* between
        a blob and a conversation, never a mere mention of the ref in a payload.
        """
        ...


class OwnerOnlyAccess:
    """The default policy: a conversation reaches its owner and nobody else.

    What a deployment with no sharing extension installed gets, and what the anonymous principal
    has always been given. Deliberately not configurable — a knob here would be a second access
    model competing with ADR 0017's.
    """

    def permission(self, db: Database, principal: Principal, conversation_id: str, *, is_owner: bool) -> Permission:
        return Permission.WRITE if is_owner else Permission.NONE

    def blob_is_visible(self, db: Database, principal: Principal, blob_ref: str) -> bool:
        # Every non-owner path is closed, so there is nothing to look up: a blob is reachable
        # through a share or not at all, and without a sharing extension there are no shares.
        return False


def resolve_access(extensions: Mapping[str, Extension]) -> AccessPolicy:
    """The one access policy among these extensions, or :class:`OwnerOnlyAccess` if none
    contributes.

    Two contributors is a boot error naming both, mirroring
    :func:`~rb2.core.extension.resolve_identity`: their answers would have to be combined in
    *some* order, and which extension's grant wins is precisely the kind of decision that must not
    fall out of an alphabetical sort. Refusing the boot is better than picking silently — and when
    a genuine second implementation appears, this error is where precedence gets designed with two
    real cases in hand.
    """
    # Collected as (id, factory) pairs rather than as extensions, so the factory below is
    # non-optional by construction instead of by a narrowing a type checker has to reconstruct.
    contributors: list[tuple[str, Callable[[], AccessPolicy]]] = []
    for ext in extensions.values():
        if (factory := ext.access) is not None:
            contributors.append((ext.id, factory))
    if not contributors:
        return OwnerOnlyAccess()
    if len(contributors) > 1:
        names = ", ".join(sorted(ext_id for ext_id, _ in contributors))
        raise ValueError(
            f"extensions {names} both contribute an access policy, and which one decides who may "
            "read a conversation is a security property — install only one, or disable the others."
        )
    return contributors[0][1]()
