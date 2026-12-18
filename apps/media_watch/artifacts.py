from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path, PurePosixPath
from typing import Protocol


class ArtifactStore(Protocol):
    """Small persistence seam used by media-watch domain stores."""

    def read_json(self, key: str) -> dict | None: ...

    def list_prefix(self, prefix: str) -> list[str]: ...

    def exists(self, key: str) -> bool: ...

    def write_once(self, key: str, data: bytes) -> None: ...

    def replace_atomic(self, key: str, data: bytes, *, expected_generation: int | str | None = None) -> int | str | None: ...


def json_bytes(payload: dict) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def _key(value: str) -> str:
    normalized = str(PurePosixPath(value))
    if normalized in {"", "."} or normalized.startswith("../") or "/../" in normalized:
        raise ValueError(f"invalid artifact key: {value!r}")
    return normalized.lstrip("/")


class FilesystemArtifactStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        return self.root / _key(key)

    def read_bytes(self, key: str) -> bytes | None:
        path = self._path(key)
        return path.read_bytes() if path.exists() else None

    def read_json(self, key: str) -> dict | None:
        data = self.read_bytes(key)
        return json.loads(data) if data is not None else None

    def read_json_with_generation(self, key: str) -> tuple[dict | None, str | None]:
        data = self.read_bytes(key)
        return (json.loads(data), hashlib.sha256(data).hexdigest()) if data is not None else (None, None)

    def list_prefix(self, prefix: str) -> list[str]:
        base = _key(prefix).rstrip("/")
        directory = self.root / base
        if directory.is_file():
            return [base]
        if not directory.exists():
            return []
        return sorted(path.relative_to(self.root).as_posix() for path in directory.rglob("*") if path.is_file())

    def exists(self, key: str) -> bool:
        return self._path(key).exists()

    def write_once(self, key: str, data: bytes) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            if path.read_bytes() != data:
                raise ValueError(f"immutable artifact collision at {path}")
            return
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                if path.read_bytes() != data:
                    raise ValueError(f"immutable artifact collision at {path}")
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    def replace_atomic(self, key: str, data: bytes, *, expected_generation: int | str | None = None) -> str:
        path = self._path(key)
        current = path.read_bytes() if path.exists() else None
        current_generation = hashlib.sha256(current).hexdigest() if current is not None else None
        if expected_generation is not None and current_generation != str(expected_generation):
            raise RuntimeError(f"artifact generation changed for {key}")
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
        return hashlib.sha256(data).hexdigest()


class GCSArtifactStore:
    """GCS-backed artifact store using object generations as CAS tokens."""

    def __init__(self, bucket: str, prefix: str = "") -> None:
        try:
            from google.cloud import storage
        except ImportError as exc:
            raise RuntimeError("google-cloud-storage is required for GCSArtifactStore") from exc
        self._client = storage.Client()
        self._bucket = self._client.bucket(bucket)
        self.prefix = _key(prefix).rstrip("/") if prefix else ""

    def _name(self, key: str) -> str:
        relative = _key(key)
        return f"{self.prefix}/{relative}" if self.prefix else relative

    def _blob(self, key: str):
        return self._bucket.blob(self._name(key))

    def read_bytes(self, key: str) -> bytes | None:
        blob = self._blob(key)
        try:
            return blob.download_as_bytes()
        except Exception as exc:
            from google.api_core.exceptions import NotFound
            if isinstance(exc, NotFound):
                return None
            raise

    def read_json(self, key: str) -> dict | None:
        data = self.read_bytes(key)
        return json.loads(data) if data is not None else None

    def read_json_with_generation(self, key: str) -> tuple[dict | None, int | None]:
        blob = self._blob(key)
        try:
            blob.reload()
        except Exception as exc:
            from google.api_core.exceptions import NotFound
            if isinstance(exc, NotFound):
                return None, 0
            raise
        generation = int(blob.generation)
        return json.loads(blob.download_as_bytes(if_generation_match=generation)), generation

    def list_prefix(self, prefix: str) -> list[str]:
        from google.api_core.exceptions import NotFound
        full_prefix = self._name(prefix).rstrip("/") + "/"
        names = []
        for blob in self._client.list_blobs(self._bucket, prefix=full_prefix):
            name = blob.name
            names.append(name[len(self.prefix) + 1:] if self.prefix else name)
        return sorted(names)

    def exists(self, key: str) -> bool:
        blob = self._blob(key)
        try:
            return bool(blob.exists())
        except Exception as exc:
            from google.api_core.exceptions import NotFound
            if isinstance(exc, NotFound):
                return False
            raise

    def write_once(self, key: str, data: bytes) -> None:
        blob = self._blob(key)
        try:
            blob.upload_from_string(data, content_type="application/json", if_generation_match=0)
            return
        except Exception as exc:
            from google.api_core.exceptions import PreconditionFailed
            if not isinstance(exc, PreconditionFailed):
                raise
        existing = blob.download_as_bytes()
        if existing != data:
            raise ValueError(f"immutable artifact collision at gs://{self._bucket.name}/{self._name(key)}")

    def replace_atomic(self, key: str, data: bytes, *, expected_generation: int | str | None = None) -> int:
        blob = self._blob(key)
        if expected_generation is None:
            try:
                blob.reload()
                expected_generation = int(blob.generation) if blob.generation is not None else 0
            except Exception as exc:
                from google.api_core.exceptions import NotFound
                if not isinstance(exc, NotFound):
                    raise
                expected_generation = 0
        blob.upload_from_string(data, content_type="application/json", if_generation_match=int(expected_generation))
        blob.reload()
        return int(blob.generation)
