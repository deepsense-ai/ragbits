"""The single place the product's name lives on the Python side.

"ragbits" is a working codename; the real name is undecided. Everything user-visible or
environment-shaped routes through these constants so the eventual rename is this file plus
package metadata — nothing else.

``EVENT_NAMESPACE`` is deliberately NOT the codename: ``ragbits.*`` is the wire contract the web
channel's fold consumes today (ADR 0001). Changing it is a wire-protocol change to be made once,
on purpose, in lockstep with the fold — never as a side effect of rebranding.
"""

from __future__ import annotations

#: Lowercase brand slug — package-ish contexts (config dirs, log prefixes).
BRAND = "ragbits"

#: Human-facing display name.
BRAND_DISPLAY = "Ragbits"

#: Where the documentation lives — linked from the welcome screen a server with no channel serves.
DOCS_URL = "https://github.com/deepsense-ai/ragbits/blob/main/docs"

#: Prefix for every environment variable the serving layer reads (``RAGBITS_AUTH_DISABLED``, ...).
ENV_PREFIX = "RAGBITS_"

#: Namespace of custom AG-UI events on the wire (``ragbits.artifact``, ``ragbits.usage``, ...).
EVENT_NAMESPACE = "ragbits"


def env(name: str) -> str:
    """Return the fully prefixed environment-variable name for *name* (e.g. ``env("AUTH_DISABLED")``)."""
    return f"{ENV_PREFIX}{name}"
