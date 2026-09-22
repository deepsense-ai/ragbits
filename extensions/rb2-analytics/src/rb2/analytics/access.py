"""Launcher-only access to the cross-tenant analytics read model.

The routes below read every tenant in the project's database and ignore end-user identity entirely,
so what guards them has to be strong. It used to be co-location: ``RAGBITS_LAUNCHER`` set, and a
loopback peer. Both were the wrong measurement. The marker is settable by any process on the
machine, and the peer address describes the *launcher's proxy connection* to this server, not the
browser that reached the launcher — so on a launcher bound to anything but loopback, these routes
answered whoever asked.

What guards them now is the launcher's signature: a token minted for this instance, scoped to
analytics, valid for seconds (:mod:`rb2.serve.launcher`). Where the call comes from stopped being a
claim about anything, which is also what lets a launcher live off this machine at all.
"""

from __future__ import annotations

import os

from rb2.serve.launcher import launcher_only

LAUNCHER_ENV = "RAGBITS_LAUNCHER"
_FALSEY = frozenset({"", "0", "false", "no", "off"})

#: The scope a launcher token must carry for these routes. Named here rather than in
#: :mod:`rb2.serve.launcher`: each launcher-only surface owns its own scope, and the launcher's
#: ``identity::Scope`` is the registry of them.
SCOPE_ANALYTICS = "analytics"

#: The routes' gate. One dependency, built once — the same check the user directory uses, with this
#: module's scope instead of that one's.
require_launcher_read = launcher_only(SCOPE_ANALYTICS)


def launcher_supervised() -> bool:
    """Whether a launcher started this process.

    Not an authorization check, and nothing gates on it: any process can set the marker. It decides
    only whether the extension bothers announcing its panel, since a project running without a
    launcher has no console to render one in.
    """
    return os.environ.get(LAUNCHER_ENV, "").strip().lower() not in _FALSEY
