"""The HTTP API over the runtime (ADR 0037): any adapter-wrapped agent behind one API, plus
whatever channels the application adds.

Endpoints this layer serves itself, reachable by any deployment:

    GET    /api/conversations         the tenant's conversations, latest first.
    GET    /api/conversations/replay  turn-grouped AG-UI event replay of one conversation, plus the
                                      ratings already given on its messages (?conversation_id=…).
    PATCH  /api/conversations         rename one conversation (id and title in the JSON body).
    GET    /api/conversations/dependents
                                      what erasing one conversation could take along
                                      (?conversation_id=…), with the fingerprint of that set;
                                      owner only.
    DELETE /api/conversations         erase one conversation (?conversation_id=…); with
                                      ``&dependents=true&fingerprint=`` (the listing's) also the
                                      conversations extensions derived from it, resolved
                                      server-side in the same transaction; refused unless they
                                      are what was listed. One without the other is a 422.
    POST /api/feedback                rate one assistant message (thumbs up/down); idempotent. Sending
                                      category/comment writes them; omitting them keeps any existing
                                      note.
    DELETE /api/feedback              un-rate a message (?conversation_id=…&message_id=…).
    POST /api/bug-reports             file a bug report — with or without a conversation attached.
    GET  /health                      liveness probe; reports which instance answered.
    POST /agui                        the AG-UI run endpoint — the common interface every client
                                      and channel consumes (``rb2.serve.agui``, ADR 0168).

Client-supplied ids stay out of path segments (ADR 0054): requests without a JSON body carry them
in the query, and requests with one carry them in that body.

``GET /api/config`` and the chat SPA are the **web channel's** (``rb2.web``, ADR 0034) — an
extension part mounted here like any other channel's, and only when the application adds it
(ADR 0168). A server with no channel at all serves a welcome screen at ``/`` instead
(``rb2.serve.welcome``).

Per-turn persistence keeps the history layer's guarantees: everything commits in one transaction
under the conversation row lock (``AguiStore.turn``), and a failed run is still a recorded turn
(status='error' + the RUN_ERROR event in the log). The event stream is buffered in memory during the
run and persisted at the end — an acceptable PoC trade-off (a crash mid-run loses that run's events
but never corrupts prior turns; the client saw RUN_ERROR/loss anyway).

Which agent serves a conversation: the conversation's registered ``sdk`` wins (agent memory is not
portable across SDKs); a new conversation takes ``forwardedProps.agent`` or the ``AGUI_AGENT`` env
default.
"""

from __future__ import annotations

import dataclasses
import importlib.metadata
import logging
import os
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from rb2.db import Database

from rb2.config import ConfigError, StorageConfig, base_url
from rb2.core.adapter import AgentAdapter
from rb2.core.after_reply import AfterReplyProducer
from rb2.core.config import allowed_origins, base_url_is_local, cors_origins_defaulted
from rb2.core.epilogue import DEFAULT_EPILOGUE_BUDGET_S, EpilogueProducer
from rb2.core.extension import (
    Extension,
    ExtensionRoster,
)
from rb2.core.identity import IdentityContribution
from rb2.core.persistence import PersistencePolicy
from rb2.core.principal import Principal
from rb2.core.runtime import AgentRuntime, InvalidConversationTitle
from rb2.history.memory_journal import PayloadCipher
from rb2.history.retention import ErasureRefused, dependents_fingerprint

from .agui import agui_router
from .channel_console import channel_console_router
from .configuration import ApplicationConfig
from .console_reads import console_reads_router
from .feature_flags import feature_config_router, feature_flags_router, route_gate
from .feature_plan import FeaturePlan
from .identity import (
    get_principal,
)
from .launcher import INSTANCE_ENV
from .lifecycle import ApplicationLifecycle
from .mounts import Mount, attach_mounts
from .observability import observability_router
from .routes import api_endpoints, route_key
from .subagent_console import subagent_console_router
from .welcome import welcome_router

if TYPE_CHECKING:
    from .application import RagbitsApp

logger = logging.getLogger("serve")

_BLOB_ID_SHAPE = re.compile(r"[0-9a-f]{64}")  # a bare sha256 hexdigest (see blobs.make_ref)


def _configure_observability() -> None:
    """Tell the host's metrics what this process is, and subscribe them to the record store.

    The execution mode and the record backend are the two axes a cutover is compared along, so
    they are read once here and attached to the series rather than sampled per call. A
    configuration that cannot be parsed leaves the defaults (``unknown``) in place: an
    unattributed metric is a smaller problem than a boot that fails over a label.
    """
    from rb2.config import ExecutionPolicy
    from rb2.host.observability import configure_metrics, install_store_health, install_store_observer

    try:
        mode = ExecutionPolicy.from_env(os.environ).mode
    except ConfigError:
        mode = "unknown"
    try:
        backend = StorageConfig.from_env(os.environ).backend
    except ConfigError:
        backend = "unknown"
    configure_metrics(mode=mode, backend=backend)
    install_store_observer()
    install_store_health()


def _host_authority() -> bool:
    """Whether this process owns the record — ``[storage] authority = host`` (ADR 0127).

    Read from the environment rather than from an argument because it is a deployment fact, not an
    application choice: the same ``create_app()`` call serves both authorities, and which one it is
    under is decided by whoever started it. A configuration this cannot parse is not this
    function's to refuse — ``open_database`` refuses it, with the message that explains it — so
    it answers "not the authority" and the legacy surface stays selectable.
    """
    try:
        return StorageConfig.from_env(os.environ).authority == "host"
    except ConfigError:
        return False


def _registered_routes(app: FastAPI) -> set[tuple[str, str]]:
    """Every (method, normalised path) the app already serves, included routers included."""
    return {route_key(path, method) for path, method in api_endpoints(app.routes)}


def _attach_extra_routers(app: FastAPI, extra_routers: list[tuple[APIRouter, str]]) -> None:
    """Include an application's own routers, refusing any path ragbits already serves.

    Called after every ragbits route is registered and before the SPA catch-all, so the check sees
    the whole server. Every conflict is reported at once: fixing them one boot at a time, when the
    app owns twenty routes, is its own kind of unpleasant.
    """
    reserved = _registered_routes(app)
    # Every extra route is checked against ragbits's routes AND against every extra route already
    # seen. Checking only `reserved` left the guard blind to the collisions most likely to happen in
    # an app's own code: two `use_router()` calls claiming one path, or a router that declares the
    # same path twice. Those shadow each other exactly as a ragbits collision would — FastAPI matches
    # in registration order — so the guard would have waved through the failure it exists to catch.
    seen: dict[tuple[str, str], str] = {}
    ragbits_conflicts: list[str] = []
    app_conflicts: list[str] = []
    for router, prefix in extra_routers:
        label = f"{type(router).__name__}(prefix={prefix!r})" if prefix else type(router).__name__
        for path, method in api_endpoints(router.routes, prefix):
            key = route_key(path, method)
            if key in reserved:
                ragbits_conflicts.append(f"{method.upper()} {path}")
            elif (owner := seen.get(key)) is not None:
                app_conflicts.append(f"{method.upper()} {path}  (also declared by {owner})")
            else:
                seen[key] = label

    if ragbits_conflicts or app_conflicts:
        sections = []
        if ragbits_conflicts:
            listed = "\n  ".join(sorted(set(ragbits_conflicts)))
            sections.append(f"these application routes collide with endpoints ragbits already serves:\n  {listed}")
        if app_conflicts:
            listed = "\n  ".join(sorted(set(app_conflicts)))
            sections.append(f"these application routes collide with each other:\n  {listed}")
        raise ValueError(
            "\n".join(sections) + "\n"
            "FastAPI matches in registration order, so one of the two would silently never run. "
            "Mount the router under a prefix (app.use_router(router, prefix='/app')) or drop the "
            "colliding route."
        )

    for router, prefix in extra_routers:
        app.include_router(router, prefix=prefix)


def _mount_channels(app: FastAPI, runtime: AgentRuntime, extensions: dict[str, Extension]) -> None:
    """Mount every enabled channel (ADR 0034) — last of all, in extension-id order.

    A channel's routes come after the application's own routers, so a catch-all it mounts (the
    web channel's SPA) cannot shadow them; the collision guard still applies in the other
    direction: an HTTP route a channel registers that the app or ragbits already serves is refused,
    naming it, rather than silently losing the match.
    """
    for ext in extensions.values():
        if ext.channel is None or ext.channel.mount is None:
            continue
        ext.channel.mount(runtime, app)
        # A route registered twice is exactly a collision: count every (method, path) the whole
        # server now serves, included routers descended into.
        counts = Counter(route_key(path, method) for path, method in api_endpoints(app.routes))
        duplicated = sorted(f"{method} {path}" for (method, path), n in counts.items() if n > 1)
        if duplicated:
            listed = "\n  ".join(duplicated)
            raise ValueError(
                f"channel {ext.id!r} registers routes this server already serves:\n  {listed}\n"
                "FastAPI matches in registration order, so one of the two would silently never run."
            )


class RenameConversationRequest(BaseModel):
    conversation_id: str = Field(min_length=1)
    title: str


def _installed_ragbits_version() -> str | None:
    """``None`` when ragbits runs from a source tree no installer has registered — then there is no
    distribution to read a version from, and the field answers as an older image would."""
    try:
        return importlib.metadata.version("rb2")
    except importlib.metadata.PackageNotFoundError:
        return None


def build_fastapi_app(
    adapters: dict[str, AgentAdapter] | None = None,
    db: Database | None = None,
    erase_usage: str = "tombstone",
    memory_cipher: PayloadCipher | None = None,
    epilogue: list[EpilogueProducer] | None = None,
    classify_inline: bool = False,
    epilogue_budget_s: float = DEFAULT_EPILOGUE_BUDGET_S,
    after_reply: list[AfterReplyProducer] | None = None,
    extensions: dict[str, Extension] | None = None,
    extra_routers: list[tuple[APIRouter, str]] | None = None,
    rosters: Mapping[str, ExtensionRoster] | None = None,
    *,
    cors_origins: Sequence[str] | None = None,
    db_factory: Callable[[], Database] | None = None,
    persistence_policy: PersistencePolicy | None = None,
    defer_title: bool = False,
    mounts: Sequence[Mount] | None = None,
    _application: RagbitsApp | None = None,
) -> FastAPI:
    """FastAPI factory. ``adapters``/``db`` are injectable for tests (``db``
    ``None`` opens the server's embedded database at startup — see
    ``rb2.history.db.resolve_db_path``). The chat UI's payload and the frontend dist
    are the web channel's (``rb2.web``): add it to a ``RagbitsApp`` (``add_channel(WebChannel()...)``,
    ADR 0168) or pass its extension here (``extensions={"web": WebChannel()...extension()}``).
    ``POST /agui`` belongs to ``rb2.serve`` and is served independently of channels.
    ``erase_usage`` is the consumer's policy for a deleted conversation's billing rows —
    ``"tombstone"`` (anonymize, keep sums stable) or ``"delete"``
    (see ``rb2.history.retention.erase_conversation``). Write-time annotation is a serve
    extension now (``rb2.annotations.serve.annotations``), riding the generic ``TurnHooks``
    phases like any other installed feature. ``memory_cipher`` is the at-rest encryption seam
    for memory-journal payloads (ADR 0015, the journal ADR) — ``None`` stores them as
    plain bytes. ``extra_routers`` is the application's own HTTP surface (``RagbitsApp.use_router``)
    as ``(router, prefix)`` pairs — included after every ragbits route, so a path ragbits already owns
    is refused rather than silently shadowed. ``extensions`` pins the extension set (tests,
    ``RagbitsApp``); ``None`` discovers every installed one — no channel among them, since a channel
    is only there when an application adds it (ADR 0168). ``rosters``
    is each agent's declared extension roster (``{agent name: ExtensionRoster}``, ADR 0038);
    ``None`` with no ``adapters`` reads the process-global ``init_agent`` registry's, and an agent
    without one gets every installed extension in id order. ``persistence_policy`` prepares
    buffered turn content before the write (ADR 0083); ``defer_title`` moves the first-turn
    title from first contact into the final turn transaction — set it alongside a policy
    that transforms titles, since a policy alone does not change when the title lands.

    ``mounts`` is the application's ASGI
    sub-applications and static sites (``RagbitsApp.mount`` / ``mount_static``, ADR 0111), registered
    after every route and ahead of the SPA catch-all, their lifespans entered inside this server in
    declaration order."""

    # The bare factory retains the old process-global entry point as a compatibility shim.
    # RagbitsApp always supplies its own adapters, including an explicitly empty registry.
    if adapters is None and _application is None:
        import warnings

        from rb2.core.registration import build_adapters_for, registered_agents, rosters_for

        legacy = registered_agents()
        if legacy:
            warnings.warn(
                "building an app from process-global registrations is deprecated; use RagbitsApp.fastapi()",
                DeprecationWarning,
                stacklevel=2,
            )
            adapters = build_adapters_for(legacy)
            if rosters is None:
                rosters = rosters_for(legacy)
    config = ApplicationConfig.resolve(
        application=_application,
        extensions=extensions,
        adapters=adapters,
        erase_usage=erase_usage,
        classify_inline=classify_inline,
    )
    resolved_extensions = config.extensions
    feature_plan = FeaturePlan.resolve(_application, resolved_extensions, exact=extensions is not None)
    if _application is not None:
        from rb2.web import WEB_CHANNEL_ID, WebChannel

        # Only a dist the app named itself: an environment-handed one is the launcher's, checked
        # (and ignored with a warning when unbuilt) by the web channel at mount.
        web = _application.channels().get(WEB_CHANNEL_ID)
        if isinstance(web, WebChannel) and web.frontend_dir is not None:
            feature_plan = feature_plan.validate_frontend(web.frontend_dir / "ragbits-ui.json")
    no_auth = config.no_auth
    # The runtime (ADR 0034): the whole turn lifecycle and the reads over it. Constructed
    # here so the channels can mount against it; opened in the lifespan, once the server owns
    # its database. Extension config() is snapshotted by the constructor — at build, where a
    # raise fails the boot that can fix it. The user directory it needs for display names comes
    # from whichever extension contributes identity, handed in as a callable because core imports
    # no feature distribution (ADR 0037, ADR 0039).
    runtime = AgentRuntime(
        extensions=resolved_extensions,
        identity=IdentityContribution(config.identity_providers, config.user_directory, config.linked_identities),
        rosters=rosters,
        erase_usage=config.erase_usage,
        epilogue=epilogue or [],
        epilogue_budget_s=epilogue_budget_s,
        after_reply=after_reply or [],
        memory_cipher=memory_cipher,
        persistence_policy=persistence_policy,
        defer_title=defer_title,
        upload_limits=_application.upload_limits() if _application is not None else None,
        feature_flags=_application.feature_flags() if _application is not None else None,
    )

    lifecycle = ApplicationLifecycle(
        runtime,
        config,
        db=db,
        db_factory=db_factory,
        mounts=mounts or (),
        tasks=_application.tasks() if _application is not None else None,
    )
    app = FastAPI(title="Unified AG-UI server", lifespan=lifecycle.lifespan)
    app.state.configuration = config
    app.state.feature_plan = feature_plan
    app.state.lifecycle = lifecycle
    app.state.memory_cipher = memory_cipher

    # Cookie-based sessions need credentialed CORS, which browsers refuse together with a wildcard
    # origin — AGUI_ALLOWED_ORIGINS must name every origin (e.g. the Vite dev server) explicitly.
    # Browsers reject `*` + credentials client-side with no server-visible signal, so fail loudly
    # here instead of silently constructing a CORS config that can never actually work.
    origins = list(cors_origins) if cors_origins is not None else allowed_origins()
    if "*" in origins:
        raise RuntimeError(
            "AGUI_ALLOWED_ORIGINS cannot include '*' — wildcard origins are incompatible with "
            "credentialed CORS (cookies). List explicit origins instead."
        )
    # The other half of that misconfiguration, and the quieter one (ADR 0052): the allowlist left at
    # its default on a deployment. The default names this repo's Vite dev origins with credentials
    # allowed, so any process holding :5173/:5175 on a signed-in user's machine — another project's
    # dev server, anything that can bind a loopback port — can make credentialed cross-origin calls
    # to production. Confined to a local BASE_URL it is exactly right, which is why the condition is
    # the origin rather than the allowlist alone, and why `ragbits run` and every example still boot
    # with nothing set. Not gated on the no-auth hatch: that combination is already refused on a
    # reachable http:// origin, and on an https:// one there is no session to steal.
    if cors_origins is None and not no_auth and cors_origins_defaulted() and not base_url_is_local():
        raise RuntimeError(
            f"AGUI_ALLOWED_ORIGINS is unset, but BASE_URL is not a local origin ({base_url()}) — "
            "CORS would default to this repo's localhost dev origins with credentials allowed, "
            "letting any process on those ports on a signed-in user's machine call this server as "
            "them. Set AGUI_ALLOWED_ORIGINS to your frontend origin(s), or to an empty string if "
            "nothing calls this server cross-origin."
        )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        # The methods this API actually serves (plus the CORS preflight OPTIONS) — narrower than "*"
        # with credentialed CORS, for free.
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )
    for _ext in resolved_extensions.values():
        # A flagged extension's routes answer 404 while it is switched off (ADR 0166).
        _gate = [Depends(route_gate(_ext.id))] if _ext.id in runtime.feature_flags.flagged else []
        for _router in _ext.routers:
            app.include_router(_router, dependencies=_gate)
    # The console's switch for them, launcher-only; served on every server, empty without flags.
    from rb2.config import screening_failure_policy

    logger.info("Credential screening policy=%s", screening_failure_policy())
    from .client_config import client_config_router

    app.include_router(client_config_router(runtime))
    app.include_router(feature_flags_router())
    # What the flags resulted in, for the launcher: core's, so it is served whatever channels the
    # application added — the web channel's `/api/config` is not the only way to read it (ADR 0173).
    # An application that withholds conversation content serves the launcher none of it (ADR 0231).
    withheld = _application is not None and _application.conversations_withheld()
    # The theme the console wears for this project rides the same read (ADR 0272).
    console_theme = _application.console_theme() if _application is not None else None
    app.include_router(feature_config_router(withhold_conversations=withheld, console_theme=console_theme))
    # The channels the application added, as each describes itself, for the console (ADR 0181).
    app.include_router(channel_console_router(withhold_conversations=withheld))
    # The sub-agents the application registered, listed and run from the console (ADR 0244).
    app.include_router(subagent_console_router(_application.subagents() if _application is not None else []))
    # The AG-UI run endpoint: the common interface every client and channel consumes, served
    # whether or not any channel was added (ADR 0168).
    app.include_router(agui_router(runtime))

    # The host's console-read surface (ADR 0127, T12), served only where this process *is* the
    # record authority. Under the legacy instance authority the console still reads the launcher's
    # aggregate copy, and mounting these routes there would offer an answer this process is not
    # the source of.
    if _host_authority():
        app.include_router(console_reads_router(withhold_conversations=withheld))
        # The operational surface beside it (T20): metrics, readiness and the baseline snapshot,
        # plus the two subscriptions that let the record store's own events reach them. Mounted
        # under the same condition for the same reason — under the legacy authority these numbers
        # would describe a store this process is not the source of.
        app.include_router(observability_router())
        _configure_observability()

    # --- history endpoints ---------------------------------------------------------------------

    @app.get("/api/conversations")
    async def list_conversations(request: Request, principal: Principal = Depends(get_principal)) -> dict:
        """The caller's conversations, latest first — see ``AgentRuntime.list_conversations``."""
        return await request.app.state.runtime.list_conversations(principal)

    @app.get("/api/conversations/replay")
    async def get_conversation(
        conversation_id: Annotated[str, Query(min_length=1)],
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> dict:
        """Turn-grouped replay of one conversation — see ``AgentRuntime.read_conversation``. A
        conversation the caller may not read is a 404, same as a wrong id. A non-owner sees no
        ``feedback``: the owner's ratings are the owner's, not part of what any share grants."""
        payload = await request.app.state.runtime.read_conversation(principal, conversation_id)
        if payload is None:
            raise HTTPException(status_code=404, detail="unknown conversation")
        return payload

    @app.get("/api/conversations/activity")
    async def get_conversation_activity(
        conversation_id: Annotated[str, Query(min_length=1)],
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> dict:
        """When one conversation last changed — see ``AgentRuntime.conversation_activity``. A single
        row read, so a client can poll it; unreadable is a 404, same as ``replay``."""
        payload = await request.app.state.runtime.conversation_activity(principal, conversation_id)
        if payload is None:
            raise HTTPException(status_code=404, detail="unknown conversation")
        return payload

    @app.get("/api/conversations/usage")
    async def get_conversation_usage(
        conversation_id: Annotated[str, Query(min_length=1)],
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> dict:
        """Per-turn model usage of one conversation — see ``AgentRuntime.read_conversation_usage``.
        Its owner's only: anyone else, a share recipient included, gets the 404 ``replay`` gives a
        stranger."""
        payload = await request.app.state.runtime.read_conversation_usage(principal, conversation_id)
        if payload is None:
            raise HTTPException(status_code=404, detail="unknown conversation")
        return payload

    # --- artifact download -----------------------------------------------------------------------

    @app.get("/blobs/{blob_id}")
    async def get_blob(blob_id: str, request: Request, principal: Principal = Depends(get_principal)) -> Response:
        """Download an artifact's bytes — see ``AgentRuntime.read_blob``; anything it will not hand
        over 404s. Sharing this download is what lets images and artifacts in a shared
        conversation load for its recipients.

        Served as a forced download (``Content-Disposition: attachment`` + ``nosniff``): a blob's
        media type is client- or agent-supplied, so an uploaded ``text/html`` / SVG must never render
        inline on this (cookie-authenticated) origin."""
        if _BLOB_ID_SHAPE.fullmatch(blob_id) is None:
            # Every real id is a bare sha256 hexdigest (blobs.make_ref) — anything else can't
            # exist, so it 404s here instead of reaching the ownership/data queries.
            raise HTTPException(status_code=404, detail="unknown blob")
        found = await request.app.state.runtime.read_blob(principal, blob_id)
        if found is None:
            raise HTTPException(status_code=404, detail="unknown blob")
        data, media_type = found
        return Response(
            content=data,
            media_type=media_type,
            headers={"Content-Disposition": "attachment", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/api/conversations/dependents")
    async def get_conversation_dependents(
        conversation_id: Annotated[str, Query(min_length=1)],
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> dict:
        """The conversations derived from an owned one — see ``AgentRuntime.conversation_dependents``.
        What the owner is asked about before an erase; empty when there are none, a 404 when the
        caller does not own the conversation, a 409 — the erase's own refusal — when the erase
        would refuse this set (a dependent of another owner, more than it would take along)."""
        try:
            found = await request.app.state.runtime.conversation_dependents(principal, conversation_id)
        except ErasureRefused as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if found is None:
            raise HTTPException(status_code=404, detail="unknown conversation")
        return {
            "dependents": [dataclasses.asdict(dependent) for dependent in found],
            "fingerprint": dependents_fingerprint(found),
        }

    @app.delete("/api/conversations", status_code=204)
    async def delete_conversation(
        conversation_id: Annotated[str, Query(min_length=1)],
        request: Request,
        dependents: bool = False,
        fingerprint: Annotated[str | None, Query(min_length=1)] = None,
        principal: Principal = Depends(get_principal),
    ) -> Response:
        """Erase an owned conversation — see ``AgentRuntime.erase_conversation``. ``dependents=true``
        with the listing's ``fingerprint`` is the owner's opt-in to erase what extensions derived
        from it too; ids are never sent, the server finds them inside the erase transaction and
        refuses (409) unless they are what the owner was shown (ADR 0184). The two come together
        or not at all (422): an opt-in without a fingerprint would take along what nobody saw, and a
        fingerprint without the opt-in would silently do a plain erase."""
        if dependents != (fingerprint is not None):
            raise HTTPException(
                status_code=422, detail="dependents=true and the listing's fingerprint must be sent together"
            )
        try:
            erased = await request.app.state.runtime.erase_conversation(
                principal, conversation_id, dependents_fingerprint=fingerprint
            )
        except ErasureRefused as exc:
            raise HTTPException(status_code=409, detail=f"{exc}; nothing was erased") from exc
        if not erased:
            raise HTTPException(status_code=404, detail="unknown conversation")
        return Response(status_code=204)

    @app.patch("/api/conversations")
    async def rename_conversation(
        body: RenameConversationRequest,
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> dict:
        """Rename an owned conversation — see ``AgentRuntime.rename_conversation``."""
        try:
            renamed = await request.app.state.runtime.rename_conversation(principal, body.conversation_id, body.title)
        except InvalidConversationTitle as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if renamed is None:
            raise HTTPException(status_code=404, detail="unknown conversation")
        return renamed

    # --- liveness ----------------------------------------------------------------------------

    @app.get("/health")
    async def health() -> dict:
        """Liveness, plus *whose* liveness.

        A bare ``200`` says something is listening, not which replica of which revision — and a
        replica owns its own database file, so an answer worth anything has to be attributable
        (`contract/agent-image/v1.md`). ``null`` when no launcher started this process.

        The variable's name is imported from where a launcher token's audience is verified — one
        contract name, one spelling of it.

        ``ragbits_version`` is the installed ``rb2`` distribution's version — a live fact about
        this image, which is what the console compares against the launcher's own version to
        flag a project built on a stale base (ADR 0028). Nobody rebuilds it for you since
        the build left the cluster (ADR 0028); the hint is all the launcher can offer.
        """
        return {
            "status": "ok",
            "instance": os.getenv(INSTANCE_ENV) or None,
            "ragbits_version": _installed_ragbits_version(),
        }

    # The application's own surface, last of the routes and ahead of the SPA mount: every ragbits
    # endpoint is registered by now, so the collision check below sees the complete server.
    if extra_routers:
        _attach_extra_routers(app, extra_routers)

    # The channels (ADR 0034), last of all: the web channel's SPA catch-all must come after
    # every API route, the application's own included.
    _mount_channels(app, runtime, resolved_extensions)
    # No channel at all is allowed (ADR 0168) — an app serving AG-UI to clients of its own, or one
    # not wired up yet — and `/` then says so instead of 404ing: what is running, the console, the
    # docs and how to add a channel. Unless the application's own routes already answer `/`.
    if not any(ext.channel is not None for ext in resolved_extensions.values()) and not any(
        path == "/" and method == "GET" for path, method in api_endpoints(app.routes)
    ):
        app.include_router(welcome_router())

    # The application's mounts (ADR 0111), placed by the framework: after every HTTP route the
    # server has — so the shadowing check sees all of them — and ahead of the SPA catch-all.
    attach_mounts(app, mounts or ())

    return app


#: Memoized backing store for the module-level ``app`` below. Built on first access, never at import.
_default_app: FastAPI | None = None


def __getattr__(name: str) -> Any:
    """Build the module-level ``app`` on first access rather than at import (PEP 562).

    ``python -m rb2.serve`` points uvicorn at the import string ``rb2.serve.app:app``, which is
    the only reason this module has ever had one — every other caller builds its own through
    :func:`build_fastapi_app`. Constructing it at import made every one of those callers pay for a
    second, unused app, and turned any construction error into a traceback on *their* import line.

    :class:`rb2.core.identity.NoAuthProvider`'s origin check was the first such error, and the
    CORS allowlist guard in :func:`build_fastapi_app` is the second (ADR 0039, ADR 0052): with
    ``RAGBITS_AUTH_DISABLED`` set on a reachable ``http://`` origin,
    ``from rb2.serve.app import build_fastapi_app`` died before the caller could do anything about
    it — including the ``RagbitsApp.fastapi()`` import, so every example failed that way. The refusal
    belongs to the boot, so the boot is where it has to happen.
    """
    if name != "app":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    global _default_app
    if _default_app is None:
        _default_app = build_fastapi_app()
    return _default_app
