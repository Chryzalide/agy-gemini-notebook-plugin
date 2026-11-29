"""Unit tests for Official Consumer Gemini Notebook API v1 client and Tri-Engine Official-First routing."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

import agy_gemini_notebook.engines.google_notebook_v1 as v1_mod
from agy_gemini_notebook.config import (
    PluginConfig,
    clear_adc_token_cache,
    extract_and_validate_resource_id,
    validate_gcp_project_id,
)
from agy_gemini_notebook.engines.google_notebook_v1 import (
    GoogleNotebookV1Client,
    GoogleNotebookV1Error,
    UnsupportedOfficialOperationError,
    official_api_login,
)


@pytest.fixture(autouse=True)
def _clean_v1_env_and_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_adc_token_cache()
    for key in (
        "NOTEBOOK_API_PROJECT_ID",
        "GCP_PROJECT_ID",
        "GOOGLE_CLOUD_PROJECT",
        "NOTEBOOK_API_ACCESS_TOKEN",
        "NOTEBOOK_STRICT_OFFICIAL_ONLY",
        "GCP_PROJECT_NUMBER",
    ):
        monkeypatch.delenv(key, raising=False)


def test_consumer_resource_id_and_project_id_validation() -> None:
    assert extract_and_validate_resource_id("notebooks/nb-uuid-1", "notebook_id") == "nb-uuid-1"
    assert (
        extract_and_validate_resource_id("notebooks/nb-uuid-1/sources/src-9", "source_id")
        == "src-9"
    )
    assert (
        extract_and_validate_resource_id(
            "projects/123/locations/global/notebooks/nb-ent-1", "notebook_id"
        )
        == "nb-ent-1"
    )
    with pytest.raises(ValueError, match="Invalid notebook_id"):
        extract_and_validate_resource_id("notebooks/../evil", "notebook_id")

    assert validate_gcp_project_id("my-notebook-proj-01") == "my-notebook-proj-01"
    assert validate_gcp_project_id("123456789012") == "123456789012"
    with pytest.raises(ValueError, match="Invalid gcp_project_id"):
        validate_gcp_project_id("bad\r\nheader-inject")


@pytest.mark.asyncio
async def test_google_notebook_v1_crud_sources_and_polling(tmp_path: Path) -> None:
    poll_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        assert request.headers["x-goog-user-project"] == "my-proj-123"
        assert request.headers["authorization"] == "Bearer adc-tok-1"
        path = request.url.path

        if request.method == "GET" and path == "/v1/notebooks":
            return httpx.Response(
                200,
                json={
                    "notebooks": [
                        {
                            "name": "notebooks/nb-v1-1",
                            "displayName": "Architecture Specs",
                            "createTime": "2026-11-30T00:00:00Z",
                        }
                    ]
                },
            )
        if request.method == "POST" and path == "/v1/notebooks":
            body = request.read().decode("utf-8")
            assert '"display_name":"New V1 Notebook"' in body or '"display_name": "New V1 Notebook"' in body
            return httpx.Response(
                200,
                json={"name": "notebooks/nb-v1-new", "displayName": "New V1 Notebook"},
            )
        if request.method == "PATCH" and path == "/v1/notebooks/nb-v1-1":
            assert request.url.params.get("updateMask") == "display_name"
            return httpx.Response(
                200,
                json={"name": "notebooks/nb-v1-1", "displayName": "Renamed V1"},
            )
        if request.method == "GET" and path == "/v1/notebooks/nb-v1-1":
            return httpx.Response(
                200,
                json={"name": "notebooks/nb-v1-1", "displayName": "Architecture Specs"},
            )
        if request.method == "GET" and path == "/v1/notebooks/nb-v1-1/sources":
            return httpx.Response(
                200,
                json={
                    "sources": [
                        {
                            "name": "notebooks/nb-v1-1/sources/src-1",
                            "displayName": "RFC.pdf",
                            "state": "ACTIVE",
                            "mimeType": "application/pdf",
                        }
                    ]
                },
            )
        if request.method == "POST" and path == "/v1/notebooks/nb-v1-1/sources":
            return httpx.Response(
                200,
                json={
                    "name": "notebooks/nb-v1-1/sources/src-proc",
                    "displayName": "Web Doc",
                    "state": "PROCESSING",
                    "mimeType": "text/html",
                },
            )
        if request.method == "GET" and path == "/v1/notebooks/nb-v1-1/sources/src-proc":
            poll_count += 1
            state = "PROCESSING" if poll_count == 1 else "ACTIVE"
            return httpx.Response(
                200,
                json={
                    "name": "notebooks/nb-v1-1/sources/src-proc",
                    "displayName": "Web Doc",
                    "state": state,
                    "mimeType": "text/html",
                },
            )
        return httpx.Response(404, json={"error": {"message": f"Unhandled {path}"}})

    client = GoogleNotebookV1Client(
        config=PluginConfig(gcp_project_id="my-proj-123", notebook_api_access_token="adc-tok-1"),
        transport=httpx.MockTransport(handler),
    )

    listed = await client.list_notebooks()
    assert len(listed) == 1
    assert listed[0]["notebookId"] == "nb-v1-1"
    assert listed[0]["engine"] == "google_notebook_v1"

    created = await client.create_notebook("New V1 Notebook")
    assert created["notebookId"] == "nb-v1-new"

    renamed = await client.rename_notebook("nb-v1-1", "Renamed V1")
    assert renamed["title"] == "Renamed V1"

    nb = await client.get_notebook("nb-v1-1")
    assert nb["sourcesCount"] == 1
    assert nb["sources"][0]["kind"] == "pdf"
    assert nb["sources"][0]["status"] == "ready"

    added = await client.add_source(
        "nb-v1-1",
        source_type="web",
        value="https://developers.google.com/notebook/docs",
        title="Web Doc",
        wait=True,
    )
    assert added["state"] == "ACTIVE"
    assert added["status"] == "ready"
    assert poll_count == 2

    with pytest.raises(UnsupportedOfficialOperationError):
        await client.add_source("nb-v1-1", source_type="gdrive", value="drv-123")


@pytest.mark.asyncio
async def test_google_notebook_v1_chunked_resumable_upload_and_security(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(v1_mod, "UPLOAD_CHUNK_BYTES", 16)
    sample = tmp_path / "spec.md"
    payload_bytes = b"0123456789ABCDEF" * 2 + b"TAIL1234"  # 40 bytes -> 3 chunks (16, 16, 8)
    sample.write_bytes(payload_bytes)

    seen_chunks: list[tuple[str, str, bytes]] = []
    received_upload_auth: list[bool] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/upload/v1/notebooks/nb-1/sources:upload":
            assert request.headers["x-goog-upload-protocol"] == "resumable"
            assert request.headers["x-goog-upload-command"] == "start"
            assert request.headers["x-goog-upload-header-content-length"] == "40"
            assert "multipart/form-data" not in request.headers.get("content-type", "")
            return httpx.Response(
                200,
                headers={"X-Goog-Upload-URL": "https://notebook.googleapis.com/upload/v1/session-abc"},
            )
        if request.url.path == "/upload/v1/session-abc":
            received_upload_auth.append("authorization" in {k.lower() for k in request.headers})
            cmd = request.headers["x-goog-upload-command"]
            offset = request.headers["x-goog-upload-offset"]
            seen_chunks.append((cmd, offset, request.read()))
            if cmd == "upload, finalize":
                return httpx.Response(
                    200,
                    json={
                        "name": "notebooks/nb-1/sources/src-up-1",
                        "displayName": "spec.md",
                        "state": "ACTIVE",
                        "mimeType": "text/markdown",
                    },
                )
            return httpx.Response(200)
        return httpx.Response(404)

    client = GoogleNotebookV1Client(
        config=PluginConfig(gcp_project_id="my-proj-123", notebook_api_access_token="adc-tok-1"),
        transport=httpx.MockTransport(handler),
    )

    res = await client.upload_file_source("nb-1", sample, workspace_dir=tmp_path)
    assert res["sourceId"] == "src-up-1"
    assert res["kind"] == "markdown"
    assert [c[0] for c in seen_chunks] == ["upload", "upload", "upload, finalize"]
    assert [c[1] for c in seen_chunks] == ["0", "16", "32"]
    assert b"".join(c[2] for c in seen_chunks) == payload_bytes
    assert received_upload_auth == [False, False, False]

    # Security: block .env file and untrusted X-Goog-Upload-URL SSRF
    env_file = tmp_path / ".env"
    env_file.write_text("SECRET=1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not permitted"):
        await client.upload_file_source("nb-1", env_file, workspace_dir=tmp_path)

    def spoofed_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"X-Goog-Upload-URL": "https://evil.example.com/steal"},
        )

    spoofed_client = GoogleNotebookV1Client(
        config=PluginConfig(gcp_project_id="my-proj-123", notebook_api_access_token="adc-tok-1"),
        transport=httpx.MockTransport(spoofed_handler),
    )
    with pytest.raises(ValueError, match="untrusted resumable upload URL"):
        await spoofed_client.upload_file_source("nb-1", sample, workspace_dir=tmp_path)


@pytest.mark.asyncio
async def test_google_notebook_v1_401_auto_refresh_and_preview_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tokens = ["expired-tok", "fresh-tok"]
    calls: list[str] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        class _Res:
            stdout = tokens.pop(0) + "\n"

        return _Res()

    monkeypatch.setattr("subprocess.run", fake_run)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers["authorization"])
        if request.headers["authorization"] == "Bearer expired-tok":
            return httpx.Response(401, json={"error": {"message": "Token expired"}})
        return httpx.Response(200, json={"notebooks": []})

    client = GoogleNotebookV1Client(
        config=PluginConfig(gcp_project_id="my-proj-123"),
        transport=httpx.MockTransport(handler),
    )
    res = await client.list_notebooks()
    assert res == []
    assert calls == ["Bearer expired-tok", "Bearer fresh-tok"]

    # Verify 403 WORKSPACE_ACCOUNT_NOT_SUPPORTED & 404 structured diagnostics
    def err_403(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={
                "error": {
                    "message": "Workspace accounts are not supported",
                    "details": [{"reason": "WORKSPACE_ACCOUNT_NOT_SUPPORTED"}],
                }
            },
        )

    c403 = GoogleNotebookV1Client(
        config=PluginConfig(gcp_project_id="my-proj-123", notebook_api_access_token="ok-tok"),
        transport=httpx.MockTransport(err_403),
    )
    with pytest.raises(GoogleNotebookV1Error) as exc_info:
        await c403.list_notebooks()
    assert exc_info.value.code == "workspace_account_not_supported"

    def err_404(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": {"message": "Not found"}})

    c404 = GoogleNotebookV1Client(
        config=PluginConfig(gcp_project_id="my-proj-123", notebook_api_access_token="ok-tok"),
        transport=httpx.MockTransport(err_404),
    )
    with pytest.raises(GoogleNotebookV1Error) as exc_404:
        await c404.create_notebook("Test")
    assert exc_404.value.code == "account_not_initialized_or_not_found"


@pytest.mark.asyncio
async def test_official_api_login_command_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[tuple[str, ...]] = []

    class _Proc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return (b"Credentials saved", b"")

    async def fake_exec(*cmd: str, **kwargs: Any) -> _Proc:
        captured.append(cmd)
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(PluginConfig, "has_notebook_v1_token", lambda self: True)

    res = await official_api_login(project_id="my-proj-123", no_launch_browser=True)
    assert res["status"] == "authenticated"
    assert res["engine"] == "google_notebook_v1"
    assert res["service_enabled"] is True
    assert captured[0] == (
        "gcloud",
        "services",
        "enable",
        "notebook.googleapis.com",
        "--project",
        "my-proj-123",
    )
    assert captured[1][:4] == ("gcloud", "auth", "application-default", "login")
    assert "--no-launch-browser" in captured[1]
