"""Content-addressed originals, independent of the registry database."""

import hashlib
import os
import re
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Protocol

from backend.documents.errors import DocumentError


class OriginalStorage(Protocol):
    def put(self, data: bytes, digest: str) -> str: ...
    def read(self, key: str, digest: str, size: int) -> bytes: ...


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class LocalOriginalStorage:
    def __init__(self, root: Path):
        self.root = root.resolve()

    def _path(self, key: str, digest: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{64}", digest) or key != f"{digest}.docx":
            raise DocumentError("reference_integrity", "Некорректная ссылка на оригинал.", 500)
        path = self.root / key
        if path.is_symlink() or path.resolve().parent != self.root:
            raise DocumentError("reference_integrity", "Некорректный путь к оригиналу.", 500)
        return path

    def put(self, data: bytes, digest: str) -> str:
        key = f"{digest}.docx"
        path = self._path(key, digest)
        if sha256(data) != digest:
            raise DocumentError("reference_integrity", "Хеш загруженного оригинала не совпадает.", 500)
        temp = None
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            # A hard link publishes a complete file exclusively. A concurrent
            # writer can win, but neither writer replaces the other's file.
            with tempfile.NamedTemporaryFile(dir=self.root, prefix=".upload-", delete=False) as stream:
                temp = Path(stream.name)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temp, path)
            except FileExistsError:
                self.read(key, digest, len(data))
            if hasattr(os, "O_DIRECTORY"):
                directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except OSError as exc:
            raise DocumentError("reference_storage_failed", "Не удалось сохранить оригинал.", 500) from exc
        finally:
            if temp is not None:
                with suppress(OSError):
                    temp.unlink(missing_ok=True)
        return key

    def read(self, key: str, digest: str, size: int) -> bytes:
        path = self._path(key, digest)
        try:
            with path.open("rb") as stream:
                data = stream.read(size + 1)
        except OSError as exc:
            raise DocumentError("reference_integrity", "Оригинал недоступен.", 500) from exc
        if len(data) != size or sha256(data) != digest:
            raise DocumentError("reference_integrity", "Размер или хеш оригинала не совпадает.", 500)
        return data
