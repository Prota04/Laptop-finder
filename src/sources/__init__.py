"""Source adapters package (multi-source refactor).

Concrete marketplace adapters live here and subclass
:class:`src.sources.base.BaseSourceAdapter`. The legacy single-marketplace
scaffold remains at ``src/adapters/olx_adapter.py`` until it is migrated.
"""

from src.sources.base import (
    BaseSourceAdapter,
    FetchResult,
    RawListing,
)

__all__ = ["BaseSourceAdapter", "FetchResult", "RawListing"]
