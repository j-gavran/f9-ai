"""Progress logging on stderr, and raw streaming of the model output at debug level."""

import logging
import sys
from collections.abc import Callable

logger = logging.getLogger("f9_ai")
listeners: list[Callable[[str], None]] = []  # what else takes the raw model output, as it is written


def setup_logging(level: int) -> None:
    """Send `f9_ai` log records to stderr at `level`."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("[f9-ai] %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False


def stream(text: str) -> None:
    """Give raw model output to the listeners, and echo it to stderr when debug logging is on."""
    for listener in listeners:
        listener(text)
    if logger.isEnabledFor(logging.DEBUG):
        sys.stderr.write(text)
        sys.stderr.flush()
