"""Validated OAuth return destinations."""

from urllib.parse import urlsplit

MAX_DESTINATION_LENGTH = 2048
CONTROL_CHARACTERS = frozenset(map(chr, range(32))) | {chr(127)}


class ReturnDestination:
    """Accept only paths or absolute URLs on the configured frontend origin."""

    @staticmethod
    def validate(value: object, frontend_url: str) -> str:
        """Return a safe destination, falling back to the frontend root."""
        if not isinstance(value, str) or not value or len(value) > MAX_DESTINATION_LENGTH:
            return "/"
        if "\\" in value or any(char in CONTROL_CHARACTERS for char in value):
            return "/"
        if value.startswith("/"):
            return value if not value.startswith("//") else "/"
        try:
            target, frontend = urlsplit(value), urlsplit(frontend_url)
            if (
                target.scheme in {"http", "https"}
                and (target.scheme, target.hostname, target.port) == (frontend.scheme, frontend.hostname, frontend.port)
                and target.username is None
                and target.password is None
            ):
                return value
        except ValueError:
            pass
        return "/"

    @classmethod
    def resolve(cls, value: object, frontend_url: str) -> str:
        """Resolve an accepted relative path against the configured frontend."""
        safe = cls.validate(value, frontend_url)
        return frontend_url.rstrip("/") + safe if safe.startswith("/") else safe
