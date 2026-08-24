"""A stand-in for the launcher, for tests of the routes only a launcher may call.

The token format is re-derived here rather than imported from the verifier: it is a contract between
a Rust launcher and a Python project, and a test that spells it out fails when only one side of that
contract moves. ``contract/agent-image/v1/launcher-token.example.json`` pins the same format from
both ends at once.
"""

from __future__ import annotations

import base64
import json
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from rb2.serve.launcher import HEADER, PREFIX


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class Launcher:
    """Holds the private key a project never sees, and mints tokens against it."""

    #: The instance the project under test believes it is (``RAGBITS_INSTANCE_ID``).
    instance = "travel--blue-0"

    def __init__(self) -> None:
        self._key = Ed25519PrivateKey.generate()

    @property
    def public_key(self) -> str:
        """The half a launcher hands out, as ``RAGBITS_LAUNCHER_PUBLIC_KEY`` carries it."""
        return _b64(
            self._key.public_key().public_bytes(
                encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
            )
        )

    def mint(self, scope: str, *, aud: str | None = None, lifetime: int = 60) -> str:
        claims = {"aud": aud or self.instance, "scope": scope, "exp": int(time.time()) + lifetime}
        signed = f"{PREFIX}.{_b64(json.dumps(claims).encode())}"
        return f"{signed}.{_b64(self._key.sign(signed.encode()))}"

    def headers(self, scope: str, **kwargs) -> dict[str, str]:
        return {HEADER: self.mint(scope, **kwargs)}
