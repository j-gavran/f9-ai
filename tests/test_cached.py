import threading
import time

import pytest

from f9_ai.swarm.cached import Cached


class Maker:
    """A maker of values that counts how often it made one, and holds each making until `go` is set."""

    def __init__(self) -> None:
        self.made = 0
        self.go = threading.Event()
        self.go.set()
        self.started = threading.Event()

    def __call__(self) -> int:
        self.made += 1
        self.started.set()
        self.go.wait(5)
        return self.made


def in_threads(count: int, get) -> list:
    """Return what `get` returns in each of `count` threads that ask at once."""
    found: list = []
    threads = [threading.Thread(target=lambda: found.append(get())) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    return found


def test_a_value_is_made_once_while_fresh_and_again_once_old(monkeypatch):
    maker = Maker()
    cached = Cached(60.0, maker)
    assert (cached.get(), cached.get()) == (1, 1)
    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now + 61)
    assert cached.get() == 2


def test_the_first_value_asked_for_at_once_is_made_once():
    maker = Maker()
    maker.go.clear()
    cached = Cached(60.0, maker)
    threading.Timer(0.2, maker.go.set).start()
    assert in_threads(8, cached.get) == [1] * 8  # the others waited for the one making it
    assert maker.made == 1


def test_an_old_value_serves_while_one_caller_makes_it_anew():
    maker = Maker()
    cached = Cached(0.0, maker)  # old at once
    assert cached.get() == 1
    maker.go.clear()
    maker.started.clear()
    making = threading.Thread(target=cached.get)
    making.start()
    assert maker.started.wait(5)
    assert in_threads(8, cached.get) == [1] * 8  # at once, without waiting for the making
    maker.go.set()
    making.join(5)
    assert maker.made == 2


def test_a_dropped_value_is_made_anew_even_while_fresh_and_after_a_making_under_way():
    maker = Maker()
    cached = Cached(60.0, maker)
    assert cached.get() == 1
    cached.drop()
    assert cached.get() == 2  # what it shows changed: made anew at once
    maker.go.clear()
    maker.started.clear()
    cached.drop()
    making = threading.Thread(target=cached.get)
    making.start()
    assert maker.started.wait(5)
    cached.drop()  # dropped while made: what that making read may be from before the change
    threading.Timer(0.2, maker.go.set).start()
    assert cached.get() == 4  # neither the value from before the drop, nor the one made during it
    making.join(5)


def test_a_making_that_fails_raises_and_the_next_tries_again():
    calls = []

    def make() -> int:
        calls.append(1)
        if len(calls) == 1:
            raise OSError("the board is busy")
        return len(calls)

    cached = Cached(60.0, make)
    with pytest.raises(OSError, match="busy"):
        cached.get()
    assert cached.get() == 2
