"""Small, single-flight MCP 2026-07-28 client for trusted local executables."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import subprocess
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal, final

from yawn_agent import (
    Invocation,
    Tool,
    ToolContext,
    ToolOutput,
    ToolSpec,
    Wait,
    parse_arguments,
)

__all__ = ["Stdio"]

_VERSION = "2026-07-28"
_META = {
    "io.modelcontextprotocol/protocolVersion": _VERSION,
    "io.modelcontextprotocol/clientInfo": {
        "name": "yawn-agent-mcp",
        "version": "0.1.0rc1",
    },
    "io.modelcontextprotocol/clientCapabilities": {},
}
_LIMIT = 65536


def _frame(message: dict) -> bytes:
    return json.dumps({"jsonrpc": "2.0", **message}, allow_nan=False).encode() + b"\n"


@final
class Stdio:
    """One host-owned server. No shell, inherited credentials, automatic restarts or retries."""

    def __init__(
        self,
        source: str,
        command: tuple[str, ...],
        *,
        cwd: Path,
        revision: str,
        allow: Mapping[str, Literal["read", "write"]],
        current: Callable[[str], Awaitable[bool]],
        timeout: float = 5.0,
    ):
        if (
            not re.fullmatch("[a-zA-Z0-9-]+", source)
            or not revision
            or not command
            or not Path(command[0]).is_absolute()
            or not Path(command[0]).is_file()
            or not cwd.is_absolute()
            or not cwd.is_dir()
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError(
                "Expected a trusted source, revision, command, directory and timeout"
            )
        if not allow or any(
            not re.fullmatch("[a-zA-Z0-9_.-]{1,128}", name)
            or kind not in ("read", "write")
            for name, kind in allow.items()
        ):
            raise ValueError("Classify each permitted tool as read or write")
        self._source = source
        self._command = tuple(command)
        self._cwd = cwd.resolve()
        self._revision = revision
        self._allow = dict(allow)
        self._current = current
        self._timeout = timeout
        self._lock = asyncio.Lock()
        self._id = 0
        self._process: asyncio.subprocess.Process | None = None

    @property
    def returncode(self) -> int | None:
        return self._process.returncode if self._process else None

    async def __aenter__(self) -> Stdio:
        if self._process:
            raise RuntimeError("Open a new stdio session")
        self._process = await asyncio.create_subprocess_exec(
            *self._command,
            cwd=self._cwd,
            env={k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=_LIMIT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            info = await self._request("server/discover", {})
            capabilities = info.get("capabilities")
            versions = info.get("supportedVersions")
            if not (
                isinstance(versions, list)
                and _VERSION in versions
                and isinstance(capabilities, dict)
                and isinstance(capabilities.get("tools"), dict)
            ):
                raise ValueError("Required MCP revision or tools capability missing")
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def close(self) -> None:
        process = self._process
        if not process or process.returncode is not None:
            return
        assert process.stdin
        process.stdin.close()

        async def finish() -> None:
            assert process.stdout
            while await process.stdout.read(8192):
                pass
            await process.wait()

        try:
            await asyncio.wait_for(finish(), 0.5)
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            with suppress(ProcessLookupError):
                process.kill()
            await finish()
            if isinstance(exc, asyncio.CancelledError):
                raise

    async def _request(
        self, method: str, params: dict, operation: str = ""
    ) -> dict[str, Any]:
        process = self._process
        if (
            not process
            or process.returncode is not None
            or not process.stdin
            or not process.stdout
        ):
            raise ConnectionError("MCP process unavailable")
        self._id += 1
        meta = dict(_META)
        if operation:
            meta["xyz.yawnelle/operationId"] = operation
        reader, writer = process.stdout, process.stdin

        async def exchange() -> dict:
            await writer.drain()
            line = await reader.readline()
            if not line.endswith(b"\n") or len(line) > _LIMIT:
                raise ValueError("Invalid MCP response frame")
            response = parse_arguments(line.decode("utf-8"))
            result = response.get("result")
            if (
                response.get("jsonrpc") != "2.0"
                or type(response.get("id")) is not int
                or response["id"] != self._id
                or "error" in response
                or not isinstance(result, dict)
                or result.get("resultType", "complete") != "complete"
            ):
                raise ValueError("Invalid or unsupported MCP response")
            return result

        try:
            writer.write(
                _frame(
                    {
                        "id": self._id,
                        "method": method,
                        "params": {**params, "_meta": meta},
                    }
                )
            )
            return await asyncio.wait_for(exchange(), self._timeout)
        except BaseException as exc:
            if method != "server/discover" and isinstance(
                exc, (asyncio.CancelledError, asyncio.TimeoutError)
            ):
                with suppress(OSError):
                    writer.write(
                        _frame(
                            {
                                "method": "notifications/cancelled",
                                "params": {"requestId": self._id},
                            }
                        )
                    )
            await self.close()
            raise

    async def _listing(self) -> dict[str, dict]:
        found = {}
        params = {}
        for _ in range(16):
            page = await self._request("tools/list", params)
            items = page.get("tools")
            if not isinstance(items, list):
                raise TypeError("Missing MCP tools")
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                    raise TypeError("Invalid MCP tool")
                name = item["name"]
                if name in found:
                    raise ValueError("Duplicate MCP tool name")
                if name in self._allow:
                    found[name] = item
            cursor = page.get("nextCursor")
            if cursor is None:
                return found
            if not isinstance(cursor, str) or not cursor:
                raise ValueError("Invalid MCP cursor")
            params = {"cursor": cursor}
        raise ValueError("MCP tool list exceeds page limit")

    async def tools(self) -> tuple[Tool, ...]:
        """Rediscover permitted tools. A stale definition cannot dispatch."""
        async with self._lock:
            listing = await self._listing()
            selected = []
            for name in self._allow:
                if name in listing and await self._current(name) is True:
                    selected.append(self._bind(name, listing[name]))
            return tuple(selected)

    def _bind(self, name: str, record: dict) -> Tool:
        writes = self._allow[name] == "write"
        schema = record.get("inputSchema")
        if (
            not isinstance(schema, dict)
            or schema.get("type") != "object"
            or schema.get("additionalProperties") is not False
            or "outputSchema" in record
        ):
            raise ValueError("Expected a closed input schema and text-only output")
        qualified = f"{self._source}__{name}"
        signature = json.dumps(
            [self._source, self._command, str(self._cwd), self._revision, record],
            sort_keys=True,
            allow_nan=False,
        )
        version = sha256(signature.encode()).hexdigest()

        def confirm(item: Invocation) -> Wait:
            args = json.dumps(item.arguments, ensure_ascii=False, sort_keys=True)
            return Wait("confirm", f"{qualified} {args}", version)

        async def execute(args: dict[str, object]) -> ToolOutput:
            values = args.copy()
            context = values.pop("_mcp")
            if not isinstance(context, ToolContext) or (
                writes and not context.operation_id
            ):
                raise ValueError("MCP tools require agent dispatch")
            sent = False
            try:
                async with self._lock:
                    fresh = (await self._listing()).get(name)
                    if (
                        fresh != record
                        or await self._current(name) is not True
                        or context.current is None
                        or not await context.current()
                    ):
                        return ToolOutput(
                            "Tool changed or no longer permitted.", status="denied"
                        )
                    sent = True
                    result = await self._request(
                        "tools/call",
                        {"name": name, "arguments": values},
                        context.operation_id,
                    )
                    blocks = result.get("content")
                    if (
                        result.get("isError", False) is not False
                        or "structuredContent" in result
                        or not isinstance(blocks, list)
                        or len(blocks) != 1
                        or not isinstance(blocks[0], dict)
                        or blocks[0].get("type") != "text"
                        or not isinstance(blocks[0].get("text"), str)
                    ):
                        raise ValueError("Unsupported tool result")
                    if await self._current(name) is not True:
                        return ToolOutput(
                            "Access revoked.", status="unknown" if writes else "denied"
                        )
                    return ToolOutput(blocks[0]["text"], cacheable=False)
            except (
                ValueError,
                TypeError,
                RecursionError,
                OSError,
                asyncio.TimeoutError,
            ):
                if sent and writes:
                    return ToolOutput(
                        "Verify the operation before continuing.", status="unknown"
                    )
                return ToolOutput("MCP request unavailable.", status="failed")

        return Tool(
            ToolSpec(qualified, f"Local {self._source} tool {name}", schema),
            execute,
            confirm=confirm if writes else None,
            context="_mcp",
            version=version,
        )
