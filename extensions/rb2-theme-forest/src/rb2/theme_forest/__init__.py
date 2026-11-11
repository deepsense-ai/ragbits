"""Forest: a deep-green look for the ragbits chat and the admin console (ADR 0272).

The reference theme distribution — everything a theme is, in one factory. The palettes state the
roles that make the look and leave the rest to the ``ragbits`` look it extends; ``forest.css`` holds
the one thing tokens cannot say (the user bubble's leaf-shaped corner), keyed on the theme's id.
"""

from pathlib import Path

from rb2.ext import Extension
from rb2.ext.theme import Palette, Theme

THEME_ID = "forest"


def extension() -> Extension:
    """The ``forest`` theme. Wear it with ``app.add_theme("forest")`` and
    ``set_themes(["forest", "forest-dark", "forest-system"])``."""
    return Extension(
        THEME_ID,
        theme=Theme(
            label="Forest",
            extends="deepsense",
            light=Palette(
                accent="#2f6f4e",
                accent_contrast="#ffffff",
                page="#f6f8f4",
                surface="#ffffff",
                sunken="#edf1ea",
                ink="#17251d",
                ink_muted="#4d5d53",
                ink_faint="#76857b",
                line="#dfe6dc",
            ),
            dark=Palette(
                accent="#7fc79d",
                accent_contrast="#0f1a14",
                page="#0f1a14",
                surface="#15241b",
                sunken="#1c2e23",
                ink="#eef5ef",
                ink_muted="#a9bcae",
                ink_faint="#7d9184",
                line="#26392d",
            ),
            radius="6px",
            stylesheet=Path(__file__).parent / "forest.css",
        ),
    )


__all__ = ["THEME_ID", "extension"]
