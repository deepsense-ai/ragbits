"""A dimension declared as data, classified by an LLM — the shape an operator can edit.

:class:`Annotator` takes a ``classify`` *callable*, which is exactly right for an app declaring its
taxonomy in Python and exactly useless for one declared anywhere else: a stored record, a form, an
API payload. This module is the bridge. A :class:`DimensionSpec` says *what* to classify — a closed
label set, a prompt, a model, a phase — and :func:`build_annotator` turns it into the callable the
contract wants, an LLM constrained to the declared labels by its output type.

The whole module is data-in, ``Annotator``-out. It opens no database, reads no configuration and
fetches nothing: :class:`AnnotationsDocument` is handed to it by whoever holds the record.

**Validation is the trust boundary here, not at classification time.** A stored label is only ever a
value from the declared set (ADR 0010), so the set has to be well-formed before anything runs — and
these bounds are re-implemented on both sides of the wire: in the launcher, which is what actually
refuses a bad write, and in the console, which names the field for the operator. Change one, change
all three:

===================  ===========================================================================
``name``             ``^[a-z][a-z0-9_]{0,63}$`` — it becomes an ``ann_<name>`` analytics column
``display_name``     at most 120 characters
``labels``           2 to 64 of them, unique, each ``^[a-z0-9][a-z0-9_-]{0,63}$``
``prompt``           1 to 8000 characters once stripped
``model``            at most 200 characters, or absent for the host's default
``version``          1 to 9 digits — the taxonomy revision, stamped by whoever owns the record
===================  ===========================================================================

**Imports are deliberately lazy.** The ``rb2.annotations`` contract module imports only the
standard library; pydantic is a dependency of the distribution, but pydantic-ai arrives only with
the ``llm`` extra. Validating a document must not require an
LLM client to be installed, and importing this module must not drag one in — so ``pydantic_ai`` is
imported inside :func:`build_annotator` and the model client is built on the first classification,
not at load. That last part is not tidiness: ``Agent("openai:gpt-4o-mini")`` raises when
``OPENAI_API_KEY`` is unset, which is the normal state of a test run and of any instance without a
provider key. Building eagerly would delete every dimension at load with one error in a log;
building lazily makes it the per-turn, per-dimension, best-effort skip the contract already
defines — and a dimension whose key is missing stays visible to whoever configured it.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, create_model, field_validator, model_validator

from . import Annotator, TurnText, ranked_labels, single_label

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = logging.getLogger("rb2.annotations")

#: The default ceiling on one classification. The examples that declare their dimensions in code
#: carry no timeout at all — a developer who writes a slow classifier can see it. A configured
#: dimension is different: nobody who edits a prompt in a console is watching the latency it adds to
#: every turn. The host passes the deployment's value in (``rb2.history.config``); this module
#: reads no environment, so a mistyped variable can never be an import error here.
DEFAULT_CLASSIFY_TIMEOUT_S = 20.0

#: The install that carries an LLM client, named in the one error an operator will actually see.
_LLM_EXTRA = 'pip install "rb2-annotations[llm]"'

_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_LABEL = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_VERSION = re.compile(r"^[0-9]{1,9}$")

MAX_LABELS = 64
MAX_PROMPT_CHARS = 8000
MAX_DIMENSIONS = 64


class DimensionSpec(BaseModel):
    """One dimension, as data: a closed label set and how an LLM is asked to pick from it.

    The fields an operator edits are the ones that change what a label *means*, so five of them
    (``labels``, ``prompt``, ``model``, ``phase``, ``multi_label``, ``input``) are what a record's
    owner watches to decide whether ``version`` must move. ``display_name`` and ``enabled`` are not
    among them: renaming a dimension in a list, or turning it off for a week, changes nothing about
    how to read the rows it already wrote.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    display_name: str = ""
    labels: tuple[str, ...]
    prompt: str
    #: ``None`` means "whatever the host runs by default" — resolved at build, not stored, so a
    #: deployment that changes its default model does not have to rewrite every dimension.
    model: str | None = None
    phase: Literal["before", "after"] = "after"
    #: Whether several labels may apply at once. Single-label dimensions store just ``main``.
    multi_label: bool = False
    #: What the classifier reads: this turn's message, or the conversation so far. A dimension that
    #: judges a shift ("did the user change goal?") needs the conversation; most do not.
    input: Literal["message", "conversation"] = "message"
    #: The taxonomy revision (ADR 0010) — bumped by whoever owns the record whenever the meaning
    #: changes, a rewritten prompt included. Never invented here: a spec arrives already stamped.
    version: str = "1"
    enabled: bool = True

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        if not _NAME.match(value):
            raise ValueError(
                f"dimension name {value!r} must be lower-case letters, digits and underscores, "
                "start with a letter, and be at most 64 characters"
            )
        return value

    @field_validator("display_name")
    @classmethod
    def _valid_display_name(cls, value: str) -> str:
        if len(value) > 120:
            raise ValueError("display name must be at most 120 characters")
        return value

    @field_validator("labels")
    @classmethod
    def _valid_labels(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        # Two is the floor, not one: a dimension whose classifier has no choice to make is a
        # constant, and a constant is cheaper to store than to ask a model for.
        if not 2 <= len(value) <= MAX_LABELS:
            raise ValueError(f"a dimension needs between 2 and {MAX_LABELS} labels, got {len(value)}")
        if len(set(value)) != len(value):
            raise ValueError("labels must be unique")
        for label in value:
            if not _LABEL.match(label):
                raise ValueError(
                    f"label {label!r} must be lower-case letters, digits, underscores and hyphens, "
                    "and be at most 64 characters"
                )
        return value

    @field_validator("prompt")
    @classmethod
    def _valid_prompt(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("a dimension needs a prompt telling the model how to choose")
        if len(stripped) > MAX_PROMPT_CHARS:
            raise ValueError(f"prompt must be at most {MAX_PROMPT_CHARS} characters")
        return stripped

    @field_validator("model")
    @classmethod
    def _valid_model(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or len(value) > 200):
            raise ValueError("model must be a non-empty string of at most 200 characters, or absent")
        return value.strip() if value else None

    @field_validator("version")
    @classmethod
    def _valid_version(cls, value: str) -> str:
        if not _VERSION.match(value):
            raise ValueError(f"version {value!r} must be 1 to 9 digits")
        return value


class AnnotationsDocument(BaseModel):
    """Every configured dimension of one agent, as one revision.

    Whole-document, not per-dimension: the set is what a turn classifies with, so it is also what is
    read, written and version-checked. ``revision`` counts writes to the document — it is the record
    owner's optimistic-concurrency handle and has nothing to do with a dimension's taxonomy
    ``version``. ``updated_at`` / ``updated_by`` are the record owner's stamps: the console reads
    them, an instance does not, but they are on the wire and so they are here.

    The envelope *ignores* a field it does not know, where :class:`DimensionSpec` *forbids* one. The
    asymmetry is deliberate: an unknown field on a dimension may change what a label means, and
    silently dropping it would store rows under a taxonomy the instance never read; an unknown field
    on the envelope is a stamp the record's owner added for someone else, and refusing the whole
    taxonomy over it is the failure that shipped once already. The exact bytes both sides agree on
    are pinned by ``contract/agent-image/v1/annotations-document.example.json``.
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    revision: int = Field(default=0, ge=0)
    updated_at: str = ""
    updated_by: str = ""
    dimensions: tuple[DimensionSpec, ...] = ()

    @model_validator(mode="after")
    def _unique_names(self) -> AnnotationsDocument:
        names = [spec.name for spec in self.dimensions]
        if len(set(names)) != len(names):
            raise ValueError("dimension names must be unique within a document")
        if len(names) > MAX_DIMENSIONS:
            raise ValueError(f"at most {MAX_DIMENSIONS} dimensions per agent, got {len(names)}")
        return self


#: The empty document — what an agent with nothing configured reads.
EMPTY = AnnotationsDocument()


class ClassifierProbe:
    """What one dimension's classifier has been *observed* to do, for an operator to read.

    Health here is observation, never prediction, and the difference is forced by the design: the
    model client is created on the first classification (see the module docstring), so a dimension
    whose API key is missing builds perfectly and fails only when a turn arrives. Reporting "healthy"
    at build time would be a guarantee this module cannot make. So a probe starts at ``idle`` — built
    and loaded, nothing has asked it yet — and only a real call moves it.

    Mutated from inside :func:`build_annotator`'s closure, which is the only place that knows; read
    by the extension's status route. Deliberately not a dataclass of the spec: a probe outlives no
    document, and holding the spec would keep a prompt alive in a structure meant to be reported.

    Both outcomes of a real call move it — :meth:`answered` and :meth:`failed` — because a state that
    only ever moved on success would report "nothing has asked it yet" for a dimension that has been
    asked a hundred times and refused each one.
    """

    __slots__ = ("state", "detail", "last_ok")

    def __init__(self) -> None:
        self.state: str = "idle"
        self.detail: str = ""
        #: ISO-8601 UTC of the last classification the model actually answered, or ``None``.
        self.last_ok: str | None = None

    def unbuildable(self, reason: str) -> None:
        """Its model client could not be created — permanent until the document is re-read."""
        self.state, self.detail = "failing", reason

    def failed(self, reason: str) -> None:
        """A classification was attempted and did not answer: a rate limit, a 5xx, a refusal, a
        timeout. The client was built, so this is the *other* half of "failing" — and by far the
        likelier half for a prompt an operator wrote, which is why it has to move a probe at all.

        Held until one succeeds, since :meth:`answered` is what clears it: a transient reads as
        ``running`` again on the next turn, a permanent one stays visible. ``last_ok`` is untouched
        on purpose — "when did this last work" is the other half of reading a failure.
        """
        self.state, self.detail = "failing", reason

    def skipped(self, reason: str) -> None:
        """The spec could not be turned into an annotator at all, so no turn will use it."""
        self.state, self.detail = "skipped", reason

    def unavailable(self, reason: str) -> None:
        """This instance has no LLM client, so the whole document is inert."""
        self.state, self.detail = "unavailable", reason

    def answered(self) -> None:
        """The model answered. Clears a stale failure: a transient one must not read as permanent."""
        self.state, self.detail = "running", ""
        self.last_ok = _now_iso()


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _reason(exc: BaseException) -> str:
    """One failure, as the line an operator reads in the console.

    The type is always named because some of the ones that land here carry no message at all —
    ``asyncio.TimeoutError`` is the common one — and ``"": ""`` tells nobody what happened.
    """
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


def _output_type(spec: DimensionSpec) -> Any:
    """The type the model must produce: the closed label set, expressed so the client enforces it.

    ``Literal[spec.labels]``, never ``Literal[*spec.labels]`` — the starred form is Python 3.11+
    syntax and this package supports 3.10; subscripting with the tuple is the same type.
    """
    label = Literal[spec.labels]  # ty: ignore[invalid-type-form]
    if not spec.multi_label:
        return label
    # Generic field names, deliberately — unlike a hand-written classifier, whose `main_topic` /
    # `additional_topics` carry the dimension's meaning into the schema the model reads. Here that
    # meaning lives in the operator's prompt, and the field names must not contradict it.
    return create_model(
        f"{spec.name.title().replace('_', '')}Classification",
        main=(label, ...),
        additional=(list[label], Field(default_factory=list)),
    )


def build_annotator(
    spec: DimensionSpec,
    *,
    default_model: str,
    timeout_s: float = DEFAULT_CLASSIFY_TIMEOUT_S,
    probe: ClassifierProbe | None = None,
) -> Annotator:
    """The :class:`Annotator` a spec describes, classified by an LLM over the closed label set.

    The model client is created on the first classification and reused after that (see the module
    docstring on why not at build). Two kinds of failure, treated differently on purpose:

    - **Construction** fails for a reason that will not change until the document does — no API key
      for the provider, an unknown provider prefix. That is logged once, at ERROR, with the reason,
      and the dimension answers "no call" on every turn after, silently. The alternative — letting it
      raise per turn — was a stack trace per dimension per turn as the steady state of any instance
      without a key.
    - **Classification** fails for a reason that may not recur — a refusal, a malformed reply, a
      timeout, a 5xx. That propagates, and ``classify_annotations`` drops the dimension for this
      turn only and logs it, which is right for a transient. It is recorded on the ``probe`` on the
      way past, because "transient" is a guess until it stops happening: the same rate limit on
      every turn is the steady state of a misconfigured project, and nothing else would show it.

    Either way the turn is unaffected: annotation is best-effort by contract, and a configured
    dimension must not be able to break a turn the operator never sees.

    ``probe`` is how either of those becomes visible to anyone who is not reading the log. Optional
    because the contract does not need it — an app declaring its dimensions in code has the code —
    and because a caller that does not pass one gets exactly the previous behaviour.
    """
    from pydantic_ai import Agent  # noqa: PLC0415 — lazy: the `llm` extra, not the contract

    output_type = _output_type(spec)
    agent: Any = None
    unbuildable = False

    def _agent() -> Any | None:
        nonlocal agent, unbuildable
        if unbuildable:
            return None
        if agent is None:
            try:
                agent = Agent(spec.model or default_model, output_type=output_type, instructions=spec.prompt)
            except Exception as exc:
                unbuildable = True
                if probe is not None:
                    probe.unbuildable(_reason(exc))
                logger.error(
                    "dimension %r (version %s) cannot classify — its model client could not be created: %s. "
                    "It stays configured and answers nothing until this is fixed and the document is re-read",
                    spec.name,
                    spec.version,
                    exc,
                )
                return None
        return agent

    async def classify(turn: TurnText) -> str | list[str] | None:
        text = (turn.conversation if spec.input == "conversation" else turn.user_text) or turn.user_text or ""
        text = text.strip()
        if not text:
            return None  # nothing to classify is "no call", not a label
        model = _agent()
        if model is None:
            return None  # already reported once; a per-turn repeat would tell nobody anything new
        try:
            result = await asyncio.wait_for(model.run(text), timeout_s)
        except Exception as exc:
            # Recorded, then re-raised unchanged: `classify_annotations` still drops this dimension
            # for this turn alone and logs it, which is the right handling for a transient. What the
            # probe adds is that a dimension failing on *every* turn stops reading as `idle` — "not
            # used yet" — which is the opposite of what an operator needs to see. `CancelledError` is
            # a BaseException and so is never caught here: a client disconnect is not a fact about
            # the classifier.
            if probe is not None:
                probe.failed(_reason(exc))
            raise
        # Answered, so the client works — recorded before the output is shaped, since a render
        # problem below is this module's bug and not a fact about the deployment.
        if probe is not None:
            probe.answered()
        if not spec.multi_label:
            return cast(str, result.output)
        output = result.output
        return [output.main, *output.additional]

    return Annotator(
        labels=spec.labels,
        classify=cast("Callable[[TurnText], str | list[str] | None | Awaitable[str | list[str] | None]]", classify),
        render=ranked_labels if spec.multi_label else single_label,
        version=spec.version,
        phase=spec.phase,
    )


def build_all(
    document: AnnotationsDocument,
    *,
    default_model: str,
    timeout_s: float = DEFAULT_CLASSIFY_TIMEOUT_S,
    probes: dict[str, ClassifierProbe] | None = None,
) -> dict[str, Annotator]:
    """Every enabled dimension of ``document``, built. One that cannot be built is logged and left
    out — a single broken spec must not cost an agent the rest of its taxonomy.

    ``probes``, when given, is filled with one :class:`ClassifierProbe` per **enabled** dimension,
    including the ones that do not make it into the returned mapping. That asymmetry is the point:
    a spec that could not be built vanishes from the result entirely, and a caller comparing the
    document against the result can see *that* a dimension is missing but never *why*. A disabled
    dimension gets no probe — it was not asked to run, so it has no health to report.
    """
    enabled = [spec for spec in document.dimensions if spec.enabled]
    if probes is not None:
        for spec in enabled:
            probes.setdefault(spec.name, ClassifierProbe())
    if not enabled:
        return {}
    try:
        import pydantic_ai  # noqa: F401, PLC0415 — probe once, so a missing client is one line, not one per dimension
    except ImportError:
        logger.error(
            "%d configured dimension(s) cannot classify: this instance has no LLM client (%s). "
            "Nothing else is affected — the turn persists, without their labels",
            len(enabled),
            _LLM_EXTRA,
        )
        if probes is not None:
            for spec in enabled:
                probes[spec.name].unavailable(f"this instance has no LLM client ({_LLM_EXTRA})")
        return {}
    built: dict[str, Annotator] = {}
    for spec in enabled:
        try:
            built[spec.name] = build_annotator(
                spec,
                default_model=default_model,
                timeout_s=timeout_s,
                probe=probes[spec.name] if probes is not None else None,
            )
        except Exception as exc:
            logger.exception("dimension %r (version %s) could not be built and is skipped", spec.name, spec.version)
            if probes is not None:
                probes[spec.name].skipped(f"{type(exc).__name__}: {exc}")
    return built
