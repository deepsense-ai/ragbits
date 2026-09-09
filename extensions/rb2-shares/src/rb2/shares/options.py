"""Per-application sharing capabilities, configured before serving."""

from dataclasses import dataclass


@dataclass
class SharingOptions:
    org_links: bool = True
