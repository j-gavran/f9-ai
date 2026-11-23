"""A value made again once it is old, by one caller at a time, while the others take the one made before."""

import threading
import time
from collections.abc import Callable


class Cached[T]:
    """A value that `make` makes, made again once it is `seconds` old: by one caller at a time, while the others take
    the one made before, so many requests at once, such as the website's of several users, cost one making. Only
    the callers that find nothing made yet, or the value dropped, wait for it.
    """

    def __init__(self, seconds: float, make: Callable[[], T]) -> None:
        self.seconds = seconds
        self.make = make
        self._making = threading.Lock()  # held by the caller that makes it
        self._made: tuple[float, int, T] | None = None  # when it was made, of which generation, and the value
        self._generation = 0  # moves when it is dropped: a value made before is never taken again

    def get(self) -> T:
        """Return the value made within `seconds`; else make it, unless another caller makes it now, when the one made
        before serves meanwhile.
        """
        made = self._made
        if made is not None and made[1] == self._generation:
            if time.monotonic() - made[0] < self.seconds:
                return made[2]
            if not self._making.acquire(blocking=False):
                return made[2]  # another caller makes it anew
        else:
            self._making.acquire()  # nothing to serve meanwhile: wait for the caller that makes it
        try:
            made = self._made
            if made is not None and made[1] == self._generation and time.monotonic() - made[0] < self.seconds:
                return made[2]  # made while this caller waited
            generation = self._generation
            value = self.make()
            self._made = (time.monotonic(), generation, value)
            return value
        finally:
            self._making.release()

    def drop(self) -> None:
        """Make the value anew at the next `get`, which waits for it: what it shows just changed."""
        self._generation += 1
