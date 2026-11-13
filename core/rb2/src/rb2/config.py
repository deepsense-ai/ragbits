"""Process-wide configuration every layer shares: env loading, tenancy defaults, and this
server's own origin.

Before the identity seam (ADR 0039) each of ``rb2.history.config``, ``rb2.serve.config``
and ``rb2.auth.config`` carried its own hand-maintained copy of ``load_env``/``default_tenant``/
``allowed_origins``/``base_url``, with comments explaining the duplication as cycle-avoidance:
``rb2.auth`` could not import ``ragbits``, because ``ragbits`` depended on ``rb2.auth``. Auth is a
serve extension now and the dependency points one way, so the copies collapse here.

Nothing in this module is auth-specific. It answers three questions that are properties of the
*deployment*, not of any one feature: what the environment says, which tenant an unscoped read
belongs to, and what URL a browser reaches this server at.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from ipaddress import ip_address
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

_ENV_LOADED = False


def load_env() -> None:
    """Load the repo-root ``.env`` once so API keys etc. are visible via ``os.getenv``.

    With no explicit path, ``load_dotenv`` searches upward from this file's directory, so this
    keeps working regardless of how deep the package lives inside the workspace. Existing
    environment variables win (``override=False``): shell-exported API keys are not clobbered.
    """
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    load_dotenv(override=False)
    _ENV_LOADED = True


# --- the application's app config, ahead of the environment ------------------------------------

#: What the running application's app config answers for a ragbits setting (ADR 0279): a field bound
#: to ``RAGBITS_TURNS_PER_HOUR`` with ``rb2.Env`` is what ragbits reads for that setting while the
#: server runs — its console value, else the environment, else the field's default. ``None`` when
#: no app config is installed, or it binds no field to the name asked about.
SettingSource = Callable[[str], "str | None"]

_SETTING_SOURCES: list[SettingSource] = []


def install_setting_source(source: SettingSource) -> Callable[[], None]:
    """Make ``source`` the first answer :func:`setting` asks; returns the function that removes it.

    Installed for the lifetime of a server's lifespan, so a test that builds an app with an app
    config leaves nothing behind for the next one. The most recent installation answers.
    """
    _SETTING_SOURCES.append(source)

    def remove() -> None:
        if source in _SETTING_SOURCES:
            _SETTING_SOURCES.remove(source)

    return remove


def setting(name: str) -> str | None:
    """A ragbits setting by its environment variable's name: the app config's value for the field
    bound to it, else ``os.getenv(name)``.

    The reader behind ragbits's user-facing knobs — the hourly caps, the request size cap, the share
    TTL, the SSE heartbeat — so the project's app config can carry them beside its own values and an
    operator can change an editable one from the console without a restart.
    """
    load_env()
    if _SETTING_SOURCES:
        value = _SETTING_SOURCES[-1](name)
        if value is not None:
            return value
    return os.getenv(name)


# --- tenancy --------------------------------------------------------------------------------


# tenant_id is carried in every row because the target system is multi-tenant.
def default_tenant() -> str:
    """The tenant a request belongs to when no identity supplied one (``RAGBITS_TENANT_ID``)."""
    load_env()
    return os.getenv("RAGBITS_TENANT_ID", "demo-tenant")


def default_user() -> str:
    """The ``user_id`` of the no-auth dev principal (``RAGBITS_USER_ID``) — mirrors
    :func:`default_tenant` so local dev and tests can simulate two users sharing a tenant."""
    load_env()
    return os.getenv("RAGBITS_USER_ID", "dev")


# --- "is this actually configured?" -----------------------------------------------------------

_PLACEHOLDER = "CHANGE_ME"


def configured(value: str | None) -> str | None:
    """Treat an unset env var and the literal ``.env.example`` placeholder the same way: as not
    configured. Without this, a fresh ``cp .env.example .env`` with no edits makes a feature
    report itself enabled and fail confusingly at the first real call instead of cleanly
    reporting "not configured"."""
    return value if value and value != _PLACEHOLDER else None


# --- this server's origin ---------------------------------------------------------------------


def base_url() -> str:
    """This server's externally-visible base URL — what OAuth2 callbacks and cookie scoping build on.

    Falls back to ``AGUI_HOST``/``AGUI_PORT`` with the same defaults ``rb2.serve.config``'s
    ``serve_host()``/``serve_port()`` use.
    """
    load_env()
    host = os.getenv("AGUI_HOST", "127.0.0.1")
    port = os.getenv("AGUI_PORT", "8100")
    return os.getenv("BASE_URL", f"http://{host}:{port}")


def cookie_path() -> str:
    """The path a session cookie is scoped to — ``base_url()``'s own path, else ``"/"``.

    A cookie with no path defaults to ``/``, which is right for a server that owns its origin and
    wrong for one served under a prefix. The launcher proxies every agent onto one origin
    (``…:8000/{agent}/``), so a ``session_id`` at ``/`` is one slot shared by all of them: signing
    into a second agent overwrites the first's cookie, and the first then reads a session id its own
    store never issued — you appear randomly signed out of an agent you never left.

    Read off ``base_url()`` so nothing new has to be configured: the launcher already tells each
    agent the URL it is served at. A standalone server's ``BASE_URL`` has no path and gets ``"/"``.
    """
    load_env()
    return urlparse(base_url()).path.rstrip("/") or "/"


def served_as() -> str | None:
    """The name this agent is published under, or ``None`` for a server that owns its origin.

    The launcher proxies every agent onto one origin (``…:8000/{agent}/``) and hands each one that
    URL, so the last path segment of ``base_url()`` is the name an operator registered and a reader
    sees in the address bar — the project's name, without a second thing to configure or a second
    place for it to drift from. Read off ``base_url()`` exactly as :func:`cookie_path` is, and for
    the same reason.

    Not the instance id (``RAGBITS_INSTANCE_ID``): that is a supervisor key which equals the agent
    name only for the implicit single revision, and names a revision or replica otherwise.
    """
    load_env()
    segment = urlparse(base_url()).path.rstrip("/").rsplit("/", 1)[-1]
    return segment or None


def cookies_secure() -> bool:
    """Whether a session cookie should carry the ``Secure`` flag — derived from ``base_url()``'s
    scheme rather than hardcoded, since a browser silently never sends a ``Secure`` cookie back to a
    plain-HTTP origin (only literally ``localhost``/``127.0.0.1`` are a browser-side exception to
    that — a docker-compose service name, a LAN IP, or a pre-TLS-termination staging host are not)."""
    load_env()
    return base_url().startswith("https://")


# Hosts a browser treats as a Secure-cookie exception over plain HTTP; anything else on http:// is a
# real deployment that will ship a non-Secure session cookie (see base_url_is_insecure).
#
# The literal names, plus every loopback address rather than `127.0.0.1` alone: a browser's rule is
# the whole of 127.0.0.0/8 and ::1 (W3C Secure Contexts, "potentially trustworthy origin"), and a
# dev server bound to 127.0.0.2 is no more reachable from elsewhere than .1 is. Mirrored in the
# launcher's `same_origin_allowlist_for` (launcher/ragbits/src/config.rs), which asks the same
# question about the URL it hands an agent.
_LOCAL_HOSTS = {"localhost"}


def _host_is_local(host: str) -> bool:
    """Whether ``host`` is a name or address only this machine can reach."""
    if host in _LOCAL_HOSTS:
        return True
    try:
        # An IPv6 host arrives from urlparse without its brackets; a hostname raises and is not local.
        return ip_address(host).is_loopback
    except ValueError:
        return False


def base_url_is_local() -> bool:
    """True when ``base_url()``'s host is one a browser treats as local (:func:`_host_is_local`),
    whatever the scheme — i.e. a laptop, not a deployment.

    The weaker of the two questions this module asks about ``BASE_URL``.
    :func:`base_url_is_insecure` asks whether a *cookie* is safe here, so it also passes an
    ``https://`` deployment; this asks whether anyone but the developer can reach the server at
    all, which is what a defaulted allowlist turns on (see ``rb2.serve.app``'s CORS guard).
    """
    load_env()
    return _host_is_local(urlparse(base_url()).hostname or "")


def base_url_is_insecure() -> bool:
    """True when ``base_url()`` is a non-localhost ``http://`` origin — i.e. a real deployment that
    forgot to set ``BASE_URL`` (or set it to plain HTTP), so ``cookies_secure()`` is silently False
    and a session cookie ships without ``Secure``. A loopback host (a browser's Secure-cookie
    exception, :func:`_host_is_local`) and any ``https://`` origin are fine.

    Also the condition under which the no-auth escape hatch refuses to start
    (:class:`rb2.core.identity.NoAuthProvider`): a server a browser can reach over plain HTTP from
    somewhere else is not a laptop.
    """
    load_env()
    return urlparse(base_url()).scheme == "http" and not base_url_is_local()


# --- CORS / redirect allowlist ------------------------------------------------------------------


def allowed_origins() -> list[str]:
    """CORS origins allowed to send credentials (cookies) to this server.

    Comma-separated; wildcard (``*``) is rejected by browsers together with ``allow_credentials=True``,
    so this must be an explicit list once auth is live — the default covers every dev server this
    repo ships (the chat app on :5173 and the embed demo on :5175), so the demos work against a
    real server out of the box. A rejected preflight is invisible to the page (the widget simply
    never gets an answer), which is why the default errs on inclusive.

    That inclusiveness is why the default is confined to a local ``BASE_URL``: on a deployment it
    is a boot error (:func:`cors_origins_defaulted`). Set the variable to an empty string to say
    "same-origin only" — an explicit answer, and an empty allowlist.
    """
    load_env()
    raw = os.getenv("AGUI_ALLOWED_ORIGINS", "http://localhost:5173,http://localhost:5175")
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


def cors_origins_defaulted() -> bool:
    """Whether the CORS allowlist is the built-in localhost dev default (``AGUI_ALLOWED_ORIGINS``
    unset) rather than an operator's answer — including the empty one.

    A deployment that leaves it unset credential-allows the dev origins, so any process holding one
    of those ports on a signed-in user's machine can make credentialed cross-origin calls to it.
    ``rb2.serve.app`` refuses the boot on that combination when ``BASE_URL`` is not local
    (ADR 0052)."""
    load_env()
    return os.getenv("AGUI_ALLOWED_ORIGINS") is None


def _own_origin() -> str:
    """This server's own origin, from :func:`base_url` — scheme and host only, no path."""
    parsed = urlparse(base_url())
    return f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""


def validate_return_to(return_to: str | None) -> str | None:
    """Vet a client-supplied post-login redirect target before it's stored alongside an OAuth2
    CSRF state. ``None`` in (no target requested) -> ``None`` out. A same-origin-relative path
    (``/...``, not a protocol-relative ``//...``) is always fine. An absolute URL is fine if its
    origin is this server's own, or is in :func:`allowed_origins`. Anything else -> ``None``
    (silently ignored, the callback falls back to ``/``) — this is the open-redirect guard: never
    trust a redirect target the caller supplied without checking it against an allowlist.

    **A server may always return to itself.** Sending a user back to a page on the very origin that
    just authenticated them cannot be an open redirect, so it needs no allowlist entry — and
    requiring one broke the case where the app serves its own UI. The default allowlist names the
    Vite dev origins (``:5173``/``:5175``), which is right when the frontend runs separately, but an
    app serving its own frontend — every agent behind the launcher, at ``…/{agent}/`` — had its
    ``return_to`` silently dropped and landed the user on ``/`` after a *successful* login. Under the
    launcher ``/`` is the dashboard, so a working sign-in looked like a failed one.

    Only this rule is relaxed, not :func:`allowed_origins` itself: that same list gates CORS, and
    widening it would loosen more than the redirect this needs to fix.
    """
    if not return_to:
        return None
    if any(char.isspace() or not char.isprintable() for char in return_to):
        # A browser drops tabs and newlines from a URL, so `/\t/evil.example` would be followed as
        # `//evil.example`: a target with any of them is never one this server handed out.
        logger.warning("Dropped a return_to with whitespace or control characters in it")
        return None
    if return_to.startswith("/") and not return_to.startswith(("//", "/\\")):
        return return_to
    parsed = urlparse(return_to)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""
    own = _own_origin()
    if origin and ((own and origin == own) or origin in allowed_origins()):
        return return_to
    # Dropped, and said so. Silence here is a successful login that lands on `/` — the operator
    # console, under the launcher — with nothing anywhere connecting the two, which is exactly how
    # this cost an afternoon: the launcher binds `127.0.0.1` and publishes `localhost`, both reach
    # the same server, and a browser on the other spelling offers an origin this server does not
    # know itself by.
    #
    # WARNING, though a rejected target is also the correct answer to a genuinely hostile one and
    # this sits on the login path. Two reasons it is not INFO: nothing configures application
    # loggers in a served agent (uvicorn sets up its own and leaves the root at WARNING), so INFO
    # here is a diagnostic that does not exist; and in a correctly configured deployment no client
    # ever offers a cross-origin target, so this is quiet until something is actually wrong.
    logger.warning(
        "Ignoring return_to %r: origin %r is neither this server's own (%r) nor in the allowlist %r "
        "— the sign-in callback will fall back to '/'",
        return_to,
        origin or "(unparseable)",
        own,
        allowed_origins(),
    )
    return None


# --- Credential screening (ADR 0057) ----------------------------------------------------------
#: An operator disables a screen by setting its variable to one of these; unset leaves it on.
#: Off-switches rather than opt-ins: a deployment that never heard of these variables is the one
#: that most needs them.
_OFF = frozenset({"0", "false", "no", "off"})
_ON = frozenset({"1", "true", "yes", "on"})

#: Variables already warned about, so a misconfiguration is reported once rather than per call.
_WARNED: set[str] = set()


def _enabled(name: str) -> bool:
    """A credential screen's on/off switch (ADR 0057), defaulting to on.

    An unrecognised value keeps the screen **on** — the fail-safe direction — but says so at
    WARNING rather than swallowing it. Silence here would be its own small version of the failure
    this feature exists to prevent: an operator who typed ``=disabled`` and meant it would get a
    screen that is quietly still running, with nothing anywhere to tell them. It is also the rule
    the neighbouring settings already follow (``rb2.core.config``'s ``_int_env``, "so an
    operator's typo doesn't silently configure something else entirely").
    """
    load_env()
    raw = os.getenv(name, "").strip().lower()
    if not raw or raw in _ON:
        return True
    if raw in _OFF:
        return False
    if name not in _WARNED:
        # Once per variable per process. `_enabled` is read on *every tool call*, so warning each
        # time would emit thousands of identical lines a turn — burying the fail-open ERROR that
        # this feature depends on someone actually noticing.
        _WARNED.add(name)
        logger.warning(
            "ignoring unrecognised %s=%r (expected one of %s) — the screen stays on",
            name,
            raw,
            ", ".join(sorted(_ON | _OFF)),
        )
    return True


def screening_failure_policy() -> str:
    """Strict by default. fail_open explicitly permits unchecked content on detector failure."""
    mode = os.environ.get("RAGBITS_SCREENING_FAILURE_POLICY", "fail_closed").strip().lower()
    if mode not in {"fail_closed", "fail_open"}:
        raise ValueError("RAGBITS_SCREENING_FAILURE_POLICY must be fail_closed or fail_open")
    if mode == "fail_closed" and any(
        not _enabled(name) for name in ("RAGBITS_TOOL_RESULT_SCREEN", "RAGBITS_EVENT_LOG_REDACTION")
    ):
        raise ValueError("disabled screening requires RAGBITS_SCREENING_FAILURE_POLICY=fail_open")
    return mode


def tool_result_screen_enabled() -> bool:
    screening_failure_policy()
    return _enabled("RAGBITS_TOOL_RESULT_SCREEN")


def event_log_redaction_enabled() -> bool:
    screening_failure_policy()
    return _enabled("RAGBITS_EVENT_LOG_REDACTION")


# --- Host storage and execution policy (migration plan T04) ------------------------------------
#
# The two tables the storage / runtime migration adds to a deployment's configuration, as the
# design records them (`analysis/storage-runtime-migration.html`, "Proposed configuration"):
#
#     [storage]   backend = "postgres" | "sqlite" | "redb"     (+ authority, path, DSN, budget)
#     [execution] mode = "pooled" | "conversation" | "user"    (+ idle timeout, budgets)
#
# Python reads them from the environment; the launcher reads the same tables from `config.toml`
# (`launcher/ragbits/src/config.rs`) and sends a revision's `execution` to its provider
# (`contract/execution-provider/v3.md`). Both sides refuse the same combinations, so a
# deployment fails at the first process to boot rather than at the first turn.
#
# redb is the embedded default and may be the host authority, like SQLite (ADR 0239): the launcher
# hands its host `RAGBITS_DB_BACKEND=redb` with `RAGBITS_STORAGE_AUTHORITY=host`. A bare run with no
# authority stated is still `authority = "instance"` — one embedded file per instance with optional
# aggregate replication — until the plan's T31 retires it. What is refused is *mixing* the two
# worlds in one deployment: authoritative host storage with the legacy replication switched on, or a
# file one engine wrote offered to the other as if it could be converted in place.

StorageBackend = Literal["redb", "sqlite", "postgres"]
StorageAuthority = Literal["instance", "host"]
ExecutionMode = Literal["pooled", "conversation", "user"]

STORAGE_BACKENDS: tuple[StorageBackend, ...] = ("redb", "sqlite", "postgres")
STORAGE_AUTHORITIES: tuple[StorageAuthority, ...] = ("instance", "host")
EXECUTION_MODES: tuple[ExecutionMode, ...] = ("pooled", "conversation", "user")
DEDICATED_MODES: frozenset[str] = frozenset({"conversation", "user"})

#: The design's defaults: pooled execution, a 15-minute idle timeout for a dedicated runtime.
DEFAULT_EXECUTION_MODE: ExecutionMode = "pooled"
DEFAULT_IDLE_TIMEOUT_S = 900
DEFAULT_POOL_SIZE = 1
#: The host's connection budget against PostgreSQL when the deployment states none. A local
#: default only: a non-local deployment must state its own (`StorageConfig.validate`).
DEFAULT_DB_POOL_SIZE = 8
DEFAULT_DB_POOL_TIMEOUT_S = 30.0

ENV_DB_BACKEND = "RAGBITS_DB_BACKEND"
ENV_DB_PATH = "RAGBITS_DB_PATH"
ENV_STATE_DIR = "RAGBITS_STATE_DIR"
#: The PostgreSQL DSN. `RAGBITS_DB_DSN` is the name the migration settles on; `RAGBITS_POSTGRES_DSN` is
#: what HostApp deployments set today and keeps working. Setting both to different values is refused.
ENV_DB_DSN = "RAGBITS_DB_DSN"
ENV_POSTGRES_DSN = "RAGBITS_POSTGRES_DSN"
ENV_POSTGRES_SCHEMA = "RAGBITS_POSTGRES_SCHEMA"
ENV_DB_POOL_SIZE = "RAGBITS_DB_POOL_SIZE"
ENV_DB_POOL_TIMEOUT_S = "RAGBITS_DB_POOL_TIMEOUT_S"
ENV_STORAGE_AUTHORITY = "RAGBITS_STORAGE_AUTHORITY"
ENV_AGGREGATE_URL = "RAGBITS_AGGREGATE_URL"
ENV_EXECUTION_MODE = "RAGBITS_EXECUTION_MODE"
ENV_EXECUTION_IDLE_TIMEOUT_S = "RAGBITS_EXECUTION_IDLE_TIMEOUT_S"
ENV_EXECUTION_POOL_SIZE = "RAGBITS_EXECUTION_POOL_SIZE"
ENV_EXECUTION_MAX_RUNTIMES = "RAGBITS_EXECUTION_MAX_RUNTIMES"
ENV_EXECUTION_MAX_ACTIVE_TURNS = "RAGBITS_EXECUTION_MAX_ACTIVE_TURNS"

DB_FILENAMES: Mapping[str, str] = {"redb": "ragbits.redb", "sqlite": "ragbits.sqlite"}

#: The first bytes of each engine's file. A redb file begins with ``redb`` and a SQLite file with
#: its sixteen-byte header string; anything else non-empty is neither.
_REDB_MAGIC = b"redb"
_SQLITE_MAGIC = b"SQLite format 3\x00"


class ConfigError(ValueError):
    """Configuration that cannot work, refused before anything is opened. A ``ValueError`` so the
    callers that already catch one keep doing so."""


class UnsupportedExecutionMode(ConfigError):
    """An execution mode the active provider does not advertise."""


def sniff_file_engine(path: Path) -> Literal["redb", "sqlite", "empty", "unknown"] | None:
    """Which engine wrote the file at ``path``: ``None`` when there is no file, ``"empty"`` for a
    zero-length one (either engine will initialise it), ``"unknown"`` for bytes neither wrote."""
    try:
        with open(path, "rb") as handle:
            head = handle.read(16)
    except FileNotFoundError:
        return None
    except IsADirectoryError:
        return "unknown"
    if not head:
        return "empty"
    if head.startswith(_SQLITE_MAGIC):
        return "sqlite"
    if head.startswith(_REDB_MAGIC):
        return "redb"
    return "unknown"


def _positive_int(env: Mapping[str, str], name: str, default: int | None) -> int | None:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name}={raw!r} is not an integer") from None
    if value < 1:
        raise ConfigError(f"{name}={raw!r} must be at least 1")
    return value


def _positive_float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name}={raw!r} is not a number") from None
    if value <= 0:
        raise ConfigError(f"{name}={raw!r} must be positive")
    return value


@dataclass(frozen=True)
class StorageConfig:
    """The record store a process opens, and who is allowed to be its authority.

    ``backend`` is the engine. ``authority`` is which process owns the truth: ``host`` — the store
    is authoritative, runtimes reach it only through the host, nothing replicates — or ``instance``
    — version 1's per-instance file with optional aggregate replication. ``path`` is the file for a
    file backend, ``dsn``/``schema`` the PostgreSQL target, ``pool_size``/``pool_timeout_s`` the
    host's connection budget. ``max_owners`` is how many host processes may open the store at
    once: one for a file, unbounded for PostgreSQL. ``legacy_replication`` records whether the
    legacy aggregate pair is present in the environment, which is what the mixing rule is about.
    """

    backend: StorageBackend
    authority: StorageAuthority
    path: Path | None = None
    dsn: str | None = None
    schema: str = "ragbits"
    pool_size: int = DEFAULT_DB_POOL_SIZE
    pool_timeout_s: float = DEFAULT_DB_POOL_TIMEOUT_S
    pool_size_explicit: bool = False
    legacy_replication: bool = False

    @property
    def max_owners(self) -> int | None:
        """How many host processes may hold this store open: one for a file, no bound for PostgreSQL."""
        return None if self.backend == "postgres" else 1

    @property
    def is_file(self) -> bool:
        return self.backend in ("redb", "sqlite")

    @property
    def is_legacy(self) -> bool:
        return self.authority == "instance"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, *, path: str | Path | None = None) -> StorageConfig:
        """Read the ``[storage]`` table from the environment. ``path`` is an explicit file (a CLI
        argument, a test) that outranks ``RAGBITS_DB_PATH``. Pure: nothing is opened, ``.env`` is not
        loaded — :func:`storage_config` does that."""
        env = os.environ if env is None else env
        backend = env.get(ENV_DB_BACKEND, "").strip().lower() or "redb"
        if backend not in STORAGE_BACKENDS:
            raise ConfigError(
                f"{ENV_DB_BACKEND}={backend!r} is not a backend; expected one of {', '.join(STORAGE_BACKENDS)}"
            )
        raw_authority = env.get(ENV_STORAGE_AUTHORITY, "").strip().lower()
        if raw_authority and raw_authority not in STORAGE_AUTHORITIES:
            raise ConfigError(
                f"{ENV_STORAGE_AUTHORITY}={raw_authority!r} is not an authority; "
                f"expected one of {', '.join(STORAGE_AUTHORITIES)}"
            )
        authority = raw_authority or ("instance" if backend == "redb" else "host")

        dsn = configured(env.get(ENV_DB_DSN, "").strip() or None)
        legacy_dsn = configured(env.get(ENV_POSTGRES_DSN, "").strip() or None)
        if dsn and legacy_dsn and dsn != legacy_dsn:
            raise ConfigError(f"{ENV_DB_DSN} and {ENV_POSTGRES_DSN} are both set and disagree; set one")
        dsn = dsn or legacy_dsn
        dsn_named = bool(env.get(ENV_DB_DSN, "").strip() or env.get(ENV_POSTGRES_DSN, "").strip())
        if dsn_named and dsn is None:
            raise ConfigError(f"the PostgreSQL DSN is the {_PLACEHOLDER} placeholder; set a real {ENV_DB_DSN}")

        schema = env.get(ENV_POSTGRES_SCHEMA, "").strip() or "ragbits"
        explicit_path = (
            Path(path) if path is not None else (Path(env[ENV_DB_PATH]) if env.get(ENV_DB_PATH, "").strip() else None)
        )
        file_path: Path | None = None
        if backend in DB_FILENAMES:
            if explicit_path is not None:
                file_path = explicit_path
            elif state_dir := env.get(ENV_STATE_DIR, "").strip():
                file_path = Path(state_dir) / DB_FILENAMES[backend]
            else:
                file_path = Path.cwd() / ".ragbits" / DB_FILENAMES[backend]
        elif explicit_path is not None:
            file_path = explicit_path  # refused by validate(): a path is not a PostgreSQL target

        pool_raw = env.get(ENV_DB_POOL_SIZE, "").strip()
        pool_size = _positive_int(env, ENV_DB_POOL_SIZE, DEFAULT_DB_POOL_SIZE)
        assert pool_size is not None
        return cls(
            backend=backend,  # type: ignore[arg-type]
            authority=authority,  # type: ignore[arg-type]
            path=file_path,
            dsn=dsn,
            schema=schema,
            pool_size=pool_size,
            pool_timeout_s=_positive_float(env, ENV_DB_POOL_TIMEOUT_S, DEFAULT_DB_POOL_TIMEOUT_S),
            pool_size_explicit=bool(pool_raw),
            legacy_replication=bool(env.get(ENV_AGGREGATE_URL, "").strip()),
        )

    def validate(
        self, *, role: str | None = None, require_budgets: bool = False, host_replicas: int | None = None
    ) -> StorageConfig:
        """Refuse the combinations that cannot work, and return ``self`` so a call chains.

        ``role`` is the process's agent-image role when known (``host`` may not run the legacy
        backend or authority; ``agent`` may not have storage at all). ``require_budgets`` makes an
        unstated PostgreSQL connection budget an error — a non-local deployment must say how many
        connections one host may hold. ``host_replicas`` is how many host processes the deployment
        runs, when known: a file store admits one.
        """
        b, a = self.backend, self.authority
        if role == "agent":
            raise ConfigError(
                "an agent runtime has no storage configuration; it reaches conversation state through its host"
            )
        if b == "redb":
            if self.dsn is not None or self.schema != "ragbits":
                raise ConfigError(f"PostgreSQL configuration requires {ENV_DB_BACKEND}=postgres")
        if b == "sqlite":
            if a == "instance":
                raise ConfigError(
                    f"{ENV_DB_BACKEND}=sqlite is a host-owned store and cannot run as "
                    f"{ENV_STORAGE_AUTHORITY}=instance; "
                    "the legacy per-instance backend is redb"
                )
            if self.dsn is not None or self.schema != "ragbits":
                raise ConfigError(f"PostgreSQL configuration requires {ENV_DB_BACKEND}=postgres")
        if b == "postgres":
            if self.path is not None:
                raise ConfigError(
                    f"{ENV_DB_BACKEND}=postgres cannot be combined with a database file path ({ENV_DB_PATH})"
                )
            if self.dsn is None:
                raise ConfigError(f"{ENV_DB_BACKEND}=postgres requires {ENV_DB_DSN} (or the legacy {ENV_POSTGRES_DSN})")
            if require_budgets and not self.pool_size_explicit:
                raise ConfigError(
                    f"a non-local deployment must state its host connection budget: set {ENV_DB_POOL_SIZE} "
                    f"(the local default is {DEFAULT_DB_POOL_SIZE})"
                )
        if a == "host" and self.legacy_replication:
            raise ConfigError(
                f"{ENV_STORAGE_AUTHORITY}=host makes the record store authoritative; "
                "it cannot be combined with the legacy "
                f"aggregate replication ({ENV_AGGREGATE_URL}) in one deployment — unset one of them"
            )
        if a == "instance" and role == "host":
            raise ConfigError(
                f"a host process is the storage authority; {ENV_STORAGE_AUTHORITY}=instance is the legacy mode"
            )
        if self.is_file and host_replicas is not None and host_replicas > self.max_owners:  # type: ignore[operator]
            raise ConfigError(
                f"{ENV_DB_BACKEND}={b} admits one host owner; the deployment runs {host_replicas} host replicas — "
                "use postgres for more than one host"
            )
        if self.is_file:
            assert self.path is not None
            engine = sniff_file_engine(self.path)
            if engine not in (None, "empty", b):
                if engine == "unknown":
                    raise ConfigError(f"{self.path} exists and is not a {b} database; refusing to overwrite it")
                raise ConfigError(
                    f"{self.path} is an existing {engine} file offered to the {b} backend; "
                    "ragbits never converts a store "
                    "in place — import it with the migration tooling into a new file, and point the backend at that"
                )
        return self

    def describe(self) -> dict[str, object]:
        """What ``/health`` may say about storage: the engine and the authority, never a path or a DSN."""
        return {"backend": self.backend, "authority": self.authority}


def storage_config(
    *, path: str | Path | None = None, role: str | None = None, require_budgets: bool | None = None
) -> StorageConfig:
    """The validated ``[storage]`` table of this process: ``.env`` loaded, environment read,
    :meth:`StorageConfig.validate` applied. ``require_budgets`` defaults to "this is not a
    laptop" (:func:`base_url_is_local`), so a deployment must state its connection budget and a
    developer need not."""
    load_env()
    if require_budgets is None:
        require_budgets = not base_url_is_local()
    return StorageConfig.from_env(os.environ, path=path).validate(role=role, require_budgets=require_budgets)


@dataclass(frozen=True)
class ExecutionPolicy:
    """How one agent definition's turns are placed: the ``[execution]`` table.

    ``mode`` is the isolation unit — ``pooled`` (a shared long-lived pool, the default),
    ``conversation`` (one runtime per project, tenant and conversation) or ``user`` (one per
    project, tenant and authenticated user). ``idle_timeout_s`` is how long a dedicated runtime
    may sit with no turn running before it is drained; it starts when the last turn finishes and
    never while one runs. ``pool_size`` is the pool's width and is meaningful only for ``pooled``.
    ``max_runtimes`` and ``max_active_turns`` are the deployment's budgets — runtimes per
    revision, concurrent turns per runtime — and a non-local deployment must state both.
    """

    mode: ExecutionMode = DEFAULT_EXECUTION_MODE
    idle_timeout_s: int = DEFAULT_IDLE_TIMEOUT_S
    pool_size: int = DEFAULT_POOL_SIZE
    max_runtimes: int | None = None
    max_active_turns: int | None = None

    @property
    def is_dedicated(self) -> bool:
        return self.mode in DEDICATED_MODES

    @property
    def requires_authenticated_principal(self) -> bool:
        """``user`` mode keys a runtime by the authenticated user, so it needs one: the no-auth
        development principal is one shared ``dev`` and a cookie is never an identity."""
        return self.mode == "user"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ExecutionPolicy:
        env = os.environ if env is None else env
        mode = env.get(ENV_EXECUTION_MODE, "").strip().lower() or DEFAULT_EXECUTION_MODE
        if mode not in EXECUTION_MODES:
            raise UnsupportedExecutionMode(
                f"{ENV_EXECUTION_MODE}={mode!r} is not an execution mode; expected one of {', '.join(EXECUTION_MODES)}"
            )
        idle = _positive_int(env, ENV_EXECUTION_IDLE_TIMEOUT_S, DEFAULT_IDLE_TIMEOUT_S)
        pool = _positive_int(env, ENV_EXECUTION_POOL_SIZE, DEFAULT_POOL_SIZE)
        assert idle is not None and pool is not None
        return cls(
            mode=mode,  # type: ignore[arg-type]
            idle_timeout_s=idle,
            pool_size=pool,
            max_runtimes=_positive_int(env, ENV_EXECUTION_MAX_RUNTIMES, None),
            max_active_turns=_positive_int(env, ENV_EXECUTION_MAX_ACTIVE_TURNS, None),
        )

    def merge(self, overrides: Mapping[str, object] | ExecutionPolicy | None) -> ExecutionPolicy:
        """This policy with an agent definition's overrides applied — the per-agent ``[execution]``
        over the deployment's. Unknown keys are refused so a misspelt budget cannot vanish."""
        if overrides is None:
            return self
        if isinstance(overrides, ExecutionPolicy):
            return overrides
        unknown = sorted(set(overrides) - {"mode", "idle_timeout_s", "pool_size", "max_runtimes", "max_active_turns"})
        if unknown:
            raise ConfigError(f"unknown execution policy field(s): {', '.join(unknown)}")
        return replace(self, **overrides)  # type: ignore[arg-type]

    def validate(
        self,
        *,
        supported_modes: Iterable[str] | None = None,
        authenticated_principal: bool | None = None,
        require_budgets: bool = False,
    ) -> ExecutionPolicy:
        """Refuse a policy that cannot be honoured, and return ``self`` so a call chains.

        ``supported_modes`` is what the active provider advertises (``capabilities.modes``);
        ``authenticated_principal`` whether the identity provider yields a stable authenticated
        principal (``False`` for the no-auth development provider); ``require_budgets`` whether
        ``max_runtimes`` and ``max_active_turns`` must be stated.
        """
        if self.mode not in EXECUTION_MODES:
            raise UnsupportedExecutionMode(
                f"{self.mode!r} is not an execution mode; expected one of {', '.join(EXECUTION_MODES)}"
            )
        if supported_modes is not None and self.mode not in set(supported_modes):
            raise UnsupportedExecutionMode(
                f"execution mode {self.mode!r} is not supported by the active execution provider "
                f"(it advertises {sorted(set(supported_modes))}); a provider must reject a mode it cannot honour"
            )
        for name, value in (("idle_timeout_s", self.idle_timeout_s), ("pool_size", self.pool_size)):
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ConfigError(f"execution policy {name} must be an integer of at least 1, got {value!r}")
        for name, value in (("max_runtimes", self.max_runtimes), ("max_active_turns", self.max_active_turns)):
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
                raise ConfigError(f"execution policy {name} must be an integer of at least 1 or unset, got {value!r}")
        if self.is_dedicated and self.pool_size != DEFAULT_POOL_SIZE:
            raise ConfigError(f"pool_size applies to pooled execution only; mode is {self.mode!r}")
        if self.requires_authenticated_principal and authenticated_principal is False:
            raise ConfigError(
                "execution mode 'user' keys a runtime by the authenticated user and requires an identity provider that "
                "yields a stable authenticated principal; the no-auth development provider does not"
            )
        if require_budgets and (self.max_runtimes is None or self.max_active_turns is None):
            raise ConfigError(
                "a non-local deployment must state its execution budgets: set "
                f"{ENV_EXECUTION_MAX_RUNTIMES} and {ENV_EXECUTION_MAX_ACTIVE_TURNS} "
                "(or the agent's max_runtimes / max_active_turns)"
            )
        return self

    def as_spec(self) -> dict[str, object]:
        """The ``execution`` object of a provider contract version 3 revision."""
        spec: dict[str, object] = {"mode": self.mode, "idle_timeout_s": self.idle_timeout_s}
        if self.mode == "pooled":
            spec["pool_size"] = self.pool_size
        if self.max_runtimes is not None:
            spec["max_runtimes"] = self.max_runtimes
        if self.max_active_turns is not None:
            spec["max_active_turns"] = self.max_active_turns
        return spec


def execution_policy(
    overrides: Mapping[str, object] | ExecutionPolicy | None = None,
    *,
    supported_modes: Iterable[str] | None = None,
    authenticated_principal: bool | None = None,
    require_budgets: bool | None = None,
) -> ExecutionPolicy:
    """The validated execution policy for one agent definition: the deployment's ``[execution]``
    from the environment, the agent's ``overrides`` over it, then :meth:`ExecutionPolicy.validate`.
    ``require_budgets`` defaults to "this is not a laptop" (:func:`base_url_is_local`)."""
    load_env()
    if require_budgets is None:
        require_budgets = not base_url_is_local()
    return (
        ExecutionPolicy.from_env(os.environ)
        .merge(overrides)
        .validate(
            supported_modes=supported_modes,
            authenticated_principal=authenticated_principal,
            require_budgets=require_budgets,
        )
    )


def pydantic_ai_model() -> str:
    """The ``<provider>:<model>`` a Pydantic AI agent built by ragbits itself runs on — the demo agent,
    and an extension's own model call (an annotation classifier) when the app names none."""
    load_env()
    return os.getenv("PYDANTIC_AI_MODEL", "openai:gpt-4o-mini")
