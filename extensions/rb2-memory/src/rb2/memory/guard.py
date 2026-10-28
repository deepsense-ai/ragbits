from __future__ import annotations

import re
from typing import Final

from rb2.core.redaction import PLACEHOLDER, redact_text

from .model import MemoryWithheld, Withheld, WithheldReason

RAGBITS_PLACEHOLDER_PREFIX: Final = PLACEHOLDER.split("{", 1)[0]
CREDENTIAL_WORD_PATTERN: Final = "credential-word"
_CREDENTIAL_WORDS: Final = re.compile(
    r"\b(?:passwords?|passwd|passcodes?|passphrases?|pin[ \t-]+(?:codes?|numbers?)|"
    r"(?:api|private|secret|access)[ \t_-]?keys?|credentials)\b",
    re.IGNORECASE,
)
# Upper case only, so the verb "pin" in "I pin important threads" stays.
_PIN: Final = re.compile(r"\bPINs?\b")


def withheld(content: str) -> Withheld | None:
    """Why Ragbits never keeps ``content`` as a memory, or ``None`` (ADR 0192): blank text, a
    credential its screen recognizes (ADR 0057), a text that names a password, PIN or key, or a
    placeholder its screen left in a value's place, which would make the memory say nothing."""
    if not content.strip():
        return Withheld(WithheldReason.BLANK, ())
    _, patterns = redact_text(content)
    if patterns:
        return Withheld(WithheldReason.CREDENTIAL, tuple(patterns))
    if _CREDENTIAL_WORDS.search(content) or _PIN.search(content):
        return Withheld(WithheldReason.CREDENTIAL, (CREDENTIAL_WORD_PATTERN,))
    if RAGBITS_PLACEHOLDER_PREFIX in content:
        return Withheld(WithheldReason.PLACEHOLDER, ())
    return None


def refuse_withheld(content: str) -> None:
    """Raise :class:`MemoryWithheld` for a text Ragbits never keeps: the store's check on every write
    of memory text, whichever path it came by."""
    found = withheld(content)
    if found is not None:
        raise MemoryWithheld(found)
