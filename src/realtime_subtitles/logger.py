"""Small logging helper: one log file per run (DEBUG+) in <project>/logs.

The console stays quiet (the server prints only on/off); ARIA_VERBOSE=1 shows INFO+ there too.
"""
import logging
import os
import sys
import time
from pathlib import Path

LOG_DIR = Path(__file__).resolve().parents[2] / "logs"
_logger = None


class _FileHandler(logging.Handler):
    """Appends and flushes every line (nothing is lost if the process is killed)."""

    def __init__(self, file_path: Path) -> None:
        super().__init__(logging.DEBUG)
        self.file_path = Path(file_path)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            with open(self.file_path, "a", encoding="utf-8") as f:
                f.write(self.format(record) + "\n")
        except Exception:
            self.handleError(record)


def get_logger() -> logging.Logger:
    global _logger
    if _logger is not None:
        return _logger
    _logger = logging.getLogger("ARIA")
    _logger.setLevel(logging.DEBUG)
    if not _logger.handlers:
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
        console = logging.StreamHandler(sys.stdout)
        console.setLevel(logging.INFO if os.environ.get("ARIA_VERBOSE") == "1" else logging.CRITICAL + 1)
        console.setFormatter(fmt)
        _logger.addHandler(console)
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            fh = _FileHandler(LOG_DIR / f"detail_{time.strftime('%Y%m%d_%H%M%S')}.log")
            fh.setFormatter(fmt)
            _logger.addHandler(fh)
        except OSError:
            pass
    return _logger


def debug(msg, *a, **k):
    get_logger().debug(msg, *a, **k)


def info(msg, *a, **k):
    get_logger().info(msg, *a, **k)


def warning(msg, *a, **k):
    get_logger().warning(msg, *a, **k)


def error(msg, *a, **k):
    get_logger().error(msg, *a, **k)


def exception(msg, *a, **k):
    get_logger().exception(msg, *a, **k)
