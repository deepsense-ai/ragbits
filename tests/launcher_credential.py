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

    def application_headers(self, identity: dict, *, aud: str | None = None, lifetime: int = 60) -> dict[str, str]:
        claims = {
            "aud": aud or self.instance,
            "scope": "application-user",
            "exp": int(time.time()) + lifetime,
            "identity": identity,
        }
        signed = f"{PREFIX}.{_b64(json.dumps(claims).encode())}"
        return {"x-ragbits-user-token": f"{signed}.{_b64(self._key.sign(signed.encode()))}"}

    def headers(self, scope: str, **kwargs) -> dict[str, str]:
        return {HEADER: self.mint(scope, **kwargs)}


_application_launcher: Launcher | None = None


def use_application_launcher(launcher: Launcher) -> None:
    global _application_launcher
    _application_launcher = launcher


def signed_user_headers(
    user_id: str, tenant_key: str, *, session_id: str = "", email: str | None = None
) -> dict[str, str]:
    """A test launcher asserting a project identity; replaces old test embed-token credentials."""
    if _application_launcher is None:
        raise RuntimeError("Use the application_launcher fixture before minting application identities")
    return _application_launcher.application_headers(
        {
            "user_id": user_id,
            "tenant_key": tenant_key,
            "session_id": session_id,
            "email": email,
            "email_verified": email is not None,
            "permissions": {"allow": [], "deny": []},
        }
    )
