from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Final
from urllib.parse import quote

import httpx
import pytest

from google_docs_mcp.server import build_app


@asynccontextmanager
async def client_for(handler: Callable[[httpx.Request], httpx.Response]) -> AsyncIterator[httpx.AsyncClient]:
    app: Final = build_app(httpx.MockTransport(handler))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client


async def rpc(
    client: httpx.AsyncClient,
    method: str,
    params: dict[str, object] | None = None,
    authorization: str | None = None,
) -> dict[str, object]:
    headers: Final = {
        "Accept": "application/json, text/event-stream",
        **({"Authorization": authorization} if authorization is not None else {}),
    }
    response: Final = await client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )
    assert response.status_code == 200
    result: Final = response.json()
    assert "error" not in result
    return result["result"]


async def call(
    client: httpx.AsyncClient, name: str, arguments: dict[str, object], authorization: str | None = None
) -> dict[str, object]:
    return await rpc(client, "tools/call", {"name": name, "arguments": arguments}, authorization)


def body(result: dict[str, object]) -> object:
    return json.loads(result["content"][0]["text"])


@pytest.mark.asyncio
async def test_discovery_without_auth_and_missing_or_invalid_tokens_fail_closed() -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("Unauthenticated call reached Google Docs")

    async with client_for(unexpected) as client:
        initialization: Final = await rpc(
            client,
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "1"},
            },
        )
        assert initialization["serverInfo"]["name"] == "google-docs"
        tools: Final = (await rpc(client, "tools/list"))["tools"]
        assert {tool["name"] for tool in tools} == {
            "google_docs_get_document",
            "google_docs_batch_update_document",
        }
        assert {tool["name"]: tool["inputSchema"]["required"] for tool in tools} == {
            "google_docs_get_document": ["document_id"],
            "google_docs_batch_update_document": ["document_id", "requests"],
        }
        descriptions: Final = {tool["name"]: tool["description"] for tool in tools}
        assert "structural information" in descriptions["google_docs_get_document"]
        assert "All document tabs" in descriptions["google_docs_get_document"]
        update_description: Final = descriptions["google_docs_batch_update_document"]
        assert all(name in update_description for name in ("replaceAllText", "insertText", "updateTextStyle", "insertComment"))
        assert "first valid insertion index in the body is 1" in update_description
        assert "`startIndex` (integer, required)" in update_description
        assert "`endIndex` (integer, required)" in update_description
        assert "`sectionType` (string, output-only)" in update_description
        assert "`google_docs_get_document`" in update_description
        header_description: Final = update_description.split("`createHeader`:", 1)[1].split("`createFooter`:", 1)[0]
        assert '"FIRST_PAGE"' not in header_description
        for authorization in (None, "Basic abc", "Bearer", "Bearer ", "Bearer x y", "Bearer x\t"):
            result: Final = await call(client, "google_docs_get_document", {"document_id": "doc"}, authorization)
            assert result["isError"] is True
            assert "access token" in result["content"][0]["text"]
        result: Final = await call(
            client, "google_docs_batch_update_document", {"document_id": "doc", "requests": []}
        )
        assert result["isError"] is True


@pytest.mark.asyncio
async def test_get_forwards_token_and_safely_encodes_document_id() -> None:
    document_id: Final = "folder/../doc ?#%é"
    document: Final = {"documentId": document_id, "tabs": [{"documentTab": {"body": {"content": ["user-token"]}}}]}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "docs.googleapis.com"
        assert request.url.raw_path == (
            f"/v1/documents/{quote(document_id, safe='')}?includeTabsContent=true".encode()
        )
        assert request.headers["authorization"] == "Bearer user-token"
        return httpx.Response(200, json=document)

    async with client_for(handler) as client:
        result: Final = await call(
            client, "google_docs_get_document", {"document_id": document_id}, "Bearer user-token"
        )
        assert not result.get("isError", False)
        assert body(result) == document


@pytest.mark.asyncio
@pytest.mark.parametrize("document_id", [".", "..", "../another", "a/b", "a?fields=title", "a#fragment"])
async def test_document_id_cannot_change_api_path(document_id: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        expected: Final = quote(document_id, safe="")
        segment: Final = expected.replace(".", "%2E") if expected in {".", ".."} else expected
        assert request.url.raw_path == f"/v1/documents/{segment}?includeTabsContent=true".encode()
        return httpx.Response(200, json={"documentId": document_id})

    async with client_for(handler) as client:
        result: Final = await call(client, "google_docs_get_document", {"document_id": document_id}, "Bearer token")
        assert body(result) == {"documentId": document_id}


@pytest.mark.asyncio
@pytest.mark.parametrize("write_control", [None, {"requiredRevisionId": "rev-1", "futureField": {"nested": [1, True]}}])
async def test_batch_update_preserves_arbitrary_request_json(write_control: dict[str, object] | None) -> None:
    requests: Final = [
        {"insertText": {"location": {"index": 1, "tabId": "tab-1"}, "text": "hello"}},
        {"futureOperation": {"nested": [{"value": None}, 0, False, ["x"]]}},
    ]
    api_response: Final = {"documentId": "doc", "replies": [{}, {"futureReply": {"ok": True}}]}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.raw_path == b"/v1/documents/doc:batchUpdate"
        assert request.headers["authorization"] == "Bearer update-token"
        assert json.loads(request.content) == {
            "requests": requests,
            **({"writeControl": write_control} if write_control is not None else {}),
        }
        return httpx.Response(200, json=api_response)

    arguments: Final = {
        "document_id": "doc",
        "requests": requests,
        **({"write_control": write_control} if write_control is not None else {}),
    }
    async with client_for(handler) as client:
        result: Final = await call(client, "google_docs_batch_update_document", arguments, "Bearer update-token")
        assert not result.get("isError", False)
        assert body(result) == api_response


@pytest.mark.asyncio
async def test_concurrent_requests_use_only_their_own_bearer_tokens() -> None:
    started: Final = asyncio.Event()
    both_started: Final = asyncio.Event()
    seen: Final = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers["authorization"]))
        if len(seen) == 2:
            both_started.set()
        started.set()
        await asyncio.wait_for(both_started.wait(), 2)
        return httpx.Response(200, json={"documentId": request.url.path.rsplit("/", 1)[-1]})

    app: Final = build_app(httpx.MockTransport(handler))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            first: Final = asyncio.create_task(
                call(client, "google_docs_get_document", {"document_id": "first"}, "Bearer token-one")
            )
            await asyncio.wait_for(started.wait(), 2)
            second: Final = asyncio.create_task(
                call(client, "google_docs_get_document", {"document_id": "second"}, "Bearer token-two")
            )
            results: Final = await asyncio.gather(first, second)
            unauthenticated: Final = await call(client, "google_docs_get_document", {"document_id": "first"})
            assert unauthenticated["isError"] is True
    assert {body(result)["documentId"] for result in results} == {"first", "second"}
    assert set(seen) == {
        ("/v1/documents/first", "Bearer token-one"),
        ("/v1/documents/second", "Bearer token-two"),
    }


@pytest.mark.asyncio
async def test_google_error_is_an_mcp_error_and_never_exposes_the_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "denied secret-token"}},
        )

    async with client_for(handler) as client:
        result: Final = await call(client, "google_docs_get_document", {"document_id": "doc"}, "Bearer secret-token")
        assert result["isError"] is True
        text: Final = result["content"][0]["text"]
        assert "403" in text and "PERMISSION_DENIED" in text
        assert "secret-token" not in text
        assert "[REDACTED]" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["network", "non-json"])
async def test_transport_and_invalid_api_responses_are_tool_errors(failure: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if failure == "network":
            raise httpx.ConnectError("secret-token", request=request)
        return httpx.Response(502, text="secret-token")

    async with client_for(handler) as client:
        result: Final = await call(client, "google_docs_get_document", {"document_id": "doc"}, "Bearer secret-token")
        assert result["isError"] is True
        assert "secret-token" not in result["content"][0]["text"]


@pytest.mark.asyncio
async def test_invalid_arguments_are_tool_errors_without_exposing_the_token() -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("Invalid arguments reached Google Docs")

    async with client_for(unexpected) as client:
        for arguments in (
            {"document_id": "doc"},
            {"document_id": "doc", "requests": "secret-token"},
            {"document_id": "doc", "requests": [None]},
            {"document_id": "doc", "requests": [], "write_control": None},
            {"document_id": "doc", "requests": [], "extra": "secret-token"},
        ):
            result: Final = await call(client, "google_docs_batch_update_document", arguments, "Bearer secret-token")
            assert result["isError"] is True
            assert "secret-token" not in result["content"][0]["text"]
