"""Google Groups resolution via the get_google_groups internal service."""

import asyncio
import logging

import httpx

logger = logging.getLogger(__name__)

_DEFAULT_MAX_DEPTH = 5


def _mask_email(email: str | None) -> str:
    """A log-safe form of an email: keep the domain (useful for debugging RBAC), mask the local part
    so the full address (PII) doesn't land in logs. ``a***@corp.example``; a malformed value or
    ``None`` becomes a placeholder rather than leaking whatever it was."""
    if not email or "@" not in email:
        return "<redacted>"
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}"


class GoogleGroupsResolver:
    """Resolve Google Groups memberships via the ggg service.

    The service only returns direct memberships, so for RBAC we walk the
    group hierarchy upwards — querying the service with a group's email
    returns the groups it is nested inside.
    """

    @staticmethod
    async def fetch_direct_groups(
        email: str, *, client: httpx.AsyncClient, ggg_url: str, ggg_token: str | None
    ) -> list[str]:
        """Fetch direct group memberships for a user or group email.

        Returns an empty list on any error so RBAC failures never block login. IMPORTANT for any
        future policy layer (@nb/task/0033): an empty list can mean "GGG was unreachable", not
        "this user is in no groups" — so group membership must only ever be used *additively*
        (grant capability on a group's presence, never deny on its absence). Denying by absence
        would let a GGG outage silently escalate or lock out users at login time.
        """
        headers = {"X-API-Key": ggg_token} if ggg_token is not None else {}
        try:
            response = await client.get(f"{ggg_url}/groups", params={"user": email}, headers=headers)
            if response.status_code != 200:  # noqa: PLR2004
                logger.warning(
                    "Google RBAC - get_google_groups failed for %s: status %d",
                    _mask_email(email),
                    response.status_code,
                )
                return []
            data = response.json()
            if not isinstance(data, list):
                logger.warning(
                    "Google RBAC - unexpected response shape for %s: %r", _mask_email(email), type(data).__name__
                )
                return []
            return data
        except Exception:
            logger.warning("Google RBAC - get_google_groups error for %s", _mask_email(email), exc_info=True)
            return []

    @classmethod
    async def resolve(
        cls,
        email: str | None,
        *,
        ggg_url: str,
        ggg_token: str | None = None,
        timeout: int = 10,
        expand_parents: bool = True,
        max_depth: int = _DEFAULT_MAX_DEPTH,
    ) -> list[str]:
        """Resolve group membership, optionally expanding parent groups.

        When ``expand_parents`` is true the resolver walks up the group
        hierarchy up to ``max_depth`` levels, fetching each level
        concurrently and deduplicating ancestors it has already seen.

        Returns:
            Sorted list of unique group emails the user belongs to, directly
            or transitively.
        """
        if email is None:
            return []

        async with httpx.AsyncClient(timeout=timeout) as client:
            direct = await cls.fetch_direct_groups(email, client=client, ggg_url=ggg_url, ggg_token=ggg_token)

            if not expand_parents or not direct:
                logger.info("Google RBAC - resolved %d groups for %s", len(direct), _mask_email(email))
                return sorted(direct)

            resolved: set[str] = set(direct)
            frontier: set[str] = set(direct)
            for _ in range(max_depth):
                if not frontier:
                    break
                results = await asyncio.gather(
                    *(
                        cls.fetch_direct_groups(group, client=client, ggg_url=ggg_url, ggg_token=ggg_token)
                        for group in frontier
                    )
                )
                next_frontier: set[str] = {p for parents in results for p in parents if p not in resolved}
                resolved.update(next_frontier)
                frontier = next_frontier

        logger.info(
            "Google RBAC - resolved %d groups for %s (%d direct + %d nested)",
            len(resolved),
            _mask_email(email),
            len(direct),
            len(resolved) - len(direct),
        )
        return sorted(resolved)


async def fetch_google_groups(
    email: str | None,
    *,
    ggg_url: str,
    ggg_token: str | None = None,
    timeout: int = 10,
    expand_parents: bool = True,
    max_depth: int = _DEFAULT_MAX_DEPTH,
) -> list[str]:
    """Resolve Google group membership with transitive parent expansion."""
    return await GoogleGroupsResolver.resolve(
        email,
        ggg_url=ggg_url,
        ggg_token=ggg_token,
        timeout=timeout,
        expand_parents=expand_parents,
        max_depth=max_depth,
    )
