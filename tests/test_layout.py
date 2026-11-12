"""The map of meaning: t-SNE of the documents' heads keeps close what is close in meaning, starts from the map before
so that it changes little as documents come, and draws in a process of its own."""

import sys

import numpy as np
import pytest

from f9_swarm.swarm import layout


def clusters(each=33, groups=3, dims=16):
    """Return unit vectors of `groups` groups of documents, `each` per group, and the group of each."""
    rng = np.random.default_rng(0)
    centers = rng.normal(size=(groups, dims)) * 3
    labels = np.repeat(np.arange(groups), each)
    vectors = centers[labels] + rng.normal(size=(len(labels), dims))
    return vectors / np.linalg.norm(vectors, axis=1, keepdims=True), labels


def kept_together(places, labels):
    """Return the share of documents whose nearest on the map is of their own group."""
    distances = ((places[:, None] - places[None]) ** 2).sum(-1)
    np.fill_diagonal(distances, np.inf)
    return float((labels[distances.argmin(1)] == labels).mean())


def shown(places):
    """Return `places` as the page shows them: see `spread`."""
    found = layout.spread({str(index): (float(x), float(y)) for index, (x, y) in enumerate(places)})
    return np.array([found[str(index)] for index in range(len(places))])


def test_documents_close_in_meaning_lie_close_and_the_map_changes_little_as_documents_come():
    vectors, labels = clusters()
    old = np.arange(len(vectors)) % 33 < 30  # 90 documents, then 9 more
    before = layout.draw(vectors[old])
    assert kept_together(before, labels[old]) == 1.0
    assert np.array_equal(before, layout.draw(vectors[old]))  # the same heads, the same map
    start = np.full((len(vectors), 2), np.nan)
    start[old] = before
    begun = layout.started(vectors, start)
    assert np.array_equal(begun[old], before)  # the old ones start where they were
    for index in np.where(~old)[0]:  # a new one at the middle of its nearest placed ones, among its own group
        centers = [before[labels[old] == group].mean(0) for group in range(3)]
        assert np.argmin([np.linalg.norm(begun[index] - center) for center in centers]) == labels[index]
    after = layout.draw(vectors, start)
    assert kept_together(after, labels) == 1.0  # the new ones among their own
    width = np.ptp(shown(before), axis=0).max()
    moved = np.linalg.norm(shown(after)[old] - shown(before), axis=1) / width
    assert np.median(moved) < 0.1  # the others where they were, about, as the page shows them
    fresh = layout.draw(vectors)  # from the principal components, as the first map
    assert np.median(np.linalg.norm(shown(fresh)[old] - shown(before), axis=1) / width) > 3 * np.median(moved)
    assert layout.draw(vectors[:3]).tolist() == [[0.0, 0.0], [1.0, 0.0], [2.0, 0.0]]  # too few for t-SNE: a row
    assert layout.draw(vectors[:0]).shape == (0, 2)
    # The page gets them around its middle, spread as its own layout spreads documents.
    points = shown(after)
    assert np.allclose(points.mean(0), 0.0, atol=0.1)
    assert np.sqrt((points**2).sum(1).mean()) == pytest.approx(layout.SPACING * np.sqrt(len(points) / 2), rel=1e-3)
    assert layout.spread({}) == {} and layout.spread({"one": (5.0, 5.0)}) == {"one": [0.0, 0.0]}


def test_the_map_is_drawn_in_a_process_of_its_own_and_says_why_it_failed(monkeypatch):
    vectors, labels = clusters(each=10)
    blobs = [vector.astype(np.float32).tobytes() for vector in vectors]
    places = layout.run(blobs, [None] * len(blobs))
    assert len(places) == len(blobs) and kept_together(np.array(places), labels) == 1.0
    started = layout.run(blobs, [*places[:-1], None])  # from the map before, a new document at its neighbours
    assert kept_together(np.array(started), labels) == 1.0
    monkeypatch.setattr(sys, "executable", "/bin/false")
    with pytest.raises(RuntimeError, match="the drawing failed"):
        layout.run(blobs, [None] * len(blobs))
