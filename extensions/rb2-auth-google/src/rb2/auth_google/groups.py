"""Google Groups resolution via the get_google_groups internal service."""

import asyncio
import logging

import httpx
from rb2.auth import GroupResolver, User
from rb2.auth.credentials import mask_email

logger = logging.getLogger(__name__)

_DEFAULT_MAX_DEPTH = 5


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
        future policy layer (#254): an empty list can mean "GGG was unreachable", not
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
                    mask_email(email),
                    response.status_code,
                )
                return []
            data = response.json()
            if not isinstance(data, list):
                logger.warning(
                    "Google RBAC - unexpected response shape for %s: %r", mask_email(email), type(data).__name__
                )
                return []
            return data
        except Exception:
            logger.warning("Google RBAC - get_google_groups error for %s", mask_email(email), exc_info=True)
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
                logger.info("Google RBAC - resolved %d groups for %s", len(direct), mask_email(email))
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
            mask_email(email),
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


def google_groups(ggg_url: str, ggg_token: str | None = None) -> GroupResolver:
    """The groups service as an :data:`~rb2.auth.GroupResolver`, for ``AuthConfig(groups_for=...)``."""

    async def groups_for(user: User) -> list[str]:
        return await fetch_google_groups(user.email or None, ggg_url=ggg_url, ggg_token=ggg_token)

    return groups_for
