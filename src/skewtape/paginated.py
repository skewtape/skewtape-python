"""Paginated lists: the shape every list of the Skewtape client and of the
Kalshi client comes back as. Iterating yields the items, fetching each page
as the one before runs out; nothing is fetched until it is iterated.

limit is the most items a list returns. With it, fetching stops once that
many are in hand, and each request asks for no more than what is left, so a
limit of up to 1,000 is one request: sk.markets(limit=2) is two markets and
one call. Without it (the default) the list is every item.

page_size is how many items one request asks for, 1 to 1,000. It changes how
many requests a list takes, never what it returns. Left out, a list with no
limit asks for 100 at a time, and a list with a limit asks for what is left,
up to 1,000.

Until 0.1.12 limit was the page size, and a list always ran to its end."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Generic, TypeVar

from .errors import ConfigurationError

T = TypeVar("T")

# The largest page the API serves, and Kalshi's lists too.
MAX_PAGE_SIZE = 1000
# What a list with no limit asks for at a time when no page_size is given:
# the API's own default.
DEFAULT_PAGE_SIZE = 100


class Page(Generic[T]):
    """One page of a list: its items and the cursor of the next page, None on
    the last."""

    def __init__(self, items: list[T], next_cursor: str | None):
        self.items = items
        self.next_cursor = next_cursor

    def __iter__(self) -> Iterator[T]:
        return iter(self.items)

    def __len__(self) -> int:
        return len(self.items)


class Paginated(Generic[T]):
    """A list the API pages: iterating yields its items, fetching each page
    as the one before runs out. Nothing is fetched until it is iterated.

    limit caps the items the list returns (None, the default: every item);
    page_size sets how many one request asks for. fetch(cursor, size) reads
    one page of at most size items."""

    def __init__(
        self,
        fetch: Callable[[str | None, int], Page[T]],
        keep: Callable[[T], bool] | None = None,
        *,
        limit: int | None = None,
        page_size: int | None = None,
    ):
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
            raise ConfigurationError("limit is the most items the list returns: a whole number of 1 or more, or None for every item")
        if page_size is not None and (isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= MAX_PAGE_SIZE):
            raise ConfigurationError(f"page_size is how many items one request asks for: 1 to {MAX_PAGE_SIZE}")
        self._fetch = fetch
        self._keep = keep
        self._limit = limit
        self._page_size = page_size

    @property
    def limit(self) -> int | None:
        """The most items the list returns; None is every item."""
        return self._limit

    @property
    def page_size(self) -> int | None:
        """How many items one request asks for, as given; None is the
        default."""
        return self._page_size

    def _size(self, left: int | None) -> int:
        """How many items the next request asks for, with left still to
        return (None: no limit). A list filtered here (sk.pairs) cannot tell
        how many of a page it will keep, so it asks for whole pages."""
        if left is None or self._keep is not None:
            return self._page_size or DEFAULT_PAGE_SIZE
        return min(left, self._page_size or MAX_PAGE_SIZE)

    def pages(self) -> Iterator[Page[T]]:
        """The pages as the API returns them, up to the limit; a client-side
        filter (sk.pairs: the matched events of two active members) applies
        to the items of each. The page that reaches the limit is the last:
        it keeps the API's next_cursor when it ends where the API's page
        does, so a caller can go on from there, and has None when it was cut
        short, since that cursor would skip the items left out."""
        left = self._limit
        cursor: str | None = None
        while True:
            page = self._fetch(cursor, self._size(left))
            items = page.items if self._keep is None else [item for item in page.items if self._keep(item)]
            if left is not None and len(items) >= left:
                yield Page(items[:left], page.next_cursor if len(items) == left else None)
                return
            if left is not None:
                left -= len(items)
            yield Page(items, page.next_cursor)
            if not page.next_cursor:
                return
            cursor = page.next_cursor

    def __iter__(self) -> Iterator[T]:
        for page in self.pages():
            yield from page.items

    def first(self) -> T | None:
        """The first item, or None when there is none: one request, for one
        item."""
        return next(iter(Paginated(self._fetch, self._keep, limit=1, page_size=self._page_size)), None)


__all__ = ["DEFAULT_PAGE_SIZE", "MAX_PAGE_SIZE", "Page", "Paginated"]
