"""What the channel says, in the asker's language and under the application's name (ADR 0228).

Every reply the channel writes itself — prompts, buttons, notes under an answer, refusals — is
English text kept as a constant next to the code that uses it. :func:`tr` returns it in the language
of the message being answered, from the application's catalog (``slack(translations=...)``); the
language is told by the application's detector (``slack(language_of=...)``), so the channel speaks
the language the agent answers in. Without either, the channel speaks English. The English text is
the key, as gettext does, so a text the catalog lacks is still said, in English; :func:`messages`
lists every text the channel may say, for an application's test that its catalog covers them.

The language is set once per message or click (:data:`CURRENT_LANGUAGE`) and read wherever the reply
is built, so nothing threads it through by hand. ``{app}`` in a text is the application's name
(``slack(app_name=...)``).
"""

from __future__ import annotations

import ast
import contextvars
import importlib
import pkgutil
from collections.abc import Callable, Mapping
from functools import cache
from pathlib import Path

#: The language the channel speaks when nothing tells it otherwise; its texts are the keys.
DEFAULT_LANGUAGE = "en"
#: The language of the message or click being handled.
CURRENT_LANGUAGE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "ragbits_slack_language", default=DEFAULT_LANGUAGE
)
#: Tells the language of a message (a code such as ``"pl"``).
LanguageOf = Callable[[str], str]
#: The application's translations: a language code to the English text and what to say instead.
Translations = Mapping[str, Mapping[str, str]]
#: The application's name, which ``{app}`` in a text stands for.
APP_NAME: contextvars.ContextVar[str] = contextvars.ContextVar("ragbits_slack_app_name", default="ragbits")
#: The application's translations, set by the channel for each message or click.
TRANSLATIONS: contextvars.ContextVar[Translations] = contextvars.ContextVar("ragbits_slack_translations", default={})
#: The application's language detector, set by the channel; ``None`` speaks :data:`DEFAULT_LANGUAGE`.
DETECT_LANGUAGE: contextvars.ContextVar[LanguageOf | None] = contextvars.ContextVar(
    "ragbits_slack_detect_language", default=None
)


def use_language_of(text: str | None) -> str:
    """Speak the language of ``text`` for the rest of this message or click; returns it."""
    detect = DETECT_LANGUAGE.get()
    language = (detect(text) if detect is not None and text else "") or DEFAULT_LANGUAGE
    CURRENT_LANGUAGE.set(language)
    return language


def use_language(language: str | None) -> None:
    """Speak ``language`` — one a control remembered from the message it was made for."""
    CURRENT_LANGUAGE.set(language or DEFAULT_LANGUAGE)


def tr(text: str, language: str | None = None) -> str:
    """``text`` in the current language, under the application's name."""
    catalog = TRANSLATIONS.get().get(language or CURRENT_LANGUAGE.get()) or {}
    return branded(catalog.get(text, text))


def branded(text: str) -> str:
    """``text`` with ``{app}`` filled in, other placeholders left for the caller."""
    return text.replace("{app}", APP_NAME.get())


#: How an actions block carries the language of the message its controls were made for: a click on
#: one is answered in that language even when nothing of the message is stored any more.
_LANGUAGE_BLOCK = "ragbits-lang-"


def in_language(blocks: list[dict] | None) -> list[dict] | None:
    """``blocks`` with each actions block that has no ``block_id`` naming the current language."""
    if not blocks:
        return blocks
    language = CURRENT_LANGUAGE.get()
    return [
        {**block, "block_id": f"{_LANGUAGE_BLOCK}{language}-{index}"}
        if block.get("type") == "actions" and "block_id" not in block
        else block
        for index, block in enumerate(blocks)
    ]


def language_of_block(block_id: object) -> str | None:
    """The language :func:`in_language` put on a clicked control's block, if it did."""
    if isinstance(block_id, str) and block_id.startswith(_LANGUAGE_BLOCK):
        return block_id[len(_LANGUAGE_BLOCK) :].rsplit("-", 1)[0] or None
    return None


@cache
def messages() -> frozenset[str]:
    """Every text the channel passes to :func:`tr`, as written: a literal or a module constant.

    Read from the package's source the way ``xgettext`` extracts strings, so an application can test
    that its catalog covers what the channel says, and a reworded text fails that test instead of
    falling back to English unnoticed."""
    package = Path(__file__).parent
    found: set[str] = set()
    names = ["__init__", *(module.name for module in pkgutil.iter_modules([str(package)]))]
    for name in names:
        loaded = importlib.import_module(__package__ if name == "__init__" else f"{__package__}.{name}")
        tree = ast.parse((package / f"{name}.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "tr" and node.args:
                found.update(_texts(node.args[0], loaded))
    return frozenset(found)


def _texts(node: ast.expr, module: object) -> list[str]:
    """The text(s) a ``tr`` argument names: a literal, a constant, or either side of a conditional."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.Name) and node.id.isupper() and isinstance(value := getattr(module, node.id, None), str):
        return [value]
    if isinstance(node, ast.IfExp):
        return _texts(node.body, module) + _texts(node.orelse, module)
    return []


__all__ = [
    "APP_NAME",
    "CURRENT_LANGUAGE",
    "DEFAULT_LANGUAGE",
    "LanguageOf",
    "Translations",
    "branded",
    "in_language",
    "language_of_block",
    "messages",
    "tr",
    "use_language",
    "use_language_of",
]
