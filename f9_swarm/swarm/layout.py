"""The map of meaning of the knowledge base: where each document lies, so that documents close in meaning lie close.

t-SNE of the documents' head vectors, by their cosine, which keeps each document's nearest neighbours near it far
better than a layout of forces on a few of them: measured on 2701 documents, 47% of each one's ten nearest stay among
its ten nearest on the map, and 85% of its neighbours there share a topic with it, where the force layout kept 11%
and 33%. It starts from the map before, so that the map changes little as documents come and go, or the first time
from the documents' principal components. It runs in a process of its own, at a low priority and on a few cores, so
that the daemon serves on meanwhile; the website draws the places it gives, the same for everyone.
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
PERPLEXITY = 30.0  # about how many neighbours each document holds close: t-SNE's usual
SPACING = 30.0  # the scale of the map the page draws, as its own layout spreads documents around its middle
NEAREST = 5  # placed documents at whose middle a new one starts
DRAW_SECONDS = 900.0  # at most, for a drawing: 30000 documents take about 30 s on 32 cores
LIMITS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")


def draw(vectors: np.ndarray, start: np.ndarray | None = None) -> np.ndarray:
    """Return the places of the documents of unit `vectors`, a row each, as t-SNE gives them: started from `start`,
    the places before, where it gives one (NaN where it does not: those start at the middle of their nearest placed
    ones), or else from the principal components. A map started from the one before keeps its arrangement: t-SNE
    draws it at its own scale, which `spread` makes the page's.
    """
    count = len(vectors)
    if count < 4:  # too few for t-SNE: in a row
        return np.array([[float(index), 0.0] for index in range(count)]).reshape(-1, 2)
    from sklearn.manifold import TSNE  # heavy: in the process that draws alone

    init = started(vectors, start) if start is not None and np.isfinite(start).all(axis=1).any() else "pca"
    return np.asarray(
        TSNE(
            n_components=2, metric="cosine", init=init, perplexity=min(PERPLEXITY, (count - 1) / 3), random_state=0
        ).fit_transform(vectors),
        dtype=float,
    )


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


def spread(places: dict[str, tuple[float, float]]) -> dict[str, list[float]]:
    """Return `places` around 0, 0, spread as the page spreads documents: about SPACING apart, its root mean square
    distance from the middle that of as many documents on the page's spiral.
    """
    if not places:
        return {}
    count = len(places)
    middle_x = sum(x for x, _ in places.values()) / count
    middle_y = sum(y for _, y in places.values()) / count
    rms = math.sqrt(sum((x - middle_x) ** 2 + (y - middle_y) ** 2 for x, y in places.values()) / count)
    scale = SPACING * math.sqrt(count / 2) / max(rms, 1e-12)
    return {doc: [round((x - middle_x) * scale, 1), round((y - middle_y) * scale, 1)] for doc, (x, y) in places.items()}


def run(vectors: list[bytes], start: list[tuple[float, float] | None]) -> list[tuple[float, float]]:
    """Return the places of the documents whose head vectors are `vectors`, float32 bytes, started from their places
    before, `start` (None for a new one), drawn in a process of its own, at a low priority and on THREADS cores.
    Raises RuntimeError when it fails, subprocess.TimeoutExpired after DRAW_SECONDS.
    """
    found = np.stack([np.frombuffer(vector, dtype=np.float32) for vector in vectors]).astype(np.float64)
    found /= np.maximum(np.linalg.norm(found, axis=1, keepdims=True), 1e-12)
    before = np.array([place if place is not None else (np.nan, np.nan) for place in start], dtype=float)
    with tempfile.TemporaryDirectory(prefix="f9-swarm-map-") as folder:
        source, target = Path(folder) / "heads.npz", Path(folder) / "places.npy"
        np.savez(source, vectors=found, start=before.reshape(-1, 2))
        done = subprocess.run(
            [sys.executable, "-m", "f9_swarm.swarm.layout", str(source), str(target)],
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
        vectors, start = data["vectors"], data["start"]
    np.save(target, draw(vectors, start if np.isfinite(start).all(axis=1).any() else None))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
