"""Local content-addressed response cache."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def cache_key(base_url: str | None, request: dict) -> str:
    def compact(value):
        if isinstance(value, dict):
            return {k: compact(v) for k, v in value.items()}
        if isinstance(value, list):
            return [compact(v) for v in value]
        if isinstance(value, str) and value.startswith("data:image/"):
            return {"image_sha256": hashlib.sha256(value.encode()).hexdigest()}
        return value
    return fingerprint([base_url, compact(request)])


def atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False) as handle:
        pending = Path(handle.name)
        try:
            handle.write(text)
            handle.flush()
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


class ResponseCache:
    def __init__(self, path: Path, enabled: bool = True):
        self.path = path
        self.enabled = enabled

    def read(self, key: str) -> dict | None:
        if not self.enabled:
            return None
        try:
            entry = json.loads((self.path / f"{key}.json").read_text(encoding="utf-8"))
            if isinstance(entry, dict) and {"text", "tools", "model", "input_tokens", "output_tokens", "total_tokens"} <= entry.keys():
                return entry
        except (OSError, ValueError):
            pass
        return None

    def write(self, key: str, response: dict) -> None:
        if self.enabled:
            atomic_text(self.path / f"{key}.json", json.dumps(response, ensure_ascii=False))
