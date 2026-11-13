"""Credential detection, and the two places a credential is taken out (ADR 0057).

This module is the *detector* only — a set of high-confidence credential shapes and a walk that
replaces every match with a labelled placeholder. The two callers decide **when**:

* :func:`rb2.core.tools.bind` screens a **tool result** before it reaches the model, so the
  secret never enters the model's context and nothing persisted is ever rewritten;
* :meth:`rb2.core.store.AguiStore.append_events` redacts the **event log** on the write path,
  which is what covers content the model never mediated — what a user pasted into the composer.

The SDK-native memory journal is deliberately not a caller. It is what replays into the model on
every subsequent turn, so rewriting it would change the prompt prefix and invalidate the provider
cache for every turn downstream of the rewrite. See ADR 0057 for why that cost is refused and
ADR 0002 for the two histories the split rests on.

**Credentials are the whole scope.** Every pattern below is a shape that is a secret *by
construction* — a vendor's key prefix, a PEM header, a password inside a DSN, an assignment to a
name that says "secret". Common PII (emails, phone numbers) is not here on purpose: the
false-positive rate is the thing that decides whether a screen can be on by default, and an agent
whose job is to read a contacts list must not see holes in its own tool results.

Scanning is linear in the length of the input. No expression here has a nested quantifier over an
unbounded run, and the one rule that spans a *region* rather than a token — the PEM block — is not
a regular expression at all: :func:`_redact_pem` walks the string once, searching forward for the
closing marker from wherever the opening one landed and never re-reading what it has passed. A
regex could only express that with a quantifier between the two markers, and either spelling of it
is wrong on a payload of unterminated ``BEGIN`` lines: unbounded it costs O(headers x length), and
bounded it turns "this key is bigger than the cap" into "this is not a key" — a silent full leak on
exactly the material that matters most. A tool result reaches both cases whenever the caller does
not control the file it read.
"""

from __future__ import annotations

import dataclasses
import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any

from .metrics import MetricsRegistry

SCREENING_METRICS = MetricsRegistry()
SCREENING_CHECKS = SCREENING_METRICS.counter(
    "ragbits_screening_checks_total",
    "Credential screening by policy and boundary",
    labels={"policy": ("fail_closed", "fail_open"), "boundary": ("tool", "history")},
)
SCREENING_FAILURES = SCREENING_METRICS.counter(
    "ragbits_screening_failures_total",
    "Credential detector failures",
    labels={"policy": ("fail_closed", "fail_open"), "boundary": ("tool", "history")},
)

logger = logging.getLogger(__name__)

#: What replaces a match. The pattern's name rides along on purpose: the model has to know a value
#: was *withheld* — so it can ask the user, or reach the same goal another way — rather than
#: reasoning over a hole it cannot see. A placeholder matches no pattern below, so redacting an
#: already-redacted value is a no-op and the two screens can safely both run over one string.
PLACEHOLDER = "[redacted:{name}]"

# Assignment-shaped secrets: `AWS_SECRET_ACCESS_KEY=hunter2`, `api_key: "hunter2"`. Only the value
# is replaced — the key is left standing, because "there was a token here" is exactly the fact the
# model (and a human reading the log) needs to keep.
_ASSIGNMENT_KEY = r"[A-Za-z0-9_.-]{0,128}(?:SECRET|TOKEN|PASSWORD|PASSWD|API[_-]?KEY|ACCESS[_-]?KEY|PRIVATE[_-]?KEY)"

#: Ceiling on any single value-shaped run a pattern will match. Every rule below needs one, because
#: an unbounded run means there is no longest match, and without a longest match :func:`_safe_cut`
#: has no overlap width to work with — chunking would then be a heuristic rather than a guarantee.
#:
#: Set roughly sixteen times the largest of the real formats (a GitHub PAT tops out at 255
#: characters, a Slack or Stripe key well below that), so for a vendor rule "longer than this" means
#: "not that credential" rather than "too big to see" — which is the failure the PEM cap used to
#: have. The two open-ended rules, `credential-assignment` and `http-authorization`, take an
#: arbitrary value and so cannot claim that: over the ceiling they match the first
#: :data:`_MAX_VALUE` characters and redact those, leaving the tail. A truncated placeholder is a
#: worse answer than a whole one and a far better one than a whole secret.
_MAX_VALUE = 4096

# A placeholder this module already inserted is not a secret, and the two value-shaped patterns
# below would happily eat one: `[redacted:anthropic-key]` is 24 non-space characters, so
# `CLAUDE_SECRET=[redacted:anthropic-key]` matches the assignment rule on a second pass and
# degrades to `[redacted:credential-assignment]`. That costs idempotency *and* the more specific
# label — the model is told less about what it is missing than it was a moment earlier.
_NOT_A_PLACEHOLDER = r"(?!\[redacted:)"

#: The two ends of a PEM block, matched separately so :func:`_redact_pem` can pair them in one
#: forward pass rather than asking a regex to span the body between them.
_PEM_LABEL = r"-----{end}(?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY(?: BLOCK)?-----"
_PEM_BEGIN = re.compile(_PEM_LABEL.format(end="BEGIN "))
_PEM_END = re.compile(_PEM_LABEL.format(end="END "))

#: ``(name, pattern)`` in match order. A pattern either replaces the whole match, or — when it has
#: a group named ``secret`` — only that group, which is what keeps the assignment's key visible.
PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("aws-access-key-id", re.compile(r"\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b")),
    ("github-token", re.compile(rf"\bgh[pousr]_[A-Za-z0-9]{{36,{_MAX_VALUE}}}\b")),
    ("slack-token", re.compile(rf"\bxox[baprse]-[A-Za-z0-9-]{{10,{_MAX_VALUE}}}")),
    ("stripe-key", re.compile(rf"\b[sr]k_(?:live|test)_[A-Za-z0-9]{{16,{_MAX_VALUE}}}\b")),
    ("anthropic-key", re.compile(rf"\bsk-ant-[A-Za-z0-9_-]{{16,{_MAX_VALUE}}}")),
    # After the Anthropic one, whose prefix this would otherwise claim first.
    ("openai-key", re.compile(rf"\bsk-(?:proj-)?[A-Za-z0-9_-]{{20,{_MAX_VALUE}}}")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    # A JWT's header is base64url of `{"alg"...`, which always starts `eyJhbGciOi`. Anchoring on
    # that rather than on a bare `eyJ` is what keeps this off ordinary base64 payloads.
    (
        "jwt",
        re.compile(
            rf"\beyJhbGciOi[A-Za-z0-9_-]{{0,{_MAX_VALUE}}}"
            rf"\.[A-Za-z0-9_-]{{1,{_MAX_VALUE}}}\.[A-Za-z0-9_-]{{0,{_MAX_VALUE}}}"
        ),
    ),
    # A DSN's inline password — the `redact_dsn` case this repo used to carry by hand, generalised.
    # Only the password group is replaced, so the host and database stay readable in a log line.
    (
        "dsn-password",
        re.compile(
            rf"(?P<scheme>\b[a-zA-Z][a-zA-Z0-9+.-]{{0,64}}://[^\s:/@]{{1,256}}:){_NOT_A_PLACEHOLDER}"
            rf"(?P<secret>[^\s/@]{{1,{_MAX_VALUE}}})(?P<at>@)"
        ),
    ),
    # `Authorization: Bearer …` and its `Basic` sibling — the shape almost every HTTP-calling tool
    # echoes back, and a secret by construction: the header name is the declaration. Matched ahead
    # of the assignment rule, which would otherwise stop at `Bearer` and leave the token standing.
    # `AUTHORIZATION` is deliberately *not* in `_ASSIGNMENT_KEY` for that reason — it reaches the
    # field rule below by its own route.
    (
        "http-authorization",
        re.compile(
            rf"(?P<key>\b(?:Proxy-)?Authorization\b[\"']?[ \t]*[=:][ \t]*[\"']?"
            rf"(?:Bearer|Basic|Token|Digest|ApiKey)?[ \t]*)"
            rf"{_NOT_A_PLACEHOLDER}(?P<secret>[^\s\"',;]{{8,{_MAX_VALUE}}})",
            re.IGNORECASE,
        ),
    ),
    (
        "credential-assignment",
        re.compile(
            # The optional quote before the separator is what catches serialized JSON —
            # `{"api_key": "…"}` inside a string, which is how half of the world's tool output
            # arrives. Without it the pattern only ever saw `.env` and YAML shapes.
            # The value's shape depends on whether a quote opened it: a quoted value is delimited
            # by that quote and may hold spaces (`DB_PASSWORD="correct horse battery"`), an
            # unquoted one ends at the first whitespace. One class for both would have to be the
            # narrower one, which is what let a passphrase with a space in it through.
            rf"(?P<key>\b{_ASSIGNMENT_KEY}\b[\"']?[ \t]*[=:][ \t]*)(?P<quote>[\"'])?"
            rf"{_NOT_A_PLACEHOLDER}(?P<secret>(?(quote)[^\"'\n]{{6,{_MAX_VALUE}}}|[^\s\"']{{6,{_MAX_VALUE}}}))",
            re.IGNORECASE,
        ),
    ),
)

#: A *mapping key* that names a credential. Matched in full (never as a substring) so ``api_key``
#: and ``access_token`` qualify while ``token_count`` and ``private_key_path`` do not.
#: ``Authorization`` joins them here and only here — a header carried as a mapping field
#: (``{"headers": {"Authorization": "Bearer …"}}``) has no surrounding text for the pattern above
#: to anchor on, and the key is again the only signal there is.
_SECRET_FIELD_RE = re.compile(rf"(?:{_ASSIGNMENT_KEY}|(?:Proxy-)?AUTHORIZATION)", re.IGNORECASE)

#: Below this, a value named by a secret-ish key is not worth replacing — an empty password or a
#: three-character placeholder is not the leak, and a placeholder in its location reads as one.
_MIN_FIELD_LENGTH = 6

#: Guard rails on :func:`redact_value`'s walk. A tool may return an arbitrarily shaped object and a
#: wire event nests a few levels at most; anything past these is a shape nobody designed, so the
#: walk refuses it to the caller's fail-open branch rather than recursing into a stack overflow.
MAX_DEPTH = 16
MAX_NODES = 50_000

#: Above this much scannable content, :func:`rb2.core.tools.screened` hands the walk to a worker
#: thread instead of running it on the event loop. Scanning costs roughly a quarter-second per
#: megabyte — nothing for the tool results that motivated this feature, and eleven seconds for a
#: 50 MB one. No pathological input is needed to get there, just a big file, and "a file the caller
#: does not control" is the payload class the screen exists to handle.
#:
#: This is half of the answer and useless alone. ``re`` does not release the GIL, so a worker thread
#: running one ``sub`` over a 50 MB string blocks the loop exactly as thoroughly as the loop would
#: have blocked itself. :data:`_CHUNK` is the other half: it keeps each call short enough that the
#: thread yields between them. Together they turn an 11-second freeze into ~30 ms of worst-case
#: stall. The bound is on *blocking*, not on cost — a payload over it is still scanned in full,
#: just not where a stall is everyone's problem — and it is set high enough that the common
#: sub-kilobyte result never pays for the thread hop.
INLINE_SCAN_LIMIT = 64 * 1024


def _object_fields(node: Any) -> list[str] | None:
    """The field names of a *typed* result the walk can descend into, or ``None`` for a true scalar.

    A tool method on an API-backed extension returns exactly this shape — a dataclass or a pydantic
    model, not a dict — and treating it as opaque made the strong intervention silently blind to
    the most idiomatic return type. A dataclass declares its fields; a pydantic v2 model declares
    ``model_fields`` and can be rebuilt without re-validation via ``model_copy``. Anything else
    (a number, a datetime, a genuinely opaque handle) really is handed back as-is.
    """
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        return [field.name for field in dataclasses.fields(node)]
    fields = getattr(type(node), "model_fields", None)
    if isinstance(fields, Mapping) and callable(getattr(node, "model_copy", None)):
        return list(fields)
    return None


def exceeds_inline_limit(value: Any, limit: int = INLINE_SCAN_LIMIT) -> bool:
    """Whether ``value`` holds more scannable text than ``limit`` — without measuring how much more.

    The probe has to be cheaper than the scan it guards, or it is just the same stall wearing a
    different name. It is, by construction: it stops at the first byte past ``limit``, so it reads
    at most ``limit`` bytes however large the payload actually is.

    Traversal is iterative rather than recursive and charges the same node budget the walk does, so
    a cyclic structure ends the probe instead of hanging it. Such a value is reported as *over* the
    limit, which is the useful answer twice over: it is unmeasurable here, and :func:`redact_value`
    is about to refuse it — better that the refusal, and the caller's fail-open logging, happen off
    the event loop too.
    """
    remaining = limit
    nodes = MAX_NODES
    stack: list[Any] = [value]
    while stack:
        nodes -= 1
        if nodes < 0:
            return True
        node = stack.pop()
        match node:
            case str() | bytes() | bytearray():
                remaining -= len(node)
                if remaining < 0:
                    return True
            case Mapping():
                stack.extend(node.values())
            case set() | frozenset():
                stack.extend(node)
            case Sequence():  # `str` and the byte types are Sequences too, matched above.
                stack.extend(node)
            case _:
                names = _object_fields(node)
                if names is not None:
                    stack.extend(getattr(node, name, None) for name in names)
    return False


class RedactionLimitExceeded(RuntimeError):
    """The walked value was deeper or larger than :data:`MAX_DEPTH` / :data:`MAX_NODES`.

    Raised, not swallowed: both call sites already have a fail-open branch that logs loudly and
    keeps the original value, and routing this through it means one place decides what an
    unscannable value costs.
    """


#: How much text one :func:`re.sub` call is given, with :func:`_safe_cut` choosing where each chunk
#: actually ends. A bounded call is the only thing that bounds a stall: ``re`` does not release the
#: GIL, so one
#: ``sub`` over a 10 MB result holds it for a second whatever thread it runs on: offloading moves
#: the stall, chunking is what shortens it. At this size a chunk is tens of milliseconds, which a
#: worker thread can interleave against the event loop.
_CHUNK = 256 * 1024


#: Overlap width for :func:`_safe_cut`: it must exceed the longest match any rule in
#: :data:`PATTERNS` can produce, which is only a finite number because of the :data:`_MAX_VALUE`
#: caps above. The largest is the JWT rule — three capped runs plus two separators plus its
#: ten-character prefix, 12,300 characters. 16 KB leaves room for a rule to grow without anyone
#: having to recompute this, and `test_no_pattern_can_match_longer_than_the_overlap` fails if one
#: outgrows it. Widening the overlap costs proportionally nothing: at a 256 KB chunk it is a 6%
#: read amplification on cut-finding alone, and cut-finding is one 32 KB scan per chunk.
_MAX_MATCH = 16 * 1024

#: Whether the non-settling fallback has already been reported. `_safe_cut` runs once per chunk, so
#: a payload that trips it trips it for every chunk of every tool result that carries the shape —
#: the line that explains a stall would be the line burying it. Once per process, which is the rule
#: the neighbouring off-switch warning in `rb2.config` already follows.
_CUT_FALLBACK_WARNED = False

#: How many times :func:`_safe_cut` will chase a straddling match before giving up and handing the
#: caller one big chunk. Real text settles on the first try; a chain of overlapping matches is
#: adversarial, and chasing it without a bound is how a linear scan becomes quadratic.
_MAX_CUT_ATTEMPTS = 16


def _safe_cut(text: str, cut: int) -> int:
    """The first position at or after ``cut`` that no pattern's match straddles.

    This is what makes chunking a guarantee rather than a heuristic, and it replaces cutting on
    newlines — which was sound only for text that *has* newlines, and left a single-line payload
    (a minified JSON body, the response of any HTTP-calling tool) as one unbounded scan.

    The reasoning it rests on: every non-PEM rule matches at most :data:`_MAX_MATCH` characters, so
    a match beginning before ``cut`` must end before ``cut + _MAX_MATCH``. Looking that far either
    side of ``cut`` therefore sees such a match *whole* — never a truncated one that might have
    continued — and moving ``cut`` past the furthest one leaves nothing spanning it. Patterns are
    read against the original text rather than against each other's output, which over-reports
    rather than under-reports: a cut may end up further along than it strictly had to be, which
    costs nothing and cannot hide a credential.

    Returns ``len(text)`` if the cut will not settle, which asks the caller for a single chunk —
    slower, and still correct. That is the only direction this may fail in, and it puts the long
    stall this chunking exists to prevent back on the table, so it is logged rather than taken
    quietly: an operator seeing a stall needs the line that explains it.

    Every dense shape tried settles in one extension, and there is a reason to expect that — a
    single pattern's matches do not overlap, so once the cut moves to the end of one, the next of
    that same pattern starts at or after it and cannot straddle. That argument is not a proof: after
    the cut moves the window moves with it, and ``finditer`` restarting at a new offset may split
    matches differently than it did before. So the bound stays, and so does the log line.
    """
    for _ in range(_MAX_CUT_ATTEMPTS):
        start = max(0, cut - _MAX_MATCH)
        window = text[start : cut + _MAX_MATCH]
        furthest = cut
        for _name, pattern in PATTERNS:
            for match in pattern.finditer(window):
                if match.start() + start < cut < match.end() + start:
                    furthest = max(furthest, match.end() + start)
        if furthest == cut:
            return cut
        cut = furthest
    global _CUT_FALLBACK_WARNED
    if not _CUT_FALLBACK_WARNED:
        _CUT_FALLBACK_WARNED = True
        logger.warning(
            "Chunk boundary at %d would not settle after %d attempts — scanning the rest of a "
            "%d-character payload in one pass, which may stall this thread. Reported once per process.",
            cut,
            _MAX_CUT_ATTEMPTS,
            len(text),
        )
    return len(text)


def _redact_pem(text: str) -> tuple[str, list[str]]:
    """Every complete PEM private-key block replaced, in a single forward pass.

    Run before the token patterns, because a key body would otherwise be chewed up by the narrower
    ones and left partly readable.

    The pass is what keeps this linear *and* unbounded at once. Each ``BEGIN`` searches forward for
    its ``END`` from where it landed, and the next ``BEGIN`` search resumes past that ``END``, so no
    character is examined more than twice however many headers the payload carries. A ``BEGIN`` with
    no ``END`` after it ends the walk rather than skipping ahead: if no closing marker exists beyond
    that point then no complete block does either, and there is nothing further to find.

    The block a ``BEGIN`` pairs with is the *first* ``END`` after it, so a nested or interleaved
    header is swallowed by the block that opened first — the same reading a non-greedy regex gave.
    """
    hits: list[str] = []
    out: list[str] = []
    pos = 0
    while (begin := _PEM_BEGIN.search(text, pos)) is not None:
        end = _PEM_END.search(text, begin.end())
        if end is None:
            break
        out.append(text[pos : begin.start()])
        out.append(PLACEHOLDER.format(name="private-key"))
        hits.append("private-key")
        pos = end.end()
    if not hits:
        return text, []
    out.append(text[pos:])
    return "".join(out), hits


def redact_text(text: str) -> tuple[str, list[str]]:
    r"""One string scrubbed of every credential shape, plus the names of the patterns that fired.

    The names are for the log line — a caller may say *what kind* of secret it withheld, and must
    never log the value itself.

    A large string is scanned in chunks of :data:`_CHUNK`, cut where :func:`_safe_cut` proves no
    match straddles the boundary — so chunking cannot change what is found, on any input. The PEM
    rule runs first and over the whole string, because it is the one shape with no length bound and
    so the one that ``_safe_cut`` could not reason about.
    """
    text, hits = _redact_pem(text)
    if len(text) <= _CHUNK:
        scrubbed, found = _redact_tokens(text)
        return scrubbed, sorted(set(hits + found))

    out: list[str] = []
    start = 0
    while start < len(text):
        end = _safe_cut(text, start + _CHUNK) if start + _CHUNK < len(text) else len(text)
        scrubbed, found = _redact_tokens(text[start:end])
        out.append(scrubbed)
        hits.extend(found)
        start = end
    return "".join(out), sorted(set(hits))


def _redact_tokens(text: str) -> tuple[str, list[str]]:
    """Every non-PEM pattern applied to one chunk. See :func:`redact_text` for why that is sound."""
    hits: list[str] = []
    for name, pattern in PATTERNS:
        replacement = PLACEHOLDER.format(name=name)

        def _sub(match: re.Match[str], name: str = name, replacement: str = replacement) -> str:
            hits.append(name)
            # A pattern with a `secret` group replaces only that group, keeping the surrounding
            # structure (`API_KEY=`, `postgres://user:`) legible.
            start, end = match.span("secret") if "secret" in match.groupdict() else (-1, -1)
            if start < 0:
                # No `secret` group, or an optional one that did not participate: replace the whole
                # match. Without the `start < 0` arm the negative span would slice the match apart
                # and splice the placeholder into the middle of it.
                return replacement
            return match.group(0)[: start - match.start()] + replacement + match.group(0)[end - match.start() :]

        text = pattern.sub(_sub, text)
    return text, hits


def redact_value(value: Any) -> tuple[Any, list[str]]:
    """A tool result or a wire event, scrubbed structurally: every string within it, nothing else.

    Mappings, sequences and sets are rebuilt; a *typed* result — a dataclass or a pydantic model,
    the idiomatic return of an API-backed tool method — is walked field by field and rebuilt only
    when a field actually hit, so a clean object passes through untouched (and un-copied). A true
    scalar (a number, ``None``, a boolean, a datetime, an opaque handle) is handed back as-is — a
    credential is a string, and rewriting anything else would only risk changing a value the fold
    reads. A typed object whose rebuild fails (an ``init=False`` dataclass field, an exotic model)
    raises out of here into the caller's fail-open branch, which is the loud path, not a silent one.

    **Keys are never rewritten, but they are read.** A mapping key is structure — the browser's
    fold, the blob-ref sweep and every consumer of a wire event address it by name — so a key that
    matches a pattern stays exactly as written. It is still the strongest signal available about
    the value beside it: ``{"api_key": "abcdef123456"}`` is the shape a REST-backed tool actually
    returns, and the value alone carries nothing a pattern could recognise. So a key that *names* a
    credential (``_SECRET_FIELD_RE``) redacts its own string value, and only its own — a nested
    mapping under such a key is walked normally rather than replaced wholesale, because collapsing
    a structure the fold reads would cost more than the leak.

    Raises :class:`RedactionLimitExceeded` when the value is deeper than :data:`MAX_DEPTH` or has
    more than :data:`MAX_NODES` nodes.
    """
    hits: list[str] = []
    budget = [MAX_NODES]

    def spend(depth: int) -> None:
        """Charge one node against the walk's bounds. Every node passes through here, including
        one a key-named redaction short-circuits — otherwise a mapping of a million secret fields
        would be unbounded precisely because every entry was cheap to handle."""
        if depth > MAX_DEPTH:
            raise RedactionLimitExceeded(f"value nests deeper than {MAX_DEPTH} levels")
        budget[0] -= 1
        if budget[0] < 0:
            raise RedactionLimitExceeded(f"value has more than {MAX_NODES} nodes")

    def walk(node: Any, depth: int) -> Any:
        spend(depth)
        match node:
            case str():
                scrubbed, found = redact_text(node)
                hits.extend(found)
                return scrubbed
            case bytes() | bytearray():
                return walk_bytes(node)
            case Mapping():
                return {key: walk_field(key, item, depth + 1) for key, item in node.items()}
            case set() | frozenset():
                rebuilt = {walk(item, depth + 1) for item in node}
                return frozenset(rebuilt) if isinstance(node, frozenset) else rebuilt
            # `str` and the byte types are Sequences too, and each is matched above.
            case Sequence() if not isinstance(node, str | bytes | bytearray):
                rebuilt = [walk(item, depth + 1) for item in node]
                return tuple(rebuilt) if isinstance(node, tuple) else rebuilt
            case _:
                return walk_object(node, depth)

    def walk_object(node: Any, depth: int) -> Any:
        """A dataclass or pydantic model, walked field by field; anything else handed back as-is.

        The field *name* carries the same signal a mapping key does — ``api_key: str`` on a model
        is `{"api_key": ...}` in the other spelling — so each field goes through ``walk_field``.
        Rebuilt only when a field actually hit: ``dataclasses.replace`` re-runs ``__init__`` and
        ``model_copy`` skips validation, and neither risk is worth taking for a clean object.
        """
        names = _object_fields(node)
        if names is None:
            return node
        changed: dict[str, Any] = {}
        for name in names:
            hits_before = len(hits)
            # Default None: a pydantic field left unset has no attribute, and an unset field
            # cannot be hiding a credential.
            scrubbed = walk_field(name, getattr(node, name, None), depth + 1)
            if len(hits) > hits_before:
                changed[name] = scrubbed
        if not changed:
            return node
        if dataclasses.is_dataclass(node):
            return dataclasses.replace(node, **changed)
        return node.model_copy(update=changed)

    def walk_bytes(node: bytes | bytearray) -> bytes | bytearray:
        """Text that happens to be typed as bytes, scanned; anything else handed straight back.

        A tool that opens a file in binary mode returns the issue's `cat .env` case in the other
        obvious spelling, and leaving the byte types out of the walk made that a hole in the
        *primary* screen rather than an edge case.

        Decoded **strictly**: a `UnicodeDecodeError` is the cheap, reliable signal that this is an
        image, an archive or a PDF rather than text, and scanning those would be meaningless work
        on data no pattern can match. The original object is returned untouched when nothing
        matched, so a binary payload is not even copied on its way through.
        """
        try:
            text = node.decode("utf-8")
        except UnicodeDecodeError:
            return node
        scrubbed, found = redact_text(text)
        if not found:
            return node
        hits.extend(found)
        encoded = scrubbed.encode("utf-8")
        return bytearray(encoded) if isinstance(node, bytearray) else encoded

    def walk_field(key: Any, node: Any, depth: int) -> Any:
        """One mapping entry, redacted whole when its *key* is what names the credential."""
        # `bytes` counts: the key rule exists because the *value* carries nothing recognisable, and
        # that is no less true when a REST tool hands the field back undecoded.
        if (
            isinstance(key, str)
            and isinstance(node, str | bytes | bytearray)
            and len(node) >= _MIN_FIELD_LENGTH
            and _SECRET_FIELD_RE.fullmatch(key)
        ):
            spend(depth)
            hits.append("credential-field")
            placeholder = PLACEHOLDER.format(name="credential-field")
            if isinstance(node, str):
                return placeholder
            return bytearray(placeholder.encode()) if isinstance(node, bytearray) else placeholder.encode()
        return walk(node, depth)

    return walk(value, 0), sorted(set(hits))
