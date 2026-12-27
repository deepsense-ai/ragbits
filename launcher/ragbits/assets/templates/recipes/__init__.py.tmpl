"""This project's recipes, one module each. agent.py and server.py add them to the agent.

A recipe module may define:

    INSTRUCTIONS  text added to the agent's instructions
    TOOLS         a list of plain functions the agent may call
    UPLOADS       the files people may attach: the limits of app.set_uploads, all four named
    setup(app)    anything else the app needs, such as a channel or an extension

Edit a recipe in its own file. To remove one, delete its file.
"""

from __future__ import annotations

from collections.abc import Callable
from importlib import import_module
from pkgutil import iter_modules
from typing import Any

MODULES = [
    import_module(f"{__name__}.{found.name}")
    for found in sorted(iter_modules(__path__), key=lambda found: found.name)
    if not found.name.startswith("_")
]


def instructions() -> str:
    """Every recipe's INSTRUCTIONS, in file name order."""
    return "".join(f"\n{module.INSTRUCTIONS}" for module in MODULES if hasattr(module, "INSTRUCTIONS"))


def tools() -> list[Callable[..., Any]]:
    """Every recipe's TOOLS. Two tools with one name stop the server from starting."""
    owners: dict[str, str] = {}
    found = []
    for module in MODULES:
        for tool in getattr(module, "TOOLS", []):
            name = tool.__name__
            if name in owners:
                raise ValueError(f"{owners[name]} and {module.__name__} both define a tool named {name}")
            owners[name] = module.__name__
            found.append(tool)
    return found


def setup(app: Any) -> None:
    """Turn uploads on for what the recipes accept, then run each recipe's own setup(app).

    An app has one upload policy. It accepts every file type a recipe asks for, and the largest of
    each limit.
    """
    uploads = [module.UPLOADS for module in MODULES if hasattr(module, "UPLOADS")]
    if uploads:
        app.set_uploads(
            True,
            allowed_mime_types=sorted({mime for policy in uploads for mime in policy["allowed_mime_types"]}),
            max_count=max(policy["max_count"] for policy in uploads),
            max_bytes=max(policy["max_bytes"] for policy in uploads),
            max_total_bytes=max(policy["max_total_bytes"] for policy in uploads),
        )
    for module in MODULES:
        if hasattr(module, "setup"):
            module.setup(app)
