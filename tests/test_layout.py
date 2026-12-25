"""The map of meaning: t-SNE of the documents' heads keeps close what is close in meaning, starts from the map before
so that it changes little as documents come, and draws in a process of its own."""

import sys

import numpy as np
import pytest

from f9_ai.swarm import layout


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
    before = before * [-1.0, 1.0]  # mirrored: as close, but as no drawing from the principal components gives it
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


def spacing(places):
    """Return the median distance of each place to its nearest, for the width of the map."""
    distances = np.sqrt(((places[:, None] - places[None]) ** 2).sum(-1))
    np.fill_diagonal(distances, np.inf)
    return float(np.median(distances.min(1)) / np.ptp(places, axis=0).max())


def test_the_whole_map_draws_documents_close_in_meaning_together_and_a_part_spreads_them():
    vectors, labels = clusters(each=60, groups=5)
    whole = layout.draw(vectors)
    assert kept_together(whole, labels) == 1.0
    plain = layout.draw(vectors, None, layout.PERPLEXITY, 1.0)  # t-SNE as it is
    assert spacing(plain) > 2 * spacing(whole)
    alone = layout.part(vectors, np.full((len(vectors), 2), np.nan))
    assert spacing(alone) > 1.5 * spacing(whole)


def test_no_two_documents_of_the_whole_map_lie_closer_than_the_widest_dot():
    vectors, labels = clusters(each=60, groups=5)
    vectors = np.vstack([vectors, vectors[:20]])  # twenty of them twice: on top of each other as drawn
    labels = np.r_[labels, labels[:20]]

    def nearest(places):
        """Return the distance of each document to its nearest, as the page shows them."""
        points = shown(places)
        distances = np.sqrt(((points[:, None] - points[None]) ** 2).sum(-1))
        np.fill_diagonal(distances, np.inf)
        return distances.min(1)

    drawn = layout.draw(vectors)
    assert nearest(drawn).min() < 0.1 * layout.GAP
    placed = layout.whole(vectors)
    assert nearest(placed).min() > 0.8 * layout.GAP
    assert kept_together(placed, labels) == 1.0  # and each still among its own
    again = layout.whole(vectors, placed)  # from the map before, it stays about where it was
    width = np.ptp(shown(placed), axis=0).max()
    assert np.median(np.linalg.norm(shown(again) - shown(placed), axis=1)) / width < 0.1
    assert layout.whole(vectors[:3]).tolist() == [[0.0, 0.0], [1.0, 0.0], [2.0, 0.0]]  # far enough: as drawn
    assert layout.whole(vectors[:0]).shape == (0, 2) and layout.whole(vectors[:1]).tolist() == [[0.0, 0.0]]


def test_a_part_laid_out_alone_keeps_its_groups_spreads_over_its_map_and_lays_none_on_another():
    vectors, labels = clusters(each=30, groups=6)
    whole = layout.draw(vectors)
    chosen = np.r_[np.where(labels < 2)[0], np.where(labels == 5)[0][:3]]  # a topic: two groups, three of a third
    vectors, start, labels = vectors[chosen], whole[chosen], labels[chosen]
    vectors, start, labels = np.vstack([vectors, vectors[:1]]), np.vstack([start, start[:1]]), np.r_[labels, labels[0]]
    own = layout.part(vectors, start)  # and a twin of its first, the same in meaning
    assert kept_together(own, labels) == 1.0
    assert spacing(own) > 2 * spacing(start)  # where on the whole map they lie far apart or in heaps
    distances = np.sqrt(((own[:, None] - own[None]) ** 2).sum(-1))
    np.fill_diagonal(distances, np.inf)
    assert distances.min() >= 0.4 * np.median(distances.min(1))  # none on another, the twins neither
    assert np.array_equal(own, layout.part(vectors, start))  # the same part, the same map
    fresh = layout.part(vectors, np.full_like(start, np.nan))  # none on the map: from the principal components
    assert kept_together(fresh, labels) == 1.0
    width = np.ptp(shown(start), axis=0).max()
    moved = np.median(np.linalg.norm(shown(own) - shown(start), axis=1)) / width
    assert 2 * moved < np.median(np.linalg.norm(shown(fresh) - shown(start), axis=1)) / width  # it keeps its places
    assert layout.part(vectors[:3], start[:3]).tolist() == [[0.0, 0.0], [1.0, 0.0], [2.0, 0.0]]  # too few: a row
    heap = layout.apart(np.zeros((3, 2)))  # three in one place part, each its own way, not along a line
    assert min(np.linalg.norm(heap[i] - heap[j]) for i, j in ((0, 1), (0, 2), (1, 2))) >= 0.99
    assert np.ptp(heap, axis=0).min() > 0.5
    pair = layout.apart(np.array([[0.0, 0.0], [0.2, 0.0], [10.0, 0.0], [10.0, 1.0]]))  # usually 0.6 to the nearest
    assert np.allclose(pair[:2], [[-0.05, 0.0], [0.25, 0.0]])  # the two too close each move half of what they lack
    assert np.array_equal(pair[2:], [[10.0, 0.0], [10.0, 1.0]])  # the others stay
    assert layout.apart(np.array([[0.0, 0.0], [5.0, 0.0]])).tolist() == [[0.0, 0.0], [5.0, 0.0]]
    assert layout.apart(np.zeros((1, 2))).tolist() == [[0.0, 0.0]]


def test_the_map_is_drawn_in_a_process_of_its_own_and_says_why_it_failed(monkeypatch):
    vectors, labels = clusters(each=60, groups=5)
    blobs = [vector.astype(np.float32).tobytes() for vector in vectors]
    places = layout.run(blobs, [None] * len(blobs))
    assert len(places) == len(blobs) and kept_together(np.array(places), labels) == 1.0
    started = layout.run(blobs, [*places[:-1], None])  # from the map before, a new document at its neighbours
    assert kept_together(np.array(started), labels) > 0.98  # where two groups touch, a neighbour may be the other's
    sent = np.stack([np.frombuffer(blob, dtype=np.float32) for blob in blobs]).astype(np.float64)
    sent /= np.linalg.norm(sent, axis=1, keepdims=True)
    assert np.allclose(places, layout.whole(sent), atol=1e-6)  # the whole map, no two too close
    alone = layout.run(blobs[:20], places[:20], alone=True)  # a part, laid out alone from its places on the map
    sent = np.stack([np.frombuffer(blob, dtype=np.float32) for blob in blobs[:20]]).astype(np.float64)
    sent /= np.linalg.norm(sent, axis=1, keepdims=True)
    assert np.allclose(alone, layout.part(sent, np.array(places[:20])), atol=1e-6)
    monkeypatch.setattr(sys, "executable", "/bin/false")
    with pytest.raises(RuntimeError, match="the drawing failed"):
        layout.run(blobs, [None] * len(blobs))
