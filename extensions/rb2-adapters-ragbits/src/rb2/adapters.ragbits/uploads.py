"""Uploaded files → ragbits v1 message content.

An upload rides native AG-UI multimodal content on the trailing user message (ADR 0011,
ADR 0005); ``rb2.core.artifacts.attachment_parts`` is the shared seam that pulls those parts
off the run input, and every adapter renders them into whatever its SDK reads.

v1's shape is the OpenAI one — ``{"type": "image_url", "image_url": {"url": ...}}`` parts inside a
message's ``content`` list, which ``BasePrompt.add_user_message`` documents and LiteLLM forwards.

**Why the parts become their own message.** ``Agent.run_streaming(input)`` takes a ``str`` and
nothing else: ``_get_prompt_with_history`` raises ``AgentInvalidPromptInputError`` for a list, so
attachments cannot ride the turn's input the way they do on Claude and OpenAI. They are appended to
the agent's *history* instead, as a user message of their own, immediately before the turn's text
input — two consecutive user messages reading "here are the files", then "here's my question".
Providers accept that ordering, and it keeps the text on the path v1 actually supports.

**The other delivery.** An interface mounted with ``attachments_in_context=True`` reads its files
off ``ChatContext.attachments`` — the list v1's own browser put there, ``{"filename", "mime_type",
"base64"}`` per file (:func:`context_attachments`, ADR 0101) — and gets no synthesized history
message before the turn: it renders a document as a document itself. After the turn the accepted
files are retained in memory as provider-native parts (:func:`context_attachments_message`), so a
later turn still sees them, exactly once.
"""

from __future__ import annotations

import logging
from pathlib import PurePosixPath
from typing import Any

from ag_ui.core import RunAgentInput
from rb2.core.artifacts import attachment_parts, reject_attachments, replayed_attachment_parts

logger = logging.getLogger("serve")

#: AG-UI part types v1 can express. Audio and video have no OpenAI-shaped content part, so they are
#: dropped with a warning rather than smuggled through as something they are not.
_SUPPORTED = ("image", "document")

#: C0, C1 and DEL — stripped from a client-supplied filename. A NUL is the dangerous one (it
#: truncates in C-level file APIs), but none of these belong in a name a handler will write.
_CONTROL_CHARS = dict.fromkeys([*range(0x20), 0x7F, *range(0x80, 0xA0)])
#: The ext4/NTFS single-component limit, which is counted in **bytes**, not characters — 255
#: characters of CJK or emoji is 765–1020 bytes and still fails at the handler that writes it.
_MAX_FILENAME_BYTES = 255


def _capped(name: str) -> str:
    """``name`` truncated to :data:`_MAX_FILENAME_BYTES`, never mid-codepoint.

    ``errors="ignore"`` drops the partial sequence a byte-slice can leave at the end rather than
    raising or substituting a replacement character — the name is already being reduced, and a
    trailing ``\\ufffd`` is not an improvement.
    """
    encoded = name.encode("utf-8")
    if len(encoded) <= _MAX_FILENAME_BYTES:
        return name
    return encoded[:_MAX_FILENAME_BYTES].decode("utf-8", errors="ignore")


def _url_of(source: Any) -> str:
    """The ``url`` an OpenAI-shaped content part wants: a real URL, or a ``data:`` URI."""
    if source.type == "url":
        return source.value
    value = source.value
    mime = source.mime_type or "application/octet-stream"
    return value if value.startswith("data:") else f"data:{mime};base64,{value}"


def _safe_filename(part: Any, index: int) -> str:
    """The attachment's name as something safe to use *as a filename*.

    A v1 ``upload_handler`` receives a FastAPI ``UploadFile`` and treats ``filename`` as a real
    filename — a path to write, an index key. On v1 that name arrived through Starlette's multipart
    parser; here ragbits builds the ``UploadFile`` itself out of run input, so the name is whatever
    the client put in the part's ``metadata`` and reaches the handler untouched unless it is
    reduced here. ``"../../../etc/cron.d/x"`` is a name a client can send.

    Reduced rather than rejected: that matches how the rest of this module treats malformed input
    (skip-or-repair with a log line), and a genuinely abusive attachment is already refused on the
    request path by ``rb2.core.artifacts.reject_attachments`` before any adapter sees it. Three
    reductions, in order:

    * **control characters removed.** ``"report\\x00.pdf"`` is a name a client can send, and a NUL
      truncates in the C-level file APIs an ``upload_handler`` eventually reaches — so the handler
      would create ``report`` while every log line says ``report\\x00.pdf``.
    * **backslashes folded to ``/`` before the path parse.** A POSIX parse leaves
      ``C:\\win\\x.pdf`` intact as one segment that still carries separators.
    * **last path segment only, capped at 255 bytes** — the ext4/NTFS filename limit, and a
      10 000-character name is the same class of input as a traversal. Then stripped of surrounding
      whitespace, which the cap itself can expose: a name whose 255-byte boundary lands on a space
      would otherwise end in one, and ``"   "`` was a legal name all along.
    """
    metadata = getattr(part, "metadata", None)
    raw = metadata.get("name") if isinstance(metadata, dict) else None
    if raw:
        cleaned = str(raw).translate(_CONTROL_CHARS).replace("\\", "/")
        # `.` and `..` survive a `.name` parse and are not names — fall through to the positional one.
        if (candidate := _capped(PurePosixPath(cleaned).name).strip()) not in ("", ".", ".."):
            if candidate != str(raw):
                logger.warning("attachment name %r is not a bare filename — using %r", raw, candidate)
            return candidate
        logger.warning("ignoring unusable attachment name %r", raw)
    return f"upload-{index}"


def _resumed_attachment_parts(run_input: RunAgentInput) -> list[Any]:
    """The attachments on the **last user message** of a replay, not just the trailing one.

    ``artifacts.attachment_parts`` reads ``messages[-1]`` alone, which is right for a fresh turn and
    wrong for a confirmation resume: the interrupted turn ends with v1's assistant summary, and the
    client replays the whole conversation, so the trailing entry is that assistant message. The
    attachment then reached neither the run (nothing at the tail) nor the history (``_discard_memory``
    dropped the interrupted turn's memory), and the approved rerun answered about a file it could no
    longer see.

    This is the same walk ``confirmations.unanswered_user_text`` already does for the question text —
    the two halves of one message had been travelling by different rules.

    Deliberately **not** a widening of ``attachment_parts`` itself: that function also feeds
    ``reject_attachments`` on the request path, which must judge only the turn's *new* input. Teaching
    it to look back would re-examine — and re-reject — replayed history on every single turn.
    """
    parts = replayed_attachment_parts(run_input)
    # The request gate judges this same message, with the application's limits, before the run
    # starts (`runtime.run_turn`). This is the backstop for a host that reached the adapter another
    # way, with core's caps: refused parts are dropped with a log line (repair-or-drop, like the
    # rest of this module) — the turn is already streaming, so there is no 4xx left to send.
    if parts and (refusal := reject_attachments(parts)) is not None:
        logger.warning("dropping resumed attachments: %s (%s)", *refusal)
        return []
    return parts


def _bare_base64(value: str) -> str:
    """A data source's payload as bare base64 — what v1's browser sent — with any ``data:`` URI
    wrapper removed."""
    if value.startswith("data:") and ";base64," in value:
        return value.split(";base64,", 1)[1]
    return value


def content_parts(run_input: RunAgentInput, *, resuming: bool = False) -> list[dict[str, Any]]:
    """The turn's uploads as v1 content parts — empty when the run carries none.

    ``resuming`` switches to the backward walk a confirmation resume needs; see
    :func:`_resumed_attachment_parts` for why the tail is the wrong place to look there.
    """
    parts: list[dict[str, Any]] = []
    source_parts = _resumed_attachment_parts(run_input) if resuming else attachment_parts(run_input)
    for part in source_parts:
        if part.type not in _SUPPORTED:
            logger.warning("dropping unsupported ragbits input part of type %r", part.type)
            continue
        # Both image and document ride `image_url`: it is the only binary content part the
        # OpenAI-shaped schema (and therefore LiteLLM) defines, and vision models read PDFs
        # through it. A document the provider cannot decode fails at the provider, visibly —
        # better than being silently dropped here.
        parts.append({"type": "image_url", "image_url": {"url": _url_of(part.source)}})
    return parts


def attachments_message(run_input: RunAgentInput, *, resuming: bool = False) -> dict[str, Any] | None:
    """The turn's uploads as one v1 user message, or ``None`` when there are none."""
    parts = content_parts(run_input, resuming=resuming)
    return {"role": "user", "content": parts} if parts else None


def upload_files(run_input: RunAgentInput, *, resuming: bool = False) -> list[Any]:
    """The turn's uploads as FastAPI ``UploadFile``s — what a v1 ``upload_handler`` expects.

    v1 receives uploads on their own multipart endpoint; ragbits carries them inline on the run, so
    one is synthesized per attachment. A ``url``-sourced part has no bytes to hand over and is
    skipped: the handler's whole purpose is to read content it can index. ``resuming`` selects the
    backward walk a confirmation resume needs (:func:`_resumed_attachment_parts`): the rerun answers
    about that file, so the handler has to see it too.

    A data source that is not base64 **refuses the turn**. The request gate
    (``rb2.core.artifacts.reject_attachments``) already refuses one before the run; this is the
    adapter's backstop for input that reached it another way, because skipping the file here while
    :func:`content_parts` still forwarded its raw text to the model was exactly the hole.

    Imported lazily — this is the only part of the module that needs FastAPI, and the agent-level
    path (which does not) imports the rest.
    """
    import base64
    import binascii
    from io import BytesIO

    from fastapi import UploadFile
    from starlette.datastructures import Headers

    files: list[Any] = []
    source_parts = _resumed_attachment_parts(run_input) if resuming else attachment_parts(run_input)
    for index, part in enumerate(source_parts):
        source = part.source
        if source.type != "data":
            logger.debug("skipping url-sourced %r attachment: upload_handler needs bytes", part.type)
            continue
        try:
            data = base64.b64decode(_bare_base64(source.value), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("An attachment could not be decoded; re-attach the file and try again.") from exc
        mime = source.mime_type or "application/octet-stream"
        files.append(
            UploadFile(
                file=BytesIO(data),
                size=len(data),
                filename=_safe_filename(part, index),
                headers=Headers({"content-type": mime}),
            )
        )
    return files


def context_attachments(run_input: RunAgentInput, *, resuming: bool = False) -> list[dict[str, str]]:
    """The turn's uploads in the shape v1's browser put on ``ChatContext.attachments`` (ADR 0101).

    One ``{"filename", "mime_type", "base64"}`` entry per part, in order, for an interface mounted
    with ``attachments_in_context=True``. ``resuming`` selects the newest replayed user message
    instead of the tail — the same walk :func:`_resumed_attachment_parts` takes — because on a
    confirmation resume the trailing message is v1's assistant summary.

    Everything here **refuses the turn** rather than dropping: such an interface wants validated
    bytes for every file it is told about. The request gate's verdict is re-applied as a backstop
    (the gate itself judges a resume's replayed message with the application's limits), a ``url``
    source has no bytes to hand over and v1 never took a link in place of a file, and a part type
    v1 cannot express (audio, video) has no v1 shape to fall back to.
    """
    parts = replayed_attachment_parts(run_input) if resuming else attachment_parts(run_input)
    if (refusal := reject_attachments(parts)) is not None:
        raise ValueError(refusal[0])
    entries: list[dict[str, str]] = []
    for index, part in enumerate(parts):
        if part.type not in _SUPPORTED:
            raise ValueError("This attachment type is not supported. Upload an image or document file.")
        if part.source.type != "data":
            raise ValueError("A linked file is not supported here. Upload the file itself.")
        entries.append(
            {
                "filename": _safe_filename(part, index),
                "mime_type": part.source.mime_type or "application/octet-stream",
                "base64": _bare_base64(part.source.value),
            }
        )
    return entries


def context_attachments_message(attachments: list[dict[str, str]]) -> dict[str, Any] | None:
    """The accepted context files as one v1 user message, for the memory journal (ADR 0101).

    Written after the turn, not fed to it: the interface already had the files on the context.
    Images ride ``image_url``, everything else ``file`` — the provider-native shapes — so a later
    turn's model sees the file the way a document should be seen, once.
    """
    parts = []
    for attachment in attachments:
        mime = attachment["mime_type"]
        url = f"data:{mime};base64,{attachment['base64']}"
        if mime.startswith("image/"):
            parts.append({"type": "image_url", "image_url": {"url": url}})
        else:
            parts.append({"type": "file", "file": {"file_data": url}})
    return {"role": "user", "content": parts} if parts else None
