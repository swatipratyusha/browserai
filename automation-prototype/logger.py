"""Simple append-only logger for prototype runs."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
import json

LOG_FILE = Path(__file__).resolve().parent / "logs" / "pipeline.log"
LOG_FILE.parent.mkdir(exist_ok=True)


def log_event(event: str, **data: Any) -> None:
    timestamp = datetime.utcnow().isoformat() + "Z"
    payload = {"timestamp": timestamp, "event": event, **data}
    with LOG_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False) + "\n")