from __future__ import annotations

import contextlib
import json
import re
from collections.abc import AsyncIterator
from contextvars import ContextVar
from importlib.resources import files
from typing import Final
from urllib.parse import quote

import httpx
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.types import CallToolResult, TextContent, Tool
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

_AUTHORIZATION: Final[ContextVar[str | None]] = ContextVar("google_docs_authorization", default=None)
_BEARER: Final = re.compile(r"Bearer +([A-Za-z0-9\-._~+/]+=*)", re.IGNORECASE)
_GET: Final = "google_docs_get_document"
_BATCH_UPDATE: Final = "google_docs_batch_update_document"
_PACKAGE_FILES: Final = files("google_docs_mcp")
_READ_DESCRIPTION: Final = _PACKAGE_FILES.joinpath("read_description.txt").read_text(encoding="utf-8").strip()
_UPDATE_DESCRIPTION: Final = _PACKAGE_FILES.joinpath("update_description.txt").read_text(encoding="utf-8").strip()


def _token() -> str | None:
    header: Final = _AUTHORIZATION.get()
    match: Final = _BEARER.fullmatch(header) if header else None
    return match.group(1) if match else None


def _redact(value: object, token: str) -> object:
    if isinstance(value, str):
        return value.replace(token, "[REDACTED]")
    if isinstance(value, list):
        return [_redact(item, token) for item in value]
    if isinstance(value, dict):
        return {key.replace(token, "[REDACTED]"): _redact(item, token) for key, item in value.items()}
    return value


def _result(text: str, *, error: bool = False) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], isError=error)


def _document_url(document_id: str) -> str:
    encoded: Final = quote(document_id, safe="")
    segment: Final = encoded.replace(".", "%2E") if encoded in {".", ".."} else encoded
    return f"https://docs.googleapis.com/v1/documents/{segment}"


class CaptureAuthorization:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        context: Final = _AUTHORIZATION.set(Request(scope).headers.get("authorization"))
        try:
            await self.app(scope, receive, send)
        finally:
            _AUTHORIZATION.reset(context)


def build_server(transport: httpx.AsyncBaseTransport | None = None) -> Server:
    server: Final = Server("google-docs", version="0.1.0")

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return [
            Tool(
                name=_GET,
                description=_READ_DESCRIPTION,
                inputSchema={
                    "type": "object",
                    "properties": {"document_id": {"type": "string"}},
                    "required": ["document_id"],
                    "additionalProperties": False,
                },
            ),
            Tool(
                name=_BATCH_UPDATE,
                description=_UPDATE_DESCRIPTION,
                inputSchema={
                    "type": "object",
                    "properties": {
                        "document_id": {"type": "string"},
                        "requests": {"type": "array", "items": {"type": "object"}},
                        "write_control": {"type": "object"},
                    },
                    "required": ["document_id", "requests"],
                    "additionalProperties": False,
                },
            ),
        ]

    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict[str, object]) -> CallToolResult:
        token: Final = _token()
        if token is None:
            return _result("A Google access token is required in the Authorization bearer header.", error=True)
        if name not in {_GET, _BATCH_UPDATE}:
            return _result("Unknown tool.", error=True)

        allowed: Final = {"document_id"} if name == _GET else {"document_id", "requests", "write_control"}
        document_id: Final = arguments.get("document_id")
        if not isinstance(document_id, str) or arguments.keys() - allowed:
            return _result("Invalid tool arguments.", error=True)
        if name == _BATCH_UPDATE:
            requests: Final = arguments.get("requests")
            if not isinstance(requests, list) or any(not isinstance(item, dict) for item in requests):
                return _result("Invalid tool arguments.", error=True)
            if "write_control" in arguments and not isinstance(arguments["write_control"], dict):
                return _result("Invalid tool arguments.", error=True)
        url: Final = _document_url(document_id)
        headers: Final = {"Authorization": f"Bearer {token}"}
        try:
            async with httpx.AsyncClient(transport=transport) as client:
                if name == _GET:
                    response = await client.get(url, headers=headers, params={"includeTabsContent": "true"})
                else:
                    body: Final = {
                        "requests": arguments["requests"],
                        **({"writeControl": arguments["write_control"]} if "write_control" in arguments else {}),
                    }
                    response = await client.post(f"{url}:batchUpdate", headers=headers, json=body)
        except httpx.RequestError:
            return _result("Google Docs request failed.", error=True)

        try:
            data: Final = response.json()
        except ValueError:
            return _result(f"Google Docs returned an invalid JSON response (HTTP {response.status_code}).", error=True)
        if not response.is_success:
            text: Final = json.dumps(_redact(data, token), ensure_ascii=False)
            return _result(f"Google Docs API error (HTTP {response.status_code}): {text}", error=True)
        return _result(json.dumps(data, ensure_ascii=False))

    return server


class McpEndpoint:
    def __init__(self, manager: StreamableHTTPSessionManager) -> None:
        self.manager = manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.manager.handle_request(scope, receive, send)


def build_app(transport: httpx.AsyncBaseTransport | None = None) -> Starlette:
    manager: Final = StreamableHTTPSessionManager(app=build_server(transport), stateless=True, json_response=True)

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        async with manager.run():
            yield

    application: Final = Starlette(
        routes=[Route("/mcp", McpEndpoint(manager), methods=["GET", "POST", "DELETE"])],
        lifespan=lifespan,
    )
    application.add_middleware(CaptureAuthorization)
    return application


app: Final = build_app()
