"""The host's own surfaces: what the trusted application host serves to things that are not it.

Two audiences, deliberately in separate modules and behind separate transports:

* an **agent runtime**, which holds a run-scoped ``ConversationSession`` capability and nothing
  else — :mod:`rb2.host.session` and its transport and client (ADR 0127 §3);
* the **console**, which is privileged, reads across conversations, and is authorized by the
  launcher's own signature — a separate module, never reachable from a session capability.

A conversation's *files* sit behind the same boundary: :mod:`rb2.host.files` holds the blob
store, its credentials and the content rules, and the session decides entitlement. A runtime is
handed ``blob://<sha256>`` references and chunks, never a path, a bucket or a signed URL.

Nothing here hands out a database handle, a DSN, a codec or a namespace override. That is the
point of the boundary, not an implementation detail of it.
"""

from __future__ import annotations
