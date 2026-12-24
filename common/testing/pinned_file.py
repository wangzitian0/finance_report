"""A public file that a measurement names by address and SHA-256. It is downloaded once and never committed."""

from __future__ import annotations

import hashlib
import os
import tempfile
import time
from pathlib import Path

import httpx

CACHE = Path.home() / ".cache" / "finance_report" / "files_to_report"
ATTEMPTS = 3


def fetch(
    url: str,
    sha256: str,
    cache: Path = CACHE,
    *,
    transport: httpx.BaseTransport | None = None,
    pause: float = 2.0,
) -> bytes:
    """The pinned file, from the machine if it is there. Another file at the address is refused."""
    path = cache / sha256
    if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == sha256:
        return path.read_bytes()
    with httpx.Client(transport=transport, timeout=60, follow_redirects=True) as client:
        for attempt in range(ATTEMPTS):
            try:
                response = client.get(url)
                response.raise_for_status()
                break
            except httpx.HTTPError:
                if attempt == ATTEMPTS - 1:
                    raise
                time.sleep(pause)
    served = hashlib.sha256(response.content).hexdigest()
    if served != sha256:
        raise ValueError(
            f"{url} is not the pinned file any more: {served}, not {sha256}"
        )
    cache.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=cache)
    with os.fdopen(handle, "wb") as sink:
        sink.write(response.content)
    os.replace(temporary, path)
    return response.content
