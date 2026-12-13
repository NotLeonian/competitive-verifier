from typing import TypeVar

from pydantic import BaseModel

T = TypeVar("T")


class SplitState(BaseModel):
    size: int
    index: int

    def __str__(self) -> str:
        return f"{self.index}/{self.size}"

    def split(self, lst: list[T], *, head: list[T] | None = None) -> list[T]:
        """Return the items assigned to this job.

        Args:
            lst: Items to distribute across jobs.
            head: Extra items that must run first in job zero.

        Example:
            state = SplitState(size=3, index=0)
            assert state.split([0, 1, 2, 3, 4]) == [0]
            state = SplitState(size=3, index=1)
            assert state.split([0, 1, 2, 3, 4]) == [1, 2]
            state = SplitState(size=3, index=2)
            assert state.split([0, 1, 2, 3, 4]) == [3, 4]
            state = SplitState(size=6, index=4)
            assert state.split([0, 1, 2, 3, 4]) == [4]
            state = SplitState(size=6, index=5)
            assert state.split([0, 1, 2, 3, 4]) == []

            state = SplitState(size=3, index=0)
            assert state.split([3, 4, 5], head=[0, 1, 2]) == [0, 1, 2]
            state = SplitState(size=3, index=1)
            assert state.split([3, 4, 5], head=[0, 1, 2]) == [3]
            state = SplitState(size=3, index=2)
            assert state.split([3, 4, 5], head=[0, 1, 2]) == [4, 5]
        """
        if not 0 <= self.index < self.size:
            return []
        if not head:
            return _split_impl(size=self.size, index=self.index, lst=lst)
        if self.size == 1:
            return head + lst

        target_size = (len(head) + len(lst)) // self.size
        first_size = max(0, target_size - len(head))
        if self.index == 0:
            return head + lst[:first_size]
        return _split_impl(
            size=self.size - 1,
            index=self.index - 1,
            lst=lst[first_size:],
        )


def _split_impl(size: int, index: int, lst: list[T]) -> list[T]:
    """Split items evenly, leaving empty jobs at the end for short lists."""
    if len(lst) <= size:
        return lst[index : index + 1]

    from_index = len(lst) * index // size
    to_index = len(lst) * (index + 1) // size
    return lst[from_index:to_index]
