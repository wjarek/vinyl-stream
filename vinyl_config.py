"""Local settings shared by the monitor, output selector, and installer."""

import json
import math
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_CONFIG = "/etc/vinyl-stream/config.json"
ACCOUNT = re.compile(r"[a-zA-Z_][a-zA-Z0-9_.-]*")


@dataclass(frozen=True)
class Config:
    service_user: str
    fifo_group: str
    capture_device: str
    fifo_path: str
    owntone_api: str
    output_ids: tuple[str, ...]
    start_db: float = -65
    stop_db: float = -75

    @classmethod
    def load(cls, path=DEFAULT_CONFIG):
        with open(path, encoding="utf-8") as file:
            data = json.load(file)
        if not isinstance(data, dict):
            raise ValueError("The configuration must be a JSON object")
        settings = cls(**data)

        for name in ("service_user", "fifo_group", "capture_device", "fifo_path", "owntone_api"):
            value = getattr(settings, name)
            if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
                raise ValueError(f"{name} must be a nonempty string without control characters")
        if settings.service_user == "root" or not ACCOUNT.fullmatch(settings.service_user):
            raise ValueError("service_user must be a non-root Linux account name")
        if not ACCOUNT.fullmatch(settings.fifo_group):
            raise ValueError("fifo_group must be a Linux group name")
        fifo = Path(settings.fifo_path)
        if not fifo.is_absolute() or fifo.name.startswith((".", "_")) or not fifo.name:
            raise ValueError("fifo_path must be an absolute OwnTone library path to a visible FIFO")
        base = settings.owntone_api.rstrip("/")
        url = urlsplit(base)
        if (url.scheme != "http" or url.hostname not in ("localhost", "127.0.0.1", "::1")
                or url.username is not None or url.path != "/api" or url.query or url.fragment):
            raise ValueError("owntone_api must be a local HTTP URL ending in /api")
        if url.port is not None and not 1 <= url.port <= 65535:
            raise ValueError("owntone_api port must be between 1 and 65535")
        ids = settings.output_ids
        if (not isinstance(ids, list) or not ids
                or any(not isinstance(item, str) or not re.fullmatch(r"[0-9]{1,20}", item)
                       or str(int(item)) != item or int(item) >= 2**64 for item in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError("output_ids must contain unique OwnTone IDs as JSON strings")
        for level in (settings.start_db, settings.stop_db):
            if type(level) not in (int, float) or not -200 <= level <= 0 or not math.isfinite(level):
                raise ValueError("Audio thresholds must be between -200 and 0 dBFS")
        if settings.stop_db >= settings.start_db:
            raise ValueError("stop_db must be lower than start_db")
        return cls(**{**data, "owntone_api": base, "output_ids": tuple(ids)})


def load_config(path=DEFAULT_CONFIG):
    try:
        return Config.load(path)
    except (OSError, TypeError, ValueError) as error:
        raise SystemExit(f"Invalid vinyl-stream config {path}: {error}") from error


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python3 vinyl_config.py CONFIG")
    config = load_config(sys.argv[1])
    print(config.service_user)
    print(config.fifo_group)
    print(config.fifo_path)
