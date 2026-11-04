"""Progress logging on stderr, and raw streaming of the model output at debug level."""

import logging
import sys

logger = logging.getLogger("local_agents")


def setup_logging(level: int) -> None:
    """Send `local_agents` log records to stderr at `level`."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("[agent] %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False


def stream(text: str) -> None:
    """Echo raw model output to stderr when debug logging is on."""
    if logger.isEnabledFor(logging.DEBUG):
        sys.stderr.write(text)
        sys.stderr.flush()
