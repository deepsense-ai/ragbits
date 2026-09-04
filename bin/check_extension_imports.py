#!/usr/bin/env python
"""Name-scoped import boundaries between core and the extension distributions.

``lint-imports`` already forbids *module* edges in both directions (see the contracts in the root
``pyproject.toml``). What it cannot express is a rule about **names**: ``forbidden_modules`` takes
module expressions, so "``rb2.shares`` may import ``Permission`` from ``rb2.core.store`` but
not ``ConversationShareStore``" is out of reach.

That distinction is load-bearing exactly once, and it is easy to get wrong silently. When sharing
moved out of core (ADR 0059), one import — ``ConversationShareStore`` — had to be repointed from
``rb2.core.store`` to the extension's own ``store``. Nothing else would have caught it: the
module edge stays legal, because permission *vocabulary* genuinely stays in core
(``rb2.core.runtime`` types its own return values with ``Permission``, so it cannot live in a
distribution that may not be installed).

Run by ``mise run check``, alongside ``lint-imports``. Exit code 1 lists every violation.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: ``package directory -> {module: forbidden names}``. The names a distribution must not take from
#: a module it is otherwise allowed to import.
FORBIDDEN: dict[str, dict[str, set[str]]] = {
    "extensions/rb2-shares": {
        "rb2.core.store": {
            # Sharing's own store and its tables live in `rb2.shares.store`. Reaching back into
            # core for them would mean the move left a shadow behind.
            "ConversationShareStore",
            "CONVERSATION_SHARES",
            "SHARES_BY_GRANTEE",
            "SHARE_LINKS",
            "SHARE_LINKS_BY_CONV",
            "SHARE_LINK_LIVE",
            "PENDING_SHARES",
            "PENDING_SHARES_BY_EMAIL",
        },
        # The router moved wholesale; nothing may import it from where it used to be.
        "rb2.serve.shares": {"*"},
    },
}


def violations() -> list[str]:
    found: list[str] = []
    for package, rules in FORBIDDEN.items():
        for path in sorted((ROOT / package).rglob("*.py")):
            tree = ast.parse(path.read_text(), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ImportFrom) or node.module is None:
                    continue
                banned = rules.get(node.module)
                if banned is None:
                    continue
                for alias in node.names:
                    if "*" in banned or alias.name in banned:
                        found.append(
                            f"{path.relative_to(ROOT)}:{node.lineno}: "
                            f"{package} may not import {alias.name!r} from {node.module!r}"
                        )
    return found


def main() -> int:
    found = violations()
    for line in found:
        print(line)
    print(f"{len(found)} problem(s); {len(FORBIDDEN)} package boundary rule(s)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
