"""Per-SDK agent runners.

Each runner calls its SDK for one conversation turn, then persists the turn's native messages + token
usage through the matching store. Submodules import their (heavy) SDK, so import them explicitly where
needed rather than eagerly here — that keeps `import rb2.history.runners` free of every agent SDK.
"""

from __future__ import annotations
