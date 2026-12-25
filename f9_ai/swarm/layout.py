"""The map of meaning of the knowledge base: where each document lies, so that documents close in meaning lie close.

t-SNE of the documents' head vectors, by their cosine, which keeps each document's nearest neighbours near it far
better than a layout of forces on a few of them: measured on 2701 documents, 47% of each one's ten nearest stay among
its ten nearest on the map, where the force layout kept 11%. t-SNE as it is pushes all documents apart alike and fills
a round disc evenly. On the whole map they pull each other EXAGGERATION times as much, so that groups close in meaning
draw together and gaps open between them; then no two lie closer than GAP, so that no dot covers another. Measured on
14977 documents, 40% of each one's ten nearest stay so, where t-SNE as it is keeps 50% and UMAP 31%, and 90% of its
neighbours there share a topic with it. Without the GAP 47% stayed, but half of the dots covered another by more than
half, however close one looked. It starts from the map before, so that the map changes little as documents come and
go, or the first time from the documents' principal components. It runs in a process of its own, at a low priority and
on a few cores, so that the daemon serves on meanwhile; the website draws the places it gives, the same for everyone.

A part of the base, such as a topic's documents, gets a map of its own: on the whole map they lie among the documents
of other topics, some in a group too close to read, others far out alone. Laid out alone, measured on three topics of
168 to 424 documents, they keep more of their nearest about them (57% of each one's ten nearest, where the whole map
kept 52%), lie about three times as far apart for the size of the map, and none lies far from all the others.
Started from where they lie on the whole map, rather than from their principal components, they move about half as
far to their own on four topics of five, which keeps the part's arrangement as the page goes from one to the other.
A part is drawn without the exaggeration, which would lay its documents about three times as close to each other.
"""

import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

THREADS = 4  # cores the drawing takes at most: the daemon's machine serves a model and the swarm too
NICE = 10  # its priority, below the daemon's
PERPLEXITY = 15.0  # about how many neighbours each document holds close on the whole map
EXAGGERATION = 2.0  # how many times as much as in t-SNE as it is they pull each other there: more parts the groups more
PART_PERPLEXITY = 30.0  # the neighbours each holds close on the map of a part: t-SNE's usual
SPACING = 30.0  # the scale of the map the page draws, as its own layout spreads documents around its middle
GAP = 22.0  # the least distance of two documents of the whole map at that scale: the page's widest dot there is 21
DRAWN = f"t-SNE {PERPLEXITY:g} {EXAGGERATION:g} {GAP:g}"  # how the whole map is drawn: from scratch after another way
NEAREST = 5  # placed documents at whose middle a new one starts
APART = 0.5  # the share of their usual distance to their nearest that two documents of a part keep at least
APART_ROUNDS = 50  # pushes apart, at most
DRAW_SECONDS = 900.0  # at most, for a drawing: 30000 documents take about 30 s on 32 cores
LIMITS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")


def draw(
    vectors: np.ndarray,
    start: np.ndarray | None = None,
    perplexity: float = PERPLEXITY,
    exaggeration: float = EXAGGERATION,
) -> np.ndarray:
    """Return the places of the documents of unit `vectors`, a row each, as t-SNE gives them with `perplexity` and
    `exaggeration`: started from `start`, the places before, where it gives one (NaN where it does not: those start
    at the middle of their nearest placed ones), or else from the principal components. A map started from the one
    before keeps its arrangement: t-SNE draws it at its own scale, which `spread` makes the page's.
    """
    count = len(vectors)
    if count < 4:  # too few for t-SNE: in a row
        return np.array([[float(index), 0.0] for index in range(count)]).reshape(-1, 2)
    from openTSNE import TSNE  # heavy: in the process that draws alone

    before = started(vectors, start) if start is not None and np.isfinite(start).all(axis=1).any() else None
    drawing = TSNE(
        perplexity=min(perplexity, (count - 1) / 3),
        exaggeration=exaggeration,
        metric="cosine",
        neighbors="exact",
        initialization="pca" if before is None else before,
        early_exaggeration_iter=250 if before is None else 0,  # to gather the groups first: the map before has them
        n_jobs=THREADS,
        random_state=0,
    )
    return np.array(drawing.fit(vectors), dtype=float)


def whole(vectors: np.ndarray, start: np.ndarray | None = None) -> np.ndarray:
    """Return the places of all documents of the base, of unit `vectors`, started from `start` as `draw` takes it: drawn
    in groups, then pushed `apart` to GAP at the page's scale.
    """
    places = draw(vectors, start)
    return apart(places, GAP / scale_of(places))


def part(vectors: np.ndarray, start: np.ndarray) -> np.ndarray:
    """Return the places of a part of the base, such as a topic's documents, of unit `vectors`, laid out alone: drawn
    by t-SNE as it is, of their own vectors alone, started from their places on the whole map, `start` (NaN where one
    has none), so that the part keeps its arrangement there; then pushed `apart`.
    """
    return apart(draw(vectors, start, PART_PERPLEXITY, 1.0))


def apart(places: np.ndarray, least: float | None = None) -> np.ndarray:
    """Return `places` with no two closer than `least`, or else than APART of the usual distance of each to its
    nearest: documents that t-SNE lays on top of each other, such as two of nearly the same text, side by side, where
    each can be seen and pointed at. Each round moves the two of a pair too close half of what they lack each, in the
    line between them.
    """
    from scipy.spatial import cKDTree  # with openTSNE

    found = np.array(places, dtype=float)
    if len(found) < 2:
        return found
    if least is None:
        nearest = cKDTree(found).query(found, k=2)[0][:, 1]
        apart_now = nearest[nearest > 0]
        least = APART * float(np.median(apart_now)) if len(apart_now) else 1.0
    for _ in range(APART_ROUNDS):
        pairs = cKDTree(found).query_pairs(least * (1 - 1e-6), output_type="ndarray")
        if not len(pairs):
            break
        first, second = pairs[:, 0], pairs[:, 1]
        delta = found[first] - found[second]
        distance = np.linalg.norm(delta, axis=1)
        turn = np.arange(len(pairs)) * 2.399963  # two in the same place part each its own way
        way = np.where(
            (distance > 0)[:, None], delta / np.maximum(distance, 1e-300)[:, None], np.c_[np.cos(turn), np.sin(turn)]
        )
        push = way * ((least - distance) / 2)[:, None]
        moves = np.zeros_like(found)
        np.add.at(moves, first, push)
        np.add.at(moves, second, -push)
        found += moves
    return found


def started(vectors: np.ndarray, start: np.ndarray) -> np.ndarray:
    """Return where t-SNE starts: the places of `start`, and each document without one at the middle of the NEAREST
    placed documents nearest it in meaning.
    """
    placed = np.isfinite(start).all(axis=1)
    found = np.array(start, dtype=float)
    if not placed.all():
        nearest = np.argsort(-(vectors[~placed] @ vectors[placed].T), axis=1)[:, :NEAREST]
        found[~placed] = start[placed][nearest].mean(axis=1)
    return found


def scale_of(places: np.ndarray) -> float:
    """Return how many times as large as `places` the page draws them: see `spread`."""
    if not len(places):
        return 1.0
    rms = math.sqrt(float(((places - places.mean(axis=0)) ** 2).sum(axis=1).mean()))
    return SPACING * math.sqrt(len(places) / 2) / max(rms, 1e-12)


def spread(places: dict[str, tuple[float, float]]) -> dict[str, list[float]]:
    """Return `places` around 0, 0, spread as the page spreads documents: about SPACING apart, its root mean square
    distance from the middle that of as many documents on the page's spiral.
    """
    if not places:
        return {}
    points = np.array(list(places.values()), dtype=float)
    middle_x, middle_y = points.mean(axis=0).tolist()
    scale = scale_of(points)
    return {doc: [round((x - middle_x) * scale, 1), round((y - middle_y) * scale, 1)] for doc, (x, y) in places.items()}


def run(
    vectors: list[bytes], start: list[tuple[float, float] | None], alone: bool = False
) -> list[tuple[float, float]]:
    """Return the places of the documents whose head vectors are `vectors`, float32 bytes, started from their places
    before, `start` (None for a new one), drawn in a process of its own, at a low priority and on THREADS cores: the
    whole map, or with `alone`, a part laid out alone from its places on it (see `part`). Raises RuntimeError when it
    fails, subprocess.TimeoutExpired after DRAW_SECONDS.
    """
    found = np.stack([np.frombuffer(vector, dtype=np.float32) for vector in vectors]).astype(np.float64)
    found /= np.maximum(np.linalg.norm(found, axis=1, keepdims=True), 1e-12)
    before = np.array([place if place is not None else (np.nan, np.nan) for place in start], dtype=float)
    with tempfile.TemporaryDirectory(prefix="f9-ai-map-") as folder:
        source, target = Path(folder) / "heads.npz", Path(folder) / "places.npy"
        np.savez(source, vectors=found, start=before.reshape(-1, 2), alone=alone)
        done = subprocess.run(
            [sys.executable, "-m", "f9_ai.swarm.layout", str(source), str(target)],
            env={**os.environ, **dict.fromkeys(LIMITS, str(THREADS))},
            capture_output=True,
            text=True,
            timeout=DRAW_SECONDS,
            check=False,
        )
        if done.returncode != 0 or not target.is_file():
            raise RuntimeError(f"the drawing failed: {(done.stderr or done.stdout).strip()[-500:]}")
        places = np.load(target)
    return [(float(x), float(y)) for x, y in places]


def main(argv: list[str]) -> int:
    """Draw the map of the heads in file argv[0] and write the places to file argv[1]: the process that draws."""
    os.nice(NICE)
    source, target = argv
    with np.load(source) as data:
        vectors, start, alone = data["vectors"], data["start"], bool(data["alone"])
    if alone:
        np.save(target, part(vectors, start))
    else:
        np.save(target, whole(vectors, start if np.isfinite(start).all(axis=1).any() else None))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
