"""What a theme is built from (ADR 0272): an :class:`~rb2.ext.Extension` whose ``theme`` part is a
:class:`Theme` of two :class:`Palette` halves, declared under the ``rb2.themes`` entry-point group::

    from rb2.ext import Extension
    from rb2.ext.theme import Palette, Theme

    def extension() -> Extension:
        return Extension(
            "ocean",
            theme=Theme(
                label="Ocean",
                light=Palette(accent="#0e7490", page="#f4fbfc", ink="#0b2530"),
                dark=Palette(accent="#22d3ee", page="#071a20", surface="#0c242c", ink="#e6f6f9"),
                radius="8px",
            ),
        )

Runtime-free: nothing here reaches the HTTP layer.
"""

from __future__ import annotations

from rb2.core.theme import (
    BUILT_IN_THEMES,
    THEME_GROUP,
    Palette,
    Scheme,
    Theme,
    chat_stylesheet,
    console_theme_payload,
)

__all__ = ["BUILT_IN_THEMES", "THEME_GROUP", "Palette", "Scheme", "Theme", "chat_stylesheet", "console_theme_payload"]
