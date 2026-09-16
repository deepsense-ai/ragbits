"""The versioned wire contracts under ``contract/`` as the Python side sees them.

Two contracts, two integers, and the rule both documents state: **the integer is the version;
paths and file names are names.** ``contract/execution-provider/v3.md`` describes version 3 and
``contract/agent-image/v2.md`` version 2; a provider or an image reports the integer, and a
mismatch is refused here, at boot, in the wording each contract's ``versions.json`` pins — never
inferred from a URL prefix or a directory listing.

Three things live here:

* the version constants and the checks that turn a mismatch into a clear error
  (:func:`check_provider_version`, :func:`check_image_version`);
* the role vocabulary of the agent-image contract — ``host``, ``agent``, ``standalone`` — and the
  environment rule that an ``agent`` never holds a database credential
  (:func:`agent_env_violations`, :func:`check_role_environment`);
* fixture access for tests and conformance tooling (:func:`contract_root`, :func:`fixture_dir`,
  :func:`versions`), which resolves a version integer to the directory that documents it and
  refuses one this build does not know.

The lists are embedded as constants rather than read from the fixtures at import time, because a
built wheel need not carry ``contract/``; ``tests/test_provider_contract.py`` and
``tests/test_agent_image_contract.py`` assert the constants equal the fixtures, so neither can
drift from the other in silence.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

# --- versions -------------------------------------------------------------------------------------

#: ``contract/execution-provider/v3.md``. A provider must report this integer, or list it in
#: ``contract_versions``, or the launcher does not boot.
EXECUTION_PROVIDER_VERSION = 3
#: ``contract/agent-image/v2.md``. An image reports this on ``/health`` and on registration.
AGENT_IMAGE_VERSION = 2
#: An image that reports no ``contract_version`` is a version 1 image: it predates the field.
LEGACY_AGENT_IMAGE_VERSION = 1

#: Which fixture directory documents the *current* integer of each contract. The directory name is
#: not the version — version 2 of the provider contract lives in ``v1/`` — which is exactly why the
#: mapping is written down instead of derived.
CURRENT_FIXTURE_DIR = {"execution-provider": "v3", "agent-image": "v2"}

#: The wording of the two errors, as ``versions.json`` pins it. Kept here too so a wheel without
#: the fixtures still fails with the documented sentence.
PROVIDER_MISMATCH = (
    "execution provider at {base_url} speaks contract version {reported}; this launcher speaks version {expected}"
)
PROVIDER_UNSUPPORTED = (
    "execution-provider contract version {version} is not supported by this build (supported: {supported})"
)
IMAGE_MISMATCH = (
    "image at {base_url} reports agent-image contract version {reported}; this {caller} requires version {expected}"
)
IMAGE_UNSUPPORTED = "agent-image contract version {version} is not supported by this build (supported: {supported})"

SUPPORTED_PROVIDER_VERSIONS: frozenset[int] = frozenset({EXECUTION_PROVIDER_VERSION})
SUPPORTED_IMAGE_VERSIONS: frozenset[int] = frozenset({LEGACY_AGENT_IMAGE_VERSION, AGENT_IMAGE_VERSION})


class ContractError(RuntimeError):
    """A contract rule is broken in a way the caller cannot proceed past."""


class ContractVersionMismatch(ContractError):
    """The other side speaks a version this build does not; the message names both integers."""

    def __init__(self, message: str, *, reported: int, expected: int) -> None:
        super().__init__(message)
        self.reported = reported
        self.expected = expected


class UnsupportedContractVersion(ContractError):
    """A version integer this build has no document, fixtures or implementation for."""

    def __init__(self, message: str, *, version: int, supported: frozenset[int]) -> None:
        super().__init__(message)
        self.version = version
        self.supported = supported


def _as_version(value: object, *, what: str) -> int:
    """A version is a non-negative integer and nothing else — not ``"3"``, not ``3.0``, not
    ``"v3"``. A provider that reports its version as its URL prefix is reporting a name."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContractError(f"{what} must be an integer contract version, got {value!r}")
    if value < 1:
        raise ContractError(f"{what} must be a positive contract version, got {value!r}")
    return value


def check_provider_version(reported: object, *, base_url: str, served: Iterable[object] = ()) -> int:
    """Refuse an execution provider that does not speak :data:`EXECUTION_PROVIDER_VERSION`.

    ``reported`` is ``get_info``'s ``contract_version``; ``served`` its ``contract_versions``
    (absent on a version 2 provider). The launcher's version must be one or the other. Returns the
    version the launcher will use — always its own — so a caller can log it.
    """
    current = _as_version(reported, what="contract_version")
    spoken = {current} | {_as_version(v, what="contract_versions[]") for v in served}
    if EXECUTION_PROVIDER_VERSION in spoken:
        return EXECUTION_PROVIDER_VERSION
    raise ContractVersionMismatch(
        PROVIDER_MISMATCH.format(base_url=base_url, reported=current, expected=EXECUTION_PROVIDER_VERSION),
        reported=current,
        expected=EXECUTION_PROVIDER_VERSION,
    )


def check_image_version(
    reported: object, *, base_url: str, caller: str = "ragbits-conform", required: int | None = None
) -> int:
    """Classify an image by the ``contract_version`` it reports on ``/health``.

    ``None`` (the field absent) is a version 1 image and is returned as such — the coexistence
    rule of the staged migration: it is run as a standalone, never as a scoped runtime. A version
    this build does not support raises :class:`UnsupportedContractVersion`. When ``required`` is
    given (a host admitting a runtime, a conformance run for one version) the image must report
    exactly that, or :class:`ContractVersionMismatch` names both integers.
    """
    version = LEGACY_AGENT_IMAGE_VERSION if reported is None else _as_version(reported, what="contract_version")
    if version not in SUPPORTED_IMAGE_VERSIONS:
        raise UnsupportedContractVersion(
            IMAGE_UNSUPPORTED.format(version=version, supported=sorted(SUPPORTED_IMAGE_VERSIONS)),
            version=version,
            supported=SUPPORTED_IMAGE_VERSIONS,
        )
    if required is not None and version != required:
        raise ContractVersionMismatch(
            IMAGE_MISMATCH.format(base_url=base_url, reported=version, caller=caller, expected=required),
            reported=version,
            expected=required,
        )
    return version


# --- roles and their environment ------------------------------------------------------------------

ROLE_HOST = "host"
ROLE_AGENT = "agent"
ROLE_STANDALONE = "standalone"
ROLES: tuple[str, ...] = (ROLE_HOST, ROLE_AGENT, ROLE_STANDALONE)
ROLE_VARIABLE = "RAGBITS_ROLE"

#: ``contract/agent-image/v2/roles-env.json``, ``agent_refuses``: names an agent runtime's
#: environment must never contain. Every one of them is either a database credential, a path to
#: a database, a launcher credential, or the version 1 replication pair.
AGENT_REFUSES: tuple[str, ...] = (
    "RAGBITS_DB_BACKEND",
    "RAGBITS_DB_PATH",
    "RAGBITS_DB_DSN",
    "RAGBITS_DB_POOL_SIZE",
    "RAGBITS_STATE_DIR",
    "RAGBITS_POSTGRES_DSN",
    "RAGBITS_POSTGRES_SCHEMA",
    "RAGBITS_STORAGE_AUTHORITY",
    "DATABASE_URL",
    "PGHOST",
    "PGPASSWORD",
    "PGUSER",
    "PGDATABASE",
    "RAGBITS_ENCRYPTION_KEY",
    "RAGBITS_PROJECT_TOKEN",
    "RAGBITS_LAUNCHER_URL",
    "RAGBITS_LAUNCHER_PUBLIC_KEY",
    "RAGBITS_AGGREGATE_URL",
    "RAGBITS_AGGREGATE_TOKEN",
    "RAGBITS_PROVIDER_CREDENTIAL",
)
#: ``agent_refuses_prefixes``: the families the explicit list cannot enumerate.
AGENT_REFUSES_PREFIXES: tuple[str, ...] = ("RAGBITS_DB_", "RAGBITS_POSTGRES_", "PG")

#: ``agent_only``: what only an agent runtime is given. Present on a host they mean a provider
#: applied the wrong role's identity.
AGENT_ONLY: tuple[str, ...] = (
    "RAGBITS_RUNTIME_ID",
    "RAGBITS_RUNTIME_GENERATION",
    "RAGBITS_RUNTIME_TOKEN",
    "RAGBITS_HOST_URL",
    "RAGBITS_EXECUTION_MODE",
    "RAGBITS_SCOPE_ID",
    "RAGBITS_SCRATCH_DIR",
)

#: The variables an agent runtime must have to be one at all.
AGENT_REQUIRED: tuple[str, ...] = (
    "RAGBITS_RUNTIME_ID",
    "RAGBITS_RUNTIME_GENERATION",
    "RAGBITS_RUNTIME_TOKEN",
    "RAGBITS_HOST_URL",
)


def role_from_env(env: Mapping[str, str] | None = None) -> str:
    """The role ``RAGBITS_ROLE`` selects; absent is ``standalone`` — version 1's one-process
    instance, and the development story. An unknown value is refused, not defaulted: a typo in
    the variable that decides whether this process may open a database is not a warning."""
    raw = (env if env is not None else os.environ).get(ROLE_VARIABLE, "").strip().lower()
    if not raw:
        return ROLE_STANDALONE
    if raw not in ROLES:
        raise ContractError(f"{ROLE_VARIABLE}={raw!r} is not a role; expected one of {', '.join(ROLES)}")
    return raw


def agent_env_violations(env: Mapping[str, str]) -> list[str]:
    """The names in ``env`` an agent runtime must not hold, sorted — empty when it is clean.

    An empty value still counts: ``RAGBITS_POSTGRES_DSN=`` is a variable that was meant to be set,
    and a runtime is not the place to find out whether it was.
    """
    refused = set(AGENT_REFUSES)
    return sorted(name for name in env if name in refused or name.startswith(AGENT_REFUSES_PREFIXES))


def check_role_environment(role: str, env: Mapping[str, str] | None = None) -> None:
    """Refuse to run a role with an environment the contract forbids it.

    An ``agent`` holding any database, launcher or replication variable is the failure every
    filter upstream exists to prevent, and the process is the last filter. A ``host`` or a
    ``standalone`` carrying a runtime's identity was started as the wrong role by its provider.
    """
    env = os.environ if env is None else env
    if role not in ROLES:
        raise ContractError(f"unknown role {role!r}; expected one of {', '.join(ROLES)}")
    if role == ROLE_AGENT:
        violations = agent_env_violations(env)
        if violations:
            raise ContractError(
                "an agent runtime must not hold database or launcher credentials; refusing to start with "
                + ", ".join(violations)
                + " set (contract/agent-image/v2.md, The environment)"
            )
        missing = [name for name in AGENT_REQUIRED if not env.get(name)]
        if missing:
            raise ContractError(
                "an agent runtime needs its identity, host and bootstrap credential from its provider; missing "
                + ", ".join(missing)
            )
        return
    identity = sorted(name for name in AGENT_ONLY if name in env and name != "RAGBITS_EXECUTION_MODE")
    if identity:
        raise ContractError(
            f"a {role} process was handed a runtime's identity ({', '.join(identity)}); "
            "the provider applied the wrong role"
        )


# --- fixtures -------------------------------------------------------------------------------------

ENV_CONTRACT_DIR = "RAGBITS_CONTRACT_DIR"


def contract_root() -> Path:
    """The ``contract/`` directory: ``RAGBITS_CONTRACT_DIR``, else the checkout this package is
    imported from. A built wheel carries no fixtures, and says so rather than guessing."""
    if explicit := os.getenv(ENV_CONTRACT_DIR):
        return Path(explicit)
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "contract"
        if (candidate / "execution-provider").is_dir() and (candidate / "agent-image").is_dir():
            return candidate
    raise ContractError(f"no contract/ directory near {__file__}; set {ENV_CONTRACT_DIR} to point at a checkout's")


@dataclass(frozen=True)
class ContractVersions:
    """One contract's ``versions.json``: the integers and the names, kept apart."""

    contract: str
    current: int
    supported: frozenset[int]
    retired: frozenset[int]
    fixture_dirs: Mapping[int, str]
    documents: Mapping[int, str]
    path_prefixes: Mapping[int, str]
    mismatch_message: str
    unsupported_message: str

    def fixture_dir(self, version: int) -> str:
        if version not in self.fixture_dirs:
            raise UnsupportedContractVersion(
                self.unsupported_message.format(version=version, supported=sorted(self.supported)),
                version=version,
                supported=self.supported,
            )
        return self.fixture_dirs[version]


def versions(contract: str) -> ContractVersions:
    """Read ``versions.json`` from the contract's current fixture directory."""
    if contract not in CURRENT_FIXTURE_DIR:
        raise ContractError(f"unknown contract {contract!r}; expected one of {', '.join(CURRENT_FIXTURE_DIR)}")
    path = contract_root() / contract / CURRENT_FIXTURE_DIR[contract] / "versions.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    history = raw["history"]
    return ContractVersions(
        contract=raw["contract"],
        current=raw["current"],
        supported=frozenset(raw["supported"]),
        retired=frozenset(raw["retired"]),
        fixture_dirs={entry["version"]: entry["fixture_dir"] for entry in history},
        documents={entry["version"]: entry["document"] for entry in history},
        path_prefixes={entry["version"]: entry["path_prefix"] for entry in history if "path_prefix" in entry},
        mismatch_message=raw["mismatch_message"],
        unsupported_message=raw["unsupported_message"],
    )


def fixture_dir(contract: str, version: int) -> Path:
    """The directory holding the fixtures that document ``version`` of ``contract`` — resolved
    through ``versions.json``, so asking for version 2 of the provider contract yields ``v1/``
    and asking for version 4 fails with the documented sentence."""
    return contract_root() / contract / versions(contract).fixture_dir(version)


def load_fixture(contract: str, version: int, name: str) -> object:
    return json.loads((fixture_dir(contract, version) / name).read_text(encoding="utf-8"))
