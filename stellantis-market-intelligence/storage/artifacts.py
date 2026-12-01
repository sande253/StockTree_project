"""Coordinate atomic JSON publication with readers in the single app process."""

import json
import logging
import os
import threading
import time
from pathlib import Path
from uuid import uuid4

_LOCK = threading.RLock()
logger = logging.getLogger(__name__)


def write_json(path: Path, payload: dict) -> None:
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
            for attempt in range(5):
                try:
                    temporary.replace(path)
                    break
                except PermissionError as exc:
                    if os.name != "nt" or getattr(exc, "winerror", None) not in {5, 32, 33} or attempt == 4:
                        raise
                    logger.warning("Atomic report replacement temporarily blocked; retrying %s", path)
                    time.sleep(0.02 * (attempt + 1))
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not remove temporary report %s", temporary, exc_info=True)


def read_json(path: Path) -> dict:
    with _LOCK:
        return json.loads(path.read_text(encoding="utf-8"))