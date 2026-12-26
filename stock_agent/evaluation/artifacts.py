from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from stock_agent.evaluation.contracts import ArtifactRef, stable_json


class ArtifactStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def _path(self, digest: str) -> Path:
        return self.root / "sha256" / digest[:2] / digest[2:4] / digest

    def put_bytes(self, value: bytes, *, kind: str, mime_type: str) -> ArtifactRef:
        digest = hashlib.sha256(value).hexdigest()
        path = self._path(digest)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_bytes(value)
            temporary.replace(path)
        return ArtifactRef(
            sha256=digest,
            kind=kind,
            mime_type=mime_type,
            size_bytes=len(value),
        )

    def put_text(self, value: str, *, kind: str = "text") -> ArtifactRef:
        return self.put_bytes(
            value.encode("utf-8"), kind=kind, mime_type="text/plain; charset=utf-8"
        )

    def put_json(self, value: Any, *, kind: str = "json") -> ArtifactRef:
        payload = stable_json(value).encode("utf-8")
        return self.put_bytes(payload, kind=kind, mime_type="application/json")

    def get_bytes(self, reference: ArtifactRef | str) -> bytes:
        digest = reference.sha256 if isinstance(reference, ArtifactRef) else reference
        payload = self._path(digest).read_bytes()
        if hashlib.sha256(payload).hexdigest() != digest:
            raise ValueError(f"artifact hash mismatch: {digest}")
        return payload

    def get_text(self, reference: ArtifactRef | str) -> str:
        return self.get_bytes(reference).decode("utf-8")

    def get_json(self, reference: ArtifactRef | str) -> Any:
        return json.loads(self.get_text(reference))

    def verify(self, reference: ArtifactRef) -> bool:
        path = self._path(reference.sha256)
        if not path.exists() or path.stat().st_size != reference.size_bytes:
            return False
        return hashlib.sha256(path.read_bytes()).hexdigest() == reference.sha256
