"""Paginated lists: the shape every list of the Skewtape client and of the
Kalshi client comes back as. Iterating yields every item, fetching each page
as the one before runs out; nothing is fetched until it is iterated."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Generic, TypeVar

T = TypeVar("T")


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
    """A list the API pages: iterating yields every item, fetching each page
    as the one before runs out. Nothing is fetched until it is iterated."""

    def __init__(self, fetch: Callable[[str | None], Page[T]], keep: Callable[[T], bool] | None = None):
        self._fetch = fetch
        self._keep = keep

    def pages(self) -> Iterator[Page[T]]:
        """The pages as the API returns them; a client-side filter (sk.pairs:
        the matched events of two active members) applies to the items of
        each."""
        cursor: str | None = None
        while True:
            page = self._fetch(cursor)
            if self._keep is not None:
                page = Page([item for item in page.items if self._keep(item)], page.next_cursor)
            yield page
            if not page.next_cursor:
                return
            cursor = page.next_cursor

    def __iter__(self) -> Iterator[T]:
        for page in self.pages():
            yield from page.items

    def first(self) -> T | None:
        """The first item, or None when there is none."""
        return next(iter(self), None)


__all__ = ["Page", "Paginated"]
