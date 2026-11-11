"""Themes: how an installed look plugs into both of ragbits's UIs (ADR 0272).

A theme is an extension whose ``theme`` part is a :class:`Theme`. It is declared under its own
entry-point group, :data:`THEME_GROUP`::

    [project.entry-points."rb2.themes"]
    ocean = "ragbits_theme_ocean:extension"

Installing it makes the theme *available*; nothing wears it until an application adds it
(``app.add_theme("ocean")``) and names it — in the web channel's switcher
(``set_themes(["ocean", "ocean-dark", ...])``) or as the console's look
(``app.set_console_theme("ocean")``; by default the console wears the web channel's default theme).

A theme is **data, not code**. It states a small set of semantic roles — accent, ink, page,
surface, line, the three status hues — once per half (light, and optionally dark), plus a face and a
corner radius. ragbits owns the mapping from those roles to each UI's own tokens:

- the chat (``@ragbits/chat``) gets a generated stylesheet, ``GET /api/themes/{id}.css``, setting
  ``--agui-*`` tokens under ``[data-ragbits-theme='{id}']`` on top of the built-in theme it
  ``extends`` (``deepsense``, ``ragbits`` or ``default``), followed by the theme's own optional
  ``stylesheet`` for anything tokens cannot say;
- the admin console gets the same roles as its own tokens (``--accent``, ``--ink``, ``--ground``,
  ...), carried to the launcher in ``/api/console/feature-config``. The console takes tokens only —
  never a stylesheet — so a project cannot restyle, hide or overlay the operator's controls.

A role a palette leaves unset keeps whatever the base look says; derived tokens (an accent's soft
wash, the user bubble, an alert's background) are mixed from the roles that are set, in CSS, so a
theme can be as small as one accent colour.

Every value is checked here, at construction: a colour is a hex, a CSS colour function or a
keyword; a face is a font-family list; a radius is a length. Nothing a theme states can close a
rule, open a URL or inject a declaration.
"""

from __future__ import annotations

import importlib.metadata
import re
from collections.abc import Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from .extension import Extension

#: Entry-point group a theme distribution declares its extension factory under (ADR 0272). A theme
#: is discovered here, never under ``rb2.extensions``: installed is *available*, and nothing wears
#: it until an application adds it with ``app.add_theme("<id>")``.
THEME_GROUP = "rb2.themes"

#: The looks the chat bundle carries as stylesheets of its own. A theme ``extends`` one of them: its
#: tokens are laid over that look's, and that look's component rules (the bubble, the rail) stay.
BUILT_IN_THEMES: tuple[str, ...] = ("deepsense", "ragbits", "default")

#: What a theme name's suffix says about its half: ``ocean`` (light), ``ocean-dark``,
#: ``ocean-system`` (follows the OS) — the chat switcher's naming, which the console reads too.
Scheme = Literal["light", "dark", "system"]

_SCHEME_SUFFIX = re.compile(r"-(dark|system)\Z")

_HEX = r"#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})"
_FUNCTION = r"(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch)\([0-9a-z\s.,%/+-]*\)"
_KEYWORD = r"[a-zA-Z]{3,24}"
_COLOR = re.compile(rf"(?:{_HEX}|{_FUNCTION}|{_KEYWORD})\Z")
_FONT = re.compile(r"[\w\s'\",.-]{1,200}\Z")
_LENGTH = re.compile(r"\d{1,3}(?:\.\d{1,3})?(?:px|rem|em)\Z")


def split_theme_name(name: str) -> tuple[str, Scheme]:
    """``"ocean-dark"`` → ``("ocean", "dark")``; a name without a suffix is the light half."""
    match = _SCHEME_SUFFIX.search(name)
    scheme: Scheme = match.group(1) if match else "light"  # type: ignore[assignment]
    return _SCHEME_SUFFIX.sub("", name), scheme


def _color(role: str, value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _COLOR.match(value.strip()):
        raise ValueError(
            f"theme colour {role}={value!r} is not a CSS colour — use a hex (#1b54ff), a colour "
            "function (rgb(), hsl(), oklch(), ...) or a keyword"
        )
    return value.strip()


@dataclass(frozen=True)
class Palette:
    """One half of a theme — the semantic roles both UIs map to their own tokens.

    Every role is optional: an unset role keeps the base look's value. ``accent`` is the one that
    carries identity; ``page`` is the ground behind everything, ``surface`` a card or panel on it,
    ``sunken`` the recessed fill (the composer, a table's stripe), ``line`` a hairline. ``ink`` is
    body text, ``ink_muted`` secondary copy and ``ink_faint`` metadata. ``accent_contrast`` is the
    text on an accent fill, ``user_bubble`` the fill behind the person's own message (derived from
    the accent when unset)."""

    accent: str | None = None
    accent_contrast: str | None = None
    page: str | None = None
    surface: str | None = None
    sunken: str | None = None
    ink: str | None = None
    ink_muted: str | None = None
    ink_faint: str | None = None
    line: str | None = None
    alert: str | None = None
    success: str | None = None
    warning: str | None = None
    user_bubble: str | None = None

    def __post_init__(self) -> None:
        for f in fields(self):
            object.__setattr__(self, f.name, _color(f.name, getattr(self, f.name)))

    def roles(self) -> dict[str, str]:
        """The roles this palette sets, by name."""
        return {f.name: value for f in fields(self) if (value := getattr(self, f.name)) is not None}


@dataclass(frozen=True)
class Theme:
    """A look for the chat and the admin console — the ``theme`` part of an extension (ADR 0272).

    ``light`` is required; ``dark`` makes ``<id>-dark`` and ``<id>-system`` wearable. ``extends``
    names the built-in look the chat lays the tokens over (its component rules — the bubble, the
    rail, the composer card — come with it). ``font_sans`` / ``font_mono`` are font-family lists
    the page must already be able to load (a theme ships no webfont); ``radius`` is the base corner,
    the small and large ones derived from it. ``stylesheet`` is an optional CSS file served to the
    chat after the generated tokens — for what tokens cannot say; write its selectors under
    ``[data-ragbits-theme='<id>']``. The console never receives it.
    """

    light: Palette
    dark: Palette | None = None
    label: str | None = None
    extends: str = "deepsense"
    font_sans: str | None = None
    font_mono: str | None = None
    radius: str | None = None
    stylesheet: Path | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.light, Palette):
            raise TypeError("Theme(light=...) takes a Palette")
        if self.dark is not None and not isinstance(self.dark, Palette):
            raise TypeError("Theme(dark=...) takes a Palette or None")
        if self.extends not in BUILT_IN_THEMES:
            raise ValueError(f"Theme(extends={self.extends!r}): a theme extends one of {list(BUILT_IN_THEMES)}")
        for name in ("font_sans", "font_mono"):
            value = getattr(self, name)
            if value is not None and not _FONT.match(value):
                raise ValueError(f"Theme({name}={value!r}) is not a font-family list")
        if self.radius is not None and not _LENGTH.match(self.radius):
            raise ValueError(f"Theme(radius={self.radius!r}) is not a length (e.g. '6px', '0.5rem')")
        if self.stylesheet is not None:
            object.__setattr__(self, "stylesheet", Path(self.stylesheet))

    def schemes(self) -> tuple[Scheme, ...]:
        """The halves this theme can be worn in."""
        return ("light", "dark", "system") if self.dark is not None else ("light",)

    def names(self, theme_id: str) -> list[str]:
        """The switcher names this theme answers to: ``ocean`` and, with a dark half,
        ``ocean-dark`` and ``ocean-system``."""
        return [theme_id if scheme == "light" else f"{theme_id}-{scheme}" for scheme in self.schemes()]


# --- the chat: --agui-* tokens under [data-ragbits-theme] ----------------------------------------

_CHAT_ROLES = {
    "accent": ("--agui-accent", "--agui-cat-text"),
    "accent_contrast": ("--agui-accent-contrast",),
    "page": ("--agui-bg",),
    "surface": ("--agui-surface",),
    "sunken": ("--agui-surface-sunken",),
    "ink": ("--agui-ink",),
    "ink_muted": ("--agui-ink-muted",),
    "ink_faint": ("--agui-ink-faint", "--agui-cat-lifecycle"),
    "line": ("--agui-line",),
    "alert": ("--agui-alert",),
    "success": ("--agui-success", "--agui-cat-state"),
    "warning": ("--agui-warning",),
    "user_bubble": ("--agui-user-bubble",),
}


def _chat_tokens(palette: Palette, *, dark: bool) -> dict[str, str]:
    roles = palette.roles()
    tokens = {token: roles[role] for role, names in _CHAT_ROLES.items() if role in roles for token in names}
    if "accent" in roles:
        tokens["--agui-accent-soft"] = (
            f"color-mix(in srgb, var(--agui-accent) {22 if dark else 10}%, var(--agui-surface))"
        )
        tokens.setdefault(
            "--agui-user-bubble", f"color-mix(in srgb, var(--agui-accent) {14 if dark else 8}%, var(--agui-surface))"
        )
    if "alert" in roles:
        tokens["--agui-alert-bg"] = f"color-mix(in srgb, var(--agui-alert) {16 if dark else 8}%, var(--agui-surface))"
    return tokens


def _theme_tokens(theme: Theme) -> dict[str, str]:
    tokens: dict[str, str] = {}
    if theme.font_sans:
        tokens["--agui-font-sans"] = theme.font_sans
    if theme.font_mono:
        tokens["--agui-font-mono"] = theme.font_mono
    if theme.radius:
        tokens["--agui-radius"] = theme.radius
        tokens["--agui-radius-sm"] = f"calc({theme.radius} * 0.5)"
        tokens["--agui-radius-lg"] = f"calc({theme.radius} * 1.5)"
    return tokens


def _rule(selectors: list[str], tokens: Mapping[str, str]) -> str:
    body = "".join(f"    {name}: {value};\n" for name, value in tokens.items())
    return ",\n".join(selectors) + " {\n" + body + "}\n"


def chat_stylesheet(theme_id: str, theme: Theme) -> str:
    """The stylesheet the web channel serves at ``/api/themes/{theme_id}.css``.

    Three rules. The theme-wide tokens (face, radius) hold in both halves. The light palette holds
    only outside a ``.dark`` root — a role the dark palette leaves unset falls back to the *base's*
    dark value, never to this theme's light one. Every rule is four attribute selectors deep, so it
    out-ranks the built-in themes' own token rules (``ragbits.css``'s dark half is (0,3,0))."""
    deep = f"[data-ragbits-theme='{theme_id}']" + "[data-ragbits-theme]" * 3
    out = [f"/* The {theme_id!r} theme, generated by ragbits from its extension (ADR 0272). */\n"]
    if shared := _theme_tokens(theme):
        out.append(_rule([deep], shared))
    out.append(_rule([f"{deep}:not(.dark):not(.dark *)"], _chat_tokens(theme.light, dark=False)))
    if theme.dark is not None:
        out.append(_rule([f".dark{deep}", f".dark {deep}"], _chat_tokens(theme.dark, dark=True)))
    if theme.stylesheet is not None:
        out.append(f"\n/* {theme.stylesheet.name} */\n")
        out.append(theme.stylesheet.read_text(encoding="utf-8"))
    return "".join(out)


# --- the console: its own token names, as data ----------------------------------------------------

_CONSOLE_ROLES = {
    "accent": ("--accent",),
    "page": ("--ground",),
    "surface": ("--surface",),
    "sunken": ("--wash",),
    "ink": ("--ink",),
    "ink_muted": ("--ink-dim",),
    "ink_faint": ("--ink-faint", "--ink-mute"),
    "line": ("--line",),
    "alert": ("--bad",),
    "success": ("--ok",),
    "warning": ("--warn",),
}


#: The console has a light look only. Its dark half starts from ragbits's own dark palette — the chat's
#: ``deepsense-dark`` — so a role a theme's dark palette leaves unset never falls back to a light colour.
CONSOLE_DARK_BASE = Palette(
    accent="#6b90ff",
    accent_contrast="#17171e",
    page="#17171e",
    surface="#1e1e29",
    sunken="#262633",
    ink="#ffffff",
    ink_muted="#a9a9bc",
    ink_faint="#7a7a8f",
    line="#2e2e3c",
    alert="#f87171",
    success="#4ade80",
    warning="#fb923c",
)


def _console_tokens(palette: Palette, theme: Theme, *, dark: bool) -> dict[str, str]:
    roles = {**CONSOLE_DARK_BASE.roles(), **palette.roles()} if dark else palette.roles()
    tokens = {token: roles[role] for role, names in _CONSOLE_ROLES.items() if role in roles for token in names}
    soft = 22 if dark else 10
    if "accent" in roles:
        tokens["--accent-hover"] = f"color-mix(in srgb, var(--accent) 82%, {'white' if dark else 'black'})"
        tokens["--accent-soft"] = f"color-mix(in srgb, var(--accent) {soft}%, var(--surface))"
        tokens["--accent-line"] = f"color-mix(in srgb, var(--accent) {soft * 3}%, var(--surface))"
        tokens["--accent-wash"] = f"color-mix(in srgb, var(--accent) {soft // 2 + 1}%, var(--surface))"
    if "accent_contrast" in roles:
        tokens["--on-accent"] = roles["accent_contrast"]
    if "ink" in roles:
        tokens["--body"] = "color-mix(in srgb, var(--ink) 86%, var(--surface))"
    if "line" in roles:
        tokens["--line-soft"] = "color-mix(in srgb, var(--line) 60%, var(--surface))"
        tokens["--line-strong"] = "color-mix(in srgb, var(--line) 75%, var(--ink))"
    for role, token in (("alert", "--bad"), ("success", "--ok"), ("warning", "--warn")):
        if role in roles:
            tokens[f"{token}-bg"] = f"color-mix(in srgb, var({token}) {soft + 4}%, var(--surface))"
    if "alert" in roles:
        tokens["--bad-wash"] = f"color-mix(in srgb, var(--bad) {soft // 2 + 1}%, var(--surface))"
        tokens["--bad-line"] = f"color-mix(in srgb, var(--bad) {soft * 3}%, var(--surface))"
    if "warning" in roles:
        tokens["--warn-line"] = f"color-mix(in srgb, var(--warn) {soft * 3}%, var(--surface))"
    if theme.font_sans:
        tokens["--font-sans"] = theme.font_sans
    if theme.font_mono:
        tokens["--font-mono"] = theme.font_mono
    if theme.radius:
        tokens["--ctl-radius"] = f"calc({theme.radius} * 2)"
        tokens["--radius"] = f"calc({theme.radius} * 3)"
    return tokens


def console_theme_payload(theme_id: str, theme: Theme, scheme: Scheme) -> dict[str, Any]:
    """What ``/api/console/feature-config`` carries as ``theme`` — the console's tokens for each
    half, and which half to wear. A theme with no dark half is worn light whatever was asked."""
    return {
        "id": theme_id,
        "label": theme.label or theme_id,
        "scheme": scheme if theme.dark is not None else "light",
        "tokens": {
            "light": _console_tokens(theme.light, theme, dark=False),
            "dark": _console_tokens(theme.dark, theme, dark=True) if theme.dark is not None else None,
        },
    }


# --- discovery -------------------------------------------------------------------------------


def installed_theme_ids() -> set[str]:
    """The ids of every installed theme (ADR 0272)."""
    return {ep.name for ep in importlib.metadata.entry_points(group=THEME_GROUP)}


def load_theme(theme_id: str) -> Extension:
    """The installed theme ``theme_id`` — its zero-argument factory, called. What
    ``app.add_theme("<id>")`` adds; a theme configured in code is added as the object itself."""
    from .extension import Extension

    found = list(importlib.metadata.entry_points(group=THEME_GROUP, name=theme_id))
    if not found:
        raise ValueError(
            f"no installed theme {theme_id!r} (installed: {sorted(installed_theme_ids())}) — "
            "install its distribution, or add the configured theme extension"
        )
    produced = found[0].load()()
    if not isinstance(produced, Extension) or produced.theme is None:
        raise TypeError(f"theme entry point {theme_id!r} returned no Extension with a theme part")
    if produced.id != theme_id:
        raise ValueError(f"theme entry point {theme_id!r} returned Extension.id {produced.id!r}; they must match")
    return produced


def themes_of(extensions: Mapping[str, Extension]) -> dict[str, Theme]:
    """``{id: Theme}`` for every resolved extension that is a theme, in id order."""
    return {ext_id: ext.theme for ext_id, ext in sorted(extensions.items()) if ext.theme is not None}


__all__ = [
    "BUILT_IN_THEMES",
    "THEME_GROUP",
    "Palette",
    "Scheme",
    "Theme",
    "chat_stylesheet",
    "console_theme_payload",
    "installed_theme_ids",
    "load_theme",
    "split_theme_name",
    "themes_of",
]
