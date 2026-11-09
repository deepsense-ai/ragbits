"""The Slack channel's administration: which shared locations the agent answers in, as whom, with what
(ADR 0197, ADR 0198).

Reached only from the console — ``Channel.administer``, relayed by the launcher under
``channels.manage`` with the operator it authenticated stamped on every action. Nobody writing *in*
Slack can change any of it: a member of a channel cannot enable it, widen it or bind a connection to
it, and no message or button the bot posts carries an administrative action.

The actions:

- ``enable`` — assign the location to a service account through the identity seam
  (``runtime.provision_location``) in the workspace's one trusted tenant, and record the location. The
  account is the one ``service_account`` names, else the one it already has, else the channel's
  default; an account that does not exist yet is created with the default role. Re-enabling a disabled
  location keeps its account. A 1:1 DM is never a location: it is one person's.
- ``assign`` — move a location to the service account ``service_account`` names. Its threads continue as
  fresh conversations of that account; what the old account holds stays there.
- ``disable`` — switch this one location off on its row, so the next message, and the next click on a
  button posted before, is refused. Its service account goes on serving its other locations.
- ``disable_service_account`` / ``enable_service_account`` — set the disabled bit of the location's
  service account, which stops or restarts every location assigned to it.
- ``set_access`` — the service account's roles (project vocabulary, mapped to scopes by the project), and
  the scopes granted and denied to it directly, for every location it serves, each changed only when
  named: ``roles``,
  ``direct_scopes`` and ``denied_scopes`` are lists that replace what is stored, an empty list clears,
  and a field left out stays as it is. A role the project's catalog does not know, a scope it does
  not know, or a scope both granted and denied is refused before anything is written.
- ``bind_connection`` — (with ``credential`` naming one of a connection's named shared credentials,
  ADR 0211, where it declares several) begin a connection's consent *for the service account*: the answer
  is the provider's authorize URL, bound by the connections extension's single-use state row to its
  grant key, for the operator to complete with the provider account it should use. Never the Slack
  connection: a Slack user token is one person's view of Slack, and an account holding it would read
  Slack as them.
- ``unbind_connection`` — forget the service account's grant for one connection; the next turn has no
  credential.
- ``cancel_consent`` — drop a consent an operator began for the service account's grant and has not
  finished, fenced so neither its callback nor a refresh in flight lands anything (ADR 0210).
- ``dismiss`` — drop a location from the list of where someone asked.

Every check that decides access happens on the turn, not here: what this module writes is read fresh
by the identity seam, the scope source and the connection resolver on each message.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any

from rb2.connections.base import Connectable, credential_scope
from rb2.ext import Principal
from rb2.ext.channel import ChannelAction, ChannelActionRefused, ChannelFact, ChannelLocation
from rb2.ext.identity import SERVICE_ACCOUNT, LinkRefused, ServiceAccount

from .account_link import CONNECTION_ID as SLACK_CONNECTION_ID
from .client import SlackClient
from .config import SERVICE_ACCOUNT_NAME, NewLocation, SlackSettings, default_service_account_for
from .locations import (
    LOCATION_PROVIDER,
    MANUAL_ORIGIN_SOURCE,
    SHARED_CHANNEL_TYPES,
    location_subject,
    read_conversation,
)
from .operator_requests import OperatorAsks, location_enabled
from .store import Location, LocationRequest, ThreadStore, now_utc

logger = logging.getLogger("serve")

ENABLE = "enable"
DISABLE = "disable"
ASSIGN = "assign"
DISABLE_SERVICE_ACCOUNT = "disable_service_account"
ENABLE_SERVICE_ACCOUNT = "enable_service_account"
SET_ACCESS = "set_access"
BIND_CONNECTION = "bind_connection"
UNBIND_CONNECTION = "unbind_connection"
CANCEL_CONSENT = "cancel_consent"
DISMISS = "dismiss"
ACTIONS = (
    ENABLE,
    ASSIGN,
    DISABLE,
    DISABLE_SERVICE_ACCOUNT,
    ENABLE_SERVICE_ACCOUNT,
    SET_ACCESS,
    BIND_CONNECTION,
    UNBIND_CONNECTION,
    CANCEL_CONSENT,
    DISMISS,
)

#: A Slack conversation id: a channel (``C…``), a private channel or older group DM (``G…``). A
#: ``D…`` id is a 1:1 DM and never a location.
_LOCATION_ID = re.compile(r"^[CG][A-Z0-9]{2,40}$")
_NAME_MAX = 120
_KIND_LABELS = {"channel": "channel", "group": "private channel", "mpim": "group DM"}


def service_account_principal(account: ServiceAccount) -> Principal:
    """The principal an administrator's write about a location is made for — its service account's."""
    return Principal(
        user_id=account.user_id, tenant_key=account.tenant_key, roles=list(account.roles), kind=SERVICE_ACCOUNT
    )


class LocationAdministration:
    """One administration request's worth of state: the runtime, the channel's store and settings,
    and a Slack client for looking a channel up. Built per action; holds nothing between them."""

    def __init__(self, runtime: Any, store: ThreadStore, settings: SlackSettings, client: SlackClient | None) -> None:
        self.runtime, self.store, self.settings, self.client = runtime, store, settings, client

    # --- the console's list ------------------------------------------------------------------------

    async def locations(self) -> list[ChannelLocation]:
        """Every enabled (or since disabled) location, then every location where someone asked."""
        team = self.settings.team_id
        listed: list[ChannelLocation] = []
        enabled_rows = await self.store.list_locations(team)
        tenant = self.settings.tenant
        names = tuple(account.name for account in await self.runtime.service_accounts(tenant)) if tenant else ()
        for location in enabled_rows:
            account = await self.runtime.location_account(
                LOCATION_PROVIDER, location_subject(team, location.channel_id)
            )
            sharing = tuple(
                _label(other)
                for other in enabled_rows
                if other.account_id == location.account_id and other.channel_id != location.channel_id
            )
            listed.append(await self._listed(location, account, names, sharing))
        asked = await OperatorAsks(self.store).summary(team)
        requests = await self.store.list_requests(team)
        enabled = {location.channel_id for location in enabled_rows}
        seen = {request.channel_id for request in requests}
        # A request swept after thirty days quiet still has the people who asked an operator behind it:
        # durable, so it stays on the list until the location is enabled or dismissed.
        for channel_id, operator in asked.items():
            if channel_id not in seen and channel_id not in enabled and operator["asks"] and operator["open"]:
                last = operator["last"] or now_utc()
                requests.append(LocationRequest(team, channel_id, operator["channel_type"], last, last, 0))
        for request in requests:
            operator = asked.get(request.channel_id)
            facts = [
                ChannelFact("Asked", f"{request.asks} time(s)", "Messages addressed to the bot here."),
                ChannelFact("Last asked", request.last_seen.isoformat()),
            ]
            if operator:
                last = operator["last"]
                facts.append(
                    ChannelFact(
                        "Asked an operator",
                        f"{operator['asks']} person(s)",
                        f"Last on {last.isoformat()}; each gets a DM once it is enabled." if last else None,
                    )
                )
            listed.append(
                ChannelLocation(
                    id=request.channel_id,
                    label=request.channel_id,
                    kind=_KIND_LABELS.get(request.channel_type or "", "conversation"),
                    status="requested",
                    facts=tuple(facts),
                )
            )
        return listed

    async def _listed(
        self,
        location: Location,
        account: ServiceAccount | None,
        service_accounts: Sequence[str],
        sharing: Sequence[str],
    ) -> ChannelLocation:
        status = "disabled" if location.disabled or account is None or account.disabled else "enabled"
        scopes: Sequence[str] = ()
        connections: Sequence[str] = ()
        direct = None
        assignable: Sequence[str] = ()
        bindings: list[dict[str, Any]] = []
        provenance: list[dict[str, Any]] = []
        if account is not None:
            principal = service_account_principal(account)
            held = await self.runtime.held_scopes(principal)
            scopes = sorted(held or ())
            # As stored, apart from what the roles confer: an editor saves these back, and what the
            # location holds in effect cannot be taken apart into them again.
            direct = await self.runtime.direct_scopes(principal)
            assignable = sorted(await self._assignable_roles(account) or ())
            bindings = await self.bindings(principal)
            connections = sorted(entry["connection"] for entry in bindings if entry["bound"])
            provenance = await self.provenance(principal, held or frozenset(), direct)
        return ChannelLocation(
            id=location.channel_id,
            label=_label(location),
            kind=_KIND_LABELS.get(location.channel_type or "", "conversation"),
            status=status,
            service_account=account.name if account is not None else None,
            service_account_disabled=account is not None and account.disabled,
            service_accounts=tuple(service_accounts),
            shared_with=tuple(sharing),
            roles=tuple(account.roles) if account is not None else (),
            scopes=tuple(scopes),
            direct_scopes=tuple(sorted(direct.granted)) if direct is not None else None,
            denied_scopes=tuple(sorted(direct.denied)) if direct is not None else None,
            assignable_roles=tuple(assignable),
            connections=tuple(connections),
            bindings=tuple(bindings),
            provenance=tuple(provenance),
            facts=(
                ChannelFact("Provider", LOCATION_PROVIDER, "The identity the location is resolved by."),
                ChannelFact(
                    "Subject", location_subject(location.team_id, location.channel_id), "Workspace and channel."
                ),
                ChannelFact("Workspace", location.team_id),
                ChannelFact(
                    "Tenant", location.tenant_id, "The organisation this location's service account belongs to."
                ),
                ChannelFact(
                    "Enabled by",
                    "the automatic policy" if location.enabled_via == "auto" else location.enabled_by,
                    f"Created on the first mention, by Slack user {location.requested_by}."
                    if location.enabled_via == "auto" and location.requested_by
                    else None,
                ),
                ChannelFact("Enabled at", location.enabled_at.isoformat() if location.enabled_at else None),
                ChannelFact("Last changed by", location.updated_by),
            ),
        )

    async def provenance(self, principal: Principal, held: frozenset[str], direct: Any) -> list[dict[str, Any]]:
        """Where each scope the location holds or is denied comes from (ADR 0209), as the scope source
        itself explains it (``ScopeExplanation``). A source that does not explain — or fails to —
        leaves every held scope's ``sources`` ``None`` (unknown), never a guess; ``effective`` is
        always the exact answer of ``held_scopes`` and the denies those stored. Read only."""
        try:
            explained = await self.runtime.explain_scopes(principal)
        except Exception:
            logger.warning("Slack: the scope source could not explain a location's scopes", exc_info=True)
            explained = None
        denied = set(direct.denied) if direct is not None else set()
        rows: dict[str, dict[str, Any]] = {}
        for entry in explained or ():
            rows[entry.scope] = {
                "scope": entry.scope,
                "sources": list(entry.sources),
                "denied": entry.denied or entry.scope in denied,
                "effective": entry.scope in held,
            }
        for scope in sorted(held | denied):
            rows.setdefault(
                scope, {"scope": scope, "sources": None, "denied": scope in denied, "effective": scope in held}
            )
        return [rows[scope] for scope in sorted(rows)]

    def connection_ids(self) -> list[str]:
        """The connections a location may be bound to: every declared one a location can hold (per account,
        or shared by deliberate binding), never the Slack connection."""
        return sorted(cid for cid, spec in _catalog(self.runtime).items() if _bindable(cid, spec))

    async def bindings(self, principal: Principal) -> list[dict[str, Any]]:
        """Every connection as the location holds it (ADR 0202): whose credential (``account`` — its
        own grant — or ``shared`` — a tenant-wide grant or a project key it was bound to), whether it
        is bound, whether the location holds its scope, whether a credential is there, and so whether the
        next turn reaches it (``effective``). Read only; nothing is refreshed."""
        catalog = _catalog_extension(self.runtime)
        if catalog is None:
            return []
        return await catalog.service_account_connections(
            self.runtime.db,
            tenant_id=principal.tenant_key,
            account_id=principal.user_id,
            scopes=await self.runtime.held_scopes(principal),
            exclude=(SLACK_CONNECTION_ID,),
        )

    async def _bound(self, principal: Principal) -> list[str]:
        """The connections bound to the location — its own grants and its bindings of shared credentials;
        whether each is in reach is :meth:`bindings`' ``effective``."""
        return sorted(entry["connection"] for entry in await self.bindings(principal) if entry["bound"])

    # --- the actions -------------------------------------------------------------------------------

    async def act(self, action: ChannelAction) -> Mapping[str, Any]:
        if action.name not in ACTIONS:
            raise ChannelActionRefused(f"The Slack channel has no action {action.name!r}.")
        channel_id = _location_id(action.location)
        if action.name == DISMISS:
            dropped = await self.store.drop_request(self.settings.team_id, channel_id)
            await OperatorAsks(self.store).dismiss(self.settings.team_id, channel_id)
            return {"dismissed": dropped}
        if action.name == ENABLE:
            return await self._enable(channel_id, action)
        location, account = await self._existing(channel_id)
        if action.name == ASSIGN:
            return await self._assign(location, action)
        if action.name == DISABLE:
            await self.store.touch_location(location, by=action.by, disabled=True)
            return {"status": "disabled"}
        if action.name in (DISABLE_SERVICE_ACCOUNT, ENABLE_SERVICE_ACCOUNT):
            return await self._switch_service_account(location, account, action)
        if action.name == SET_ACCESS:
            return await self._set_access(location, account, action)
        if action.name == BIND_CONNECTION:
            credential = action.arguments.get("credential")
            if credential is not None and (not isinstance(credential, str) or len(credential) > 40):
                raise ChannelActionRefused("credential names one of the connection's shared credentials.")
            return await self._bind(
                location, account, _connection_id(action.arguments), by=action.by, credential=credential
            )
        if action.name == CANCEL_CONSENT:
            return await self._cancel_consent(location, account, _connection_id(action.arguments), by=action.by)
        return await self._unbind(location, account, _connection_id(action.arguments), by=action.by)

    async def _enable(self, channel_id: str, action: ChannelAction) -> Mapping[str, Any]:
        tenant = self.settings.tenant
        if tenant is None:
            raise ChannelActionRefused(
                "This Slack channel is not bound to a tenant, so no location can be enabled — pass tenant= to "
                "slack(...)."
            )
        team = self.settings.team_id
        subject = location_subject(team, channel_id)
        named = _service_account_name(action.arguments)
        channel_type, name = await self._describe(channel_id, action.arguments)
        existing = await self.runtime.location_account(LOCATION_PROVIDER, subject)
        if existing is not None and named is None:
            # Re-enabled as it was: its account is an administrator's earlier decision, not reset to
            # the default by switching the location back on.
            if existing.tenant_key != tenant:
                raise ChannelActionRefused("That location is bound to a different organisation and cannot be moved.")
            account = existing
        else:
            location = NewLocation(team, channel_id, channel_type, name)
            account = await self._provision(subject, named or await self._default_account(location))
        location = await self.store.put_location(
            team,
            channel_id,
            account_id=account.user_id,
            tenant_id=account.tenant_key,
            channel_type=channel_type,
            name=name,
            by=action.by,
        )
        logger.info("Slack: location %s enabled by %s as %s", channel_id, action.by, account.name)
        await location_enabled(self.runtime, self.store, self.client, team, channel_id)
        return {"status": "enabled", "location": location.channel_id, "service_account": account.name}

    async def _assign(self, location: Location, action: ChannelAction) -> Mapping[str, Any]:
        """Move a location to another service account. The identity link moves first, so a failure
        between the two writes leaves a row and an account that disagree, which admit nobody."""
        named = _service_account_name(action.arguments)
        if named is None:
            raise ChannelActionRefused("Name the service account to assign this location to.")
        account = await self._provision(location_subject(location.team_id, location.channel_id), named)
        await self.store.touch_location(location, by=action.by, account_id=account.user_id)
        return {"service_account": account.name}

    async def _default_account(self, location: NewLocation) -> str:
        try:
            return await default_service_account_for(self.settings, location)
        except Exception as refused:
            logger.warning("Slack: no default service account for %s", location.channel_id, exc_info=True)
            raise ChannelActionRefused(
                "This project could not choose a service account for that location — name one."
            ) from refused

    async def _provision(self, subject: str, service_account: str) -> ServiceAccount:
        assert self.settings.tenant is not None
        role = self.settings.service_account_role
        try:
            return await self.runtime.provision_location(
                provider=LOCATION_PROVIDER,
                subject=subject,
                tenant_key=self.settings.tenant,
                service_account=service_account,
                roles=[role] if role else [],
                origin_source=MANUAL_ORIGIN_SOURCE,
            )
        except LinkRefused as refused:
            raise ChannelActionRefused(str(refused)) from refused

    async def _switch_service_account(
        self, location: Location, account: ServiceAccount, action: ChannelAction
    ) -> Mapping[str, Any]:
        """Stop or restart every location of a service account. Stopping drops every consent begun for
        it (ADR 0202): enabling it again restores what it held, and nothing an operator started before
        it was disabled completes afterwards."""
        disabled = action.name == DISABLE_SERVICE_ACCOUNT
        await self.runtime.update_service_account(tenant_key=account.tenant_key, name=account.name, disabled=disabled)
        catalog = _catalog_extension(self.runtime)
        if disabled and catalog is not None:
            await catalog.suspend_service_account(
                self.runtime.db, tenant_id=account.tenant_key, account_id=account.user_id
            )
        await self.store.touch_location(location, by=action.by)
        return {"service_account": account.name, "disabled": disabled}

    async def _set_access(
        self, location: Location, account: ServiceAccount, action: ChannelAction
    ) -> Mapping[str, Any]:
        """Change what the location holds — only the fields the action names. Everything is checked
        before anything is written: the roles against the project's catalog here, the scopes by the
        scope source in the one transaction that writes them; the roles are written last, so a
        refused scope leaves the roles as they were too."""
        arguments = action.arguments
        unknown = sorted(set(arguments) - set(_ACCESS_FIELDS))
        if unknown:
            raise ChannelActionRefused(f"set_access takes {', '.join(_ACCESS_FIELDS)} — not {', '.join(unknown)}.")
        roles = _optional_names(arguments, "roles")
        granted = _optional_names(arguments, "direct_scopes")
        denied = _optional_names(arguments, "denied_scopes")
        if roles is None and granted is None and denied is None:
            raise ChannelActionRefused(f"Say what to change: {', '.join(_ACCESS_FIELDS)}.")
        principal = service_account_principal(account)
        if roles is not None:
            roles = await self._checked_roles(account, roles)
        direct = await self.runtime.direct_scopes(principal)
        if granted is not None or denied is not None:
            if direct is None:
                raise ChannelActionRefused(
                    "Nothing on this server records direct scopes — give the location a role instead."
                )
            try:
                direct = await self.runtime.update_direct_scopes(principal, granted=granted, denied=denied)
            except ValueError as refused:
                raise ChannelActionRefused(str(refused)) from refused
        if roles is not None:
            updated = await self.runtime.update_service_account(
                tenant_key=account.tenant_key, name=account.name, roles=roles
            )
            account = updated or account
        await self.store.touch_location(location, by=action.by)
        return {
            "roles": sorted(account.roles),
            "direct_scopes": sorted(direct.granted) if direct is not None else None,
            "denied_scopes": sorted(direct.denied) if direct is not None else None,
        }

    async def _assignable_roles(self, account: ServiceAccount) -> frozenset[str] | None:
        """The roles a location may be given: the project's catalog in the location's tenant, the default
        location role the main file names, and whatever the location already holds (kept, never newly
        added, so a role since dropped from the catalog does not make every save fail). ``None``
        when nothing here can list the catalog."""
        catalog = await self.runtime.role_names(account.tenant_key)
        if catalog is None:
            return None
        default = {self.settings.service_account_role} if self.settings.service_account_role else set()
        return frozenset(catalog) | default | frozenset(account.roles)

    async def _checked_roles(self, account: ServiceAccount, roles: list[str]) -> list[str]:
        if len(roles) > _MAX_ROLES or any(len(role) > _ROLE_MAX for role in roles):
            raise ChannelActionRefused(
                f"A location holds at most {_MAX_ROLES} roles of at most {_ROLE_MAX} characters."
            )
        allowed = await self._assignable_roles(account)
        if allowed is None:
            raise ChannelActionRefused(
                "This server cannot list its roles, so a location's roles cannot be changed here."
            )
        if unknown := sorted(set(roles) - allowed):
            raise ChannelActionRefused(f"Unknown role(s) {', '.join(unknown)} — not in this project's roles.")
        return sorted(set(roles))

    async def _bind(  # noqa: PLR0913 — one binding, field by field
        self,
        location: Location,
        account: ServiceAccount,
        connection_id: str,
        *,
        by: str,
        credential: str | None = None,
    ) -> Mapping[str, Any]:
        """A per-account credential: the consent for the location's own grant, ``{"authorize_url"}``. A
        shared one: the location's deliberate binding of it, ``{"bound": "shared"}`` (ADR 0202)."""
        if location.disabled or account.disabled:
            raise ChannelActionRefused("Enable the location before binding a connection to it.")
        if connection_id == SLACK_CONNECTION_ID:
            raise ChannelActionRefused(
                "A location cannot hold the Slack connection: its token is one person's view of Slack."
            )
        catalog = _catalog_extension(self.runtime)
        if catalog is None:
            raise ChannelActionRefused("There are no connections on this server.")
        principal = service_account_principal(account)
        subject = location_subject(self.settings.team_id, location.channel_id)

        async def admitted() -> bool:
            # Re-read after the catalog has read every generation it fences the binding on (ADR 0202):
            # a disable sets the bit before it bumps, so a disable in any gap is seen here or fenced.
            current = await self.runtime.location_account(LOCATION_PROVIDER, subject)
            return current is not None and not current.disabled and current.user_id == account.user_id

        try:
            return await catalog.bind_service_account(
                self.runtime.db,
                tenant_id=principal.tenant_key,
                account_id=principal.user_id,
                connection_id=connection_id,
                scopes=await self.runtime.held_scopes(principal),
                by=by,
                admitted=admitted,
                **({"credential": credential} if credential is not None else {}),
            )
        except ValueError as refused:
            raise ChannelActionRefused(str(refused)) from refused

    async def _unbind(
        self, location: Location, account: ServiceAccount, connection_id: str, *, by: str
    ) -> Mapping[str, Any]:
        """The location's own grant revoked — with every consent still pending for it — or its binding of
        a shared credential deleted, never the shared credential itself (ADR 0202)."""
        catalog = _catalog_extension(self.runtime)
        if catalog is None:
            raise ChannelActionRefused("There are no connections on this server.")
        try:
            removed = await catalog.unbind_service_account(
                self.runtime.db,
                tenant_id=account.tenant_key,
                account_id=account.user_id,
                connection_id=connection_id,
                by=by,
            )
        except ValueError as refused:
            raise ChannelActionRefused(str(refused)) from refused
        await self.store.touch_location(location, by=by)
        return {"removed": bool(removed)}

    async def _cancel_consent(
        self, location: Location, account: ServiceAccount, connection_id: str, *, by: str
    ) -> Mapping[str, Any]:
        """Drop the consent pending for the location's own grant of a connection (ADR 0210)."""
        catalog = _catalog_extension(self.runtime)
        if catalog is None or not callable(getattr(catalog, "cancel_service_account_consent", None)):
            raise ChannelActionRefused("The connections on this server cannot cancel a pending consent.")
        try:
            cancelled = await catalog.cancel_service_account_consent(
                self.runtime.db,
                tenant_id=account.tenant_key,
                account_id=account.user_id,
                connection_id=connection_id,
                by=by,
            )
        except ValueError as refused:
            raise ChannelActionRefused(str(refused)) from refused
        await self.store.touch_location(location, by=by)
        return {"cancelled": bool(cancelled)}

    # --- helpers ---------------------------------------------------------------------------------

    async def _existing(self, channel_id: str) -> tuple[Location, ServiceAccount]:
        location = await self.store.get_location(self.settings.team_id, channel_id)
        account = await self.runtime.location_account(
            LOCATION_PROVIDER, location_subject(self.settings.team_id, channel_id)
        )
        if location is None or account is None:
            raise ChannelActionRefused("That location was never enabled here.")
        return location, account

    async def _describe(self, channel_id: str, arguments: Mapping[str, Any]) -> tuple[str, str | None]:
        """The location's channel type and name: what the operator said, else what Slack says, else what
        the request recorded. A type that is not a shared location's is refused."""
        channel_type = arguments.get("channel_type")
        name = arguments.get("name")
        if (channel_type is None or name is None) and self.client is not None:
            found = await read_conversation(self.client, channel_id)
            if found.missing_scope is not None:
                logger.info("Slack: conversations.info for %s needs %s", channel_id, found.missing_scope)
            elif found.error is not None:
                logger.info("Slack: conversations.info for %s failed: %s", channel_id, found.error)
            # Only a type Slack named: an answer with no recognisable flag is unknown, never "channel".
            channel_type = channel_type if channel_type is not None else found.channel_type
            name = name or found.name
        if channel_type is None:
            requests = {r.channel_id: r for r in await self.store.list_requests(self.settings.team_id)}
            if channel_id in requests:
                channel_type = requests[channel_id].channel_type
        if channel_type not in SHARED_CHANNEL_TYPES:
            raise ChannelActionRefused(
                "Only a channel, a private channel or a group DM can be a location — say which with channel_type."
                if channel_type is None
                else "A direct message is one person's, never a shared location."
            )
        if name is not None and (not isinstance(name, str) or len(name) > _NAME_MAX):
            raise ChannelActionRefused("A location's name is a short text.")
        return str(channel_type), name


def _catalog_extension(runtime: Any) -> Any | None:
    """The connection catalog — the connections extension's state (ADR 0256) and its source
    (ADR 0257) — found through the runtime, never imported: its package brings the web channel with it, which this
    channel's import contract keeps out. It is the one object that keeps grants, so a location's are
    read and written through it."""
    candidates = [
        *getattr(runtime, "extension_states", {}).values(),
        *(getattr(extension, "source", None) for extension in runtime.extensions.values()),
    ]
    for candidate in candidates:
        if callable(getattr(candidate, "connections", None)) and callable(
            getattr(candidate, "bind_service_account", None)
        ):
            return candidate
    return None


def _catalog(runtime: Any) -> dict[str, Any]:
    """Every connection declared on this server."""
    catalog = _catalog_extension(runtime)
    return dict(catalog.connections()) if catalog is not None else {}


def _bindable(connection_id: str, spec: Any) -> bool:
    """A credential a location can hold: per account with a consent to complete, or shared."""
    if connection_id == SLACK_CONNECTION_ID:
        return False
    scope = credential_scope(spec.resolver)
    return scope == "shared" or (scope == "account" and isinstance(spec.resolver, Connectable))


def _label(location: Location) -> str:
    return f"#{location.name}" if location.name else location.channel_id


def _service_account_name(arguments: Mapping[str, Any]) -> str | None:
    """The service account an action names, or ``None`` when it names none."""
    value = arguments.get("service_account")
    if value is None:
        return None
    if not isinstance(value, str) or not SERVICE_ACCOUNT_NAME.fullmatch(value):
        raise ChannelActionRefused(
            "A service account's name is lowercase letters, digits, dots, dashes or underscores, up to 64 characters."
        )
    return value


def _location_id(location: str | None) -> str:
    if not location or not _LOCATION_ID.fullmatch(location):
        if location and location.startswith("D"):
            raise ChannelActionRefused("A direct message is one person's, never a shared location.")
        raise ChannelActionRefused("Name the location by its Slack channel id (C… or G…).")
    return location


def _connection_id(arguments: Mapping[str, Any]) -> str:
    value = arguments.get("connection")
    if not isinstance(value, str) or not value:
        raise ChannelActionRefused("Name the connection to bind or unbind.")
    return value


#: What ``set_access`` may name; anything else — the retired whole-replace ``scopes`` among it — is
#: refused rather than guessed at.
_ACCESS_FIELDS = ("roles", "direct_scopes", "denied_scopes")
_MAX_ROLES = 32
_ROLE_MAX = 64


def _optional_names(arguments: Mapping[str, Any], key: str) -> list[str] | None:
    """A list of names when ``key`` is given — empty clears — and ``None`` when it is left out."""
    if key not in arguments:
        return None
    value = arguments[key]
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise ChannelActionRefused(f"{key} is a list of names.")
    return [item.strip() for item in value]


__all__ = ["ACTIONS", "LocationAdministration", "service_account_principal"]
