"""Optional local storage for a single authorized, versioned result set.

The host owns a private directory and serializes writers. Hold one set per
owner and resource version. Reopen it with the same scope on recovery.
"""

from __future__ import annotations

import json
import math
import mmap
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from hashlib import sha256
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from .tools import run_blocking

if TYPE_CHECKING:
    from pathlib import Path

    from .tools import Invocation, ToolOutput

_STRIDE = 256


def _identity(path: Path) -> list[int]:
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


class Results:
    """Store UTF-8 text and project only an opaque handle into agent history.

    Bind both `session(scope=results.scope, current=results.current)` and
    `Agent(project=results.project)`. The scope includes a fresh generation
    after deletion. The authorization callback must check live ownership,
    project membership and the current resource version.
    """

    def __init__(
        self,
        directory: Path,
        *,
        owner: str,
        version: str,
        expires: float,
        allowed: Callable[[], bool],
        threshold: int = 2048,
    ):
        if not owner or not version or not math.isfinite(expires) or threshold < 1:
            raise ValueError(
                "Expected an owner, version, expiry and positive threshold"
            )
        self._allowed = allowed
        if allowed() is not True or expires <= time.time():
            raise PermissionError("Result unavailable")
        directory = directory.resolve()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._manifest = directory / "index.json"
        key = sha256(json.dumps([owner, version]).encode()).hexdigest()
        self._index: dict[str, Any]
        if self._manifest.exists():
            self._index = json.loads(self._manifest.read_text(encoding="utf-8"))
            if self._index.get("owner") != key or self._index.get("format") != 1:
                raise PermissionError("Result unavailable")
        else:
            self._index = {
                "format": 1,
                "owner": key,
                "id": uuid4().hex,
                "expires": expires,
                "files": {},
            }
            with self._manifest.open("x", encoding="utf-8") as writer:
                json.dump(self._index, writer)
        self._generation = _identity(self._manifest)
        self.scope = self._index["id"]
        self._expires = min(expires, self._index["expires"])
        self._threshold = threshold
        self.reads = 0
        self._require()

    def _path(self, ref: str) -> Path:
        if not re.fullmatch("[a-f0-9]{32}", ref):
            raise PermissionError("Result unavailable")
        return self._manifest.parent / ref

    def _live(self) -> bool:
        if self._allowed() is not True or time.time() >= self._expires:
            return False
        try:
            return self._generation == _identity(self._manifest) and all(
                item["identity"] == _identity(self._path(ref))
                for ref, item in self._index["files"].items()
            )
        except OSError:
            return False

    def _require(self) -> None:
        if not self._live():
            raise PermissionError("Result unavailable")

    async def current(self) -> bool:
        """Also guards already projected excerpts, cache hits and continuations."""
        return self._live()

    def clear(self) -> None:
        """Host erasure, including after revocation. Never delete a newer generation."""
        if self._generation != _identity(self._manifest):
            raise PermissionError("Result replaced")
        for ref in self._index["files"]:
            self._path(ref).unlink(missing_ok=True)
        self._manifest.unlink()

    @staticmethod
    def _write(path: Path, text: str, offsets: list[int]) -> None:
        lines = 0
        with path.open("xb") as stream:
            for i in range(0, len(text), 65536):
                data = text[i : i + 65536].encode("utf-8")
                base = stream.tell()
                for newline in re.finditer(b"\n", data):
                    lines += 1
                    if lines % _STRIDE == 0:
                        offsets.append(base + newline.end())
                stream.write(data)

    @contextmanager
    def _saving(self) -> Iterator[tuple[Path, list[int]]]:
        """Keep permission checks and index publication on the caller's thread."""
        self._require()
        ref = uuid4().hex
        path = self._path(ref)
        pending = self._manifest.with_suffix(f".{ref}")
        offsets = [0]
        try:
            yield path, offsets
            self._require()
            self._index["files"][ref] = {
                "identity": _identity(path),
                "offsets": offsets,
            }
            with pending.open("x", encoding="utf-8") as writer:
                json.dump(self._index, writer)
            pending.replace(self._manifest)
        except BaseException:
            self._index["files"].pop(ref, None)
            pending.unlink(missing_ok=True)
            path.unlink(missing_ok=True)
            raise
        self._generation = _identity(self._manifest)

    def save(self, text: str) -> str:
        with self._saving() as (path, offsets):
            self._write(path, text, offsets)
        return path.name

    async def project(self, item: Invocation, result: ToolOutput) -> str:
        """Keep small outputs unchanged. Never shorten a failure into a success."""
        if len(result.content) <= self._threshold:
            return result.content
        with self._saving() as (path, offsets):
            await run_blocking(self._write, path, result.content, offsets)
        summary = {
            "ref": path.name,
            "chars": len(result.content),
            "tool": item.call.name,
        }
        if result.status != "success":
            summary["status"] = result.status
        return json.dumps(summary)

    def query(
        self,
        ref: str,
        keyword: str = "",
        start: int = 1,
        end: int | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Read matching lines of untrusted material. Bounds are inclusive. Use next as start."""
        self._require()
        if ref not in self._index["files"]:
            raise PermissionError("Result unavailable")
        if (
            start < 1
            or (end is not None and end < start)
            or not 1 <= limit <= 50
            or len(keyword) > 128
            or "\n" in keyword
        ):
            raise ValueError("Invalid result range or keyword")
        data = self._index["files"][ref]
        block = (start - 1) // _STRIDE
        lines = []
        page: dict[str, Any] = {"lines": lines, "next": None}
        size = data["identity"][2]
        if not size or block >= len(data["offsets"]):
            return page
        needle = keyword.encode("utf-8")
        number = block * _STRIDE + 1
        pos = data["offsets"][block]
        with (
            self._path(ref).open("rb") as stream,
            mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as source,
        ):
            self.reads += 1
            while pos < size and (end is None or number <= end):
                if len(lines) == limit:
                    page["next"] = number
                    break
                # A sparse block starts on a complete line. Skip absent
                # keywords in C without walking every unrelated line in Python.
                if (
                    needle
                    and (number - 1) % _STRIDE == 0
                    and (end is None or end - number >= _STRIDE)
                ):
                    block = (number - 1) // _STRIDE + 1
                    offsets = data["offsets"]
                    boundary = offsets[block] if block < len(offsets) else size
                    if source.find(needle, pos, boundary) < 0:
                        pos = boundary
                        number += _STRIDE
                        continue
                stop = source.find(b"\n", pos)
                if stop == -1:
                    stop = size
                if number >= start and (hit := source.find(needle, pos, stop)) >= 0:
                    left = min(max(pos, hit - 128), max(pos, stop - 1024))
                    right = min(stop, left + 1024)
                    text = (
                        source[left:right].decode("utf-8", "ignore").removesuffix("\r")
                    )
                    row = {"number": number, "text": text}
                    if left != pos or right != stop:
                        row["truncated"] = True
                    lines.append(row)
                pos = stop + 1
                number += 1
        self._require()
        return page
