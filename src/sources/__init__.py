"""Source adapters package (multi-source refactor).

Concrete marketplace adapters live here and subclass
:class:`src.sources.base.BaseSourceAdapter`.
"""

from src.sources.base import (
    BaseSourceAdapter,
    FetchResult,
    RawListing,
)

__all__ = ["BaseSourceAdapter", "FetchResult", "RawListing"]
