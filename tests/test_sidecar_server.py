"""Unit and HTTP integration tests for `sidecars/notebook_context_panel/server.py` and `ui.html`."""

from __future__ import annotations

import importlib.util
import json
import os
import threading
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_PATH = REPO_ROOT / "sidecars" / "notebook_context_panel" / "server.py"
_DIRECT_OPENER = build_opener(ProxyHandler({}))


def _load_server_module() -> Any:
    spec = importlib.util.spec_from_file_location("sidecar_server", SERVER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = Request(url, data=body, headers=headers, method=method)
    try:
        with _DIRECT_OPENER.open(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_sidecar_http_lifecycle_and_endpoints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SIDECAR_QUIET", "1")
    (tmp_path / "README.md").write_text("# Demo Project\n", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("# Agent Rules\n", encoding="utf-8")

    server_mod = _load_server_module()

    async def fake_notebook_list(
        page_size: int = 50,
        query: str | None = None,
        engine: str = "auto",
        workspace_dir: str | None = None,
    ) -> dict[str, Any]:
        return {
            "engine": "rpc_bridge",
            "count": 2,
            "notebooks": [
                {
                    "name": "projects/123/locations/global/notebooks/nb-alpha",
                    "title": "Alpha Architecture",
                    "sourcesCount": 3,
                },
                {
                    "notebookId": "nb-beta",
                    "title": "Beta Research",
                    "emoji": "🧪",
                    "sourcesCount": 1,
                },
            ],
        }

    async def fake_notebook_get(
        notebook_id: str | None = None,
        engine: str = "auto",
        workspace_dir: str | None = None,
    ) -> dict[str, Any]:
        return {
            "notebookId": notebook_id or "nb-alpha",
            "title": "Alpha Architecture",
            "summary": "Core architecture specification and ADRs.",
            "engine": "gcp_enterprise_rest",
            "sources": [
                {
                    "name": "projects/123/locations/global/notebooks/nb-alpha/sources/src-1",
                    "sourceId": {"id": "src-1"},
                    "title": "ADR-001.md",
                    "metadata": {"wordCount": 420},
                    "status": "SOURCE_STATUS_COMPLETE",
                },
                {
                    "sourceId": "src-2",
                    "title": "API Reference",
                    "kind": "web",
                    "wordCount": 1250,
                    "status": "ready",
                },
                {
                    "sourceId": "src-3",
                    "title": "Roadmap.pdf",
                    "kind": "pdf",
                    "wordCount": 800,
                    "status": "ready",
                },
            ],
        }

    async def fake_notebook_sync_files(
        file_paths: list[str],
        notebook_id: str | None = None,
        wait: bool = False,
        engine: str = "auto",
        workspace_dir: str | None = None,
    ) -> dict[str, Any]:
        return {
            "engine": "rpc_bridge",
            "notebook_id": notebook_id or "nb-alpha",
            "uploaded": [{"file": f, "result": {"status": "ok"}} for f in file_paths],
        }

    async def fake_notebook_create(
        title: str,
        attach_to_workspace: bool = True,
        alias: str | None = None,
        emoji: str | None = None,
        engine: str = "auto",
        workspace_dir: str | None = None,
    ) -> dict[str, Any]:
        return {
            "notebookId": "nb-created",
            "title": title,
            "engine": "rpc_bridge",
            "attached_to_workspace": attach_to_workspace,
        }

    monkeypatch.setattr(server_mod, "notebook_list", fake_notebook_list)
    monkeypatch.setattr(server_mod, "notebook_get", fake_notebook_get)
    monkeypatch.setattr(server_mod, "notebook_sync_files", fake_notebook_sync_files)
    monkeypatch.setattr(server_mod, "notebook_create", fake_notebook_create)

    httpd = server_mod.create_server("127.0.0.1", 0, workspace_dir=str(tmp_path))
    port = httpd.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    monkeypatch.setenv("ANTIGRAVITY_SIDECAR_WEB_PORT", "43210")
    assert server_mod.resolve_sidecar_port() == 43210
    monkeypatch.delenv("ANTIGRAVITY_SIDECAR_WEB_PORT", raising=False)

    try:
        # 1. Serve UI HTML (with token & conversationId injection) and /preload.js
        with _DIRECT_OPENER.open(
            f"{base_url}/ui.html?token=sec-tok&conversationId=conv-42", timeout=5
        ) as resp:
            html = resp.read().decode("utf-8")
            assert resp.status == 200
            assert "Gemini Notebook by Chryzalide" in html
            assert "/preload.js?token=sec-tok&conversationId=conv-42" in html
            assert 'id="notebook-select"' in html
            assert 'id="sources-list"' in html
            assert 'id="sync-docs-btn"' in html

        with _DIRECT_OPENER.open(f"{base_url}/preload.js", timeout=5) as resp:
            preload_js = resp.read().decode("utf-8")
            assert resp.status == 200
            assert len(preload_js) > 0

        # 2. GET /api/status (unattached)
        code, status_data = _http_json(f"{base_url}/api/status")
        assert code == 200
        assert status_data["status"] == "ok"
        assert status_data["attached_notebook"] is None
        assert "google_notebook_v1" in status_data
        assert "routing_mode" in status_data
        assert "README.md" in status_data["workspace_docs"]
        assert "AGENTS.md" in status_data["workspace_docs"]

        # Verify v1 source state normalization
        norm_v1 = server_mod.normalize_source_item(
            {
                "name": "notebooks/nb-1/sources/src-v1",
                "displayName": "Design.pdf",
                "state": "PROCESSING",
                "mimeType": "application/pdf",
            }
        )
        assert norm_v1["sourceId"] == "src-v1"
        assert norm_v1["kind"] == "pdf"
        assert norm_v1["status"] == "processing"

        # 3. GET /api/notebooks
        code, list_data = _http_json(f"{base_url}/api/notebooks")
        assert code == 200
        assert list_data["count"] == 2
        assert list_data["notebooks"][0]["notebookId"] == "nb-alpha"
        assert list_data["notebooks"][1]["notebookId"] == "nb-beta"

        # 4. POST /api/attach
        code, attach_data = _http_json(
            f"{base_url}/api/attach",
            method="POST",
            payload={
                "notebook_id": "projects/123/locations/global/notebooks/nb-alpha",
                "title": "Alpha Architecture",
                "active_source_ids": [],
            },
        )
        assert code == 200
        assert attach_data["status"] == "attached"
        assert attach_data["binding"]["notebook_id"] == "nb-alpha"
        assert (tmp_path / ".agents" / "notebook.json").is_file()

        # 5. GET /api/notebook?id=nb-alpha
        code, nb_data = _http_json(f"{base_url}/api/notebook?id=nb-alpha")
        assert code == 200
        assert nb_data["status"] == "ok"
        assert len(nb_data["sources"]) == 3
        assert nb_data["sources"][0]["sourceId"] == "src-1"
        assert nb_data["sources"][0]["wordCount"] == 420
        assert nb_data["sources"][0]["status"] == "complete"

        # 6. POST /api/sources/toggle (uncheck 1 source when all active -> remaining 2 active)
        code, toggle_data = _http_json(
            f"{base_url}/api/sources/toggle",
            method="POST",
            payload={
                "source_id": "src-1",
                "enabled": False,
                "all_source_ids": ["src-1", "src-2", "src-3"],
            },
        )
        assert code == 200
        assert toggle_data["active_source_ids"] == ["src-2", "src-3"]

        # Re-enable src-1 -> all 3 selected collapses back to [] ("all active")
        code, toggle_all = _http_json(
            f"{base_url}/api/sources/toggle",
            method="POST",
            payload={
                "source_id": "src-1",
                "enabled": True,
                "all_source_ids": ["src-1", "src-2", "src-3"],
            },
        )
        assert code == 200
        assert toggle_all["active_source_ids"] == []

        # Explicit active_source_ids list
        code, toggle_explicit = _http_json(
            f"{base_url}/api/sources/toggle",
            method="POST",
            payload={"active_source_ids": ["src-2"]},
        )
        assert code == 200
        assert toggle_explicit["active_source_ids"] == ["src-2"]

        # 7. POST /api/sync
        code, sync_data = _http_json(
            f"{base_url}/api/sync",
            method="POST",
            payload={"file_paths": ["README.md"]},
        )
        assert code == 200
        assert sync_data["status"] == "synced"
        assert len(sync_data["uploaded"]) == 1

        # 8. POST /api/create
        code, create_data = _http_json(
            f"{base_url}/api/create",
            method="POST",
            payload={"title": "Fresh Notebook"},
        )
        assert code == 200
        assert create_data["status"] == "created"
        assert create_data["notebook"]["notebookId"] == "nb-created"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_sidecar_ui_uses_namespaced_theme_tokens_and_venv_python() -> None:
    """Ensure ui.html avoids shadcn `--muted` collisions, exposes compliance alerts, and resolves .venv python."""
    from agy_gemini_notebook import __version__
    from agy_gemini_notebook.engines.rpc_bridge import NotebookRpcBridge

    ui_html = (SERVER_PATH.parent / "ui.html").read_text(encoding="utf-8")
    assert "--nb-text:" in ui_html
    assert "--nb-text-secondary:" in ui_html
    assert "--nb-heading:" in ui_html
    assert "var(--muted)" not in ui_html
    assert "prefers-color-scheme: light" not in ui_html
    assert f"Tri-Engine v{__version__}" in ui_html
    assert 'id="v1-engine-badge"' in ui_html
    assert 'id="login-official-v1-btn"' in ui_html
    assert 'id="official-project-input"' in ui_html
    assert 'id="cookie-browser-select"' in ui_html
    assert 'id="login-rpc-btn"' in ui_html
    assert 'id="open-browser-btn"' in ui_html
    assert 'id="login-gcloud-btn"' in ui_html
    assert "compliance-alert" in ui_html
    assert "Compliance &amp; Tri-Engine Official-First Notice" in ui_html
    assert '<main id="main-content">' in ui_html
    assert "!e.isComposing" in ui_html
    assert 'id="rpc-storage-badge"' in ui_html
    assert 'id="artifacts-card"' in ui_html
    assert 'id="artifacts-list"' in ui_html
    assert 'id="artifact-type-filter"' in ui_html
    assert 'id="artifact-output-dir"' in ui_html
    assert 'id="refresh-artifacts-btn"' in ui_html
    assert 'role="list"' in ui_html
    assert "/api/artifacts/download" in ui_html

    for asset_name in (
        "demo.gif",
        "sidecar-preview.png",
        "cli-research-preview.png",
        "official-api-vs-plugin.png",
    ):
        asset_path = REPO_ROOT / "assets" / asset_name
        assert asset_path.is_file() and asset_path.stat().st_size > 1024

    resolved_py = NotebookRpcBridge._resolve_python_executable()
    venv_py = REPO_ROOT / ".venv" / "bin" / "python"
    if venv_py.is_file():
        assert Path(resolved_py).resolve() == venv_py.resolve()


def test_sidecar_security_token_origin_containment_and_static_lockdown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test (FIND-03, FIND-04, FIND-08, FIND-10, FIND-11): enforce sidecar token, origin check, file containment, and static file block."""
    monkeypatch.setenv("SIDECAR_QUIET", "1")
    (tmp_path / "README.md").write_text("# Safe Doc\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")

    server_mod = _load_server_module()
    httpd = server_mod.create_server(
        "127.0.0.1",
        0,
        workspace_dir=str(tmp_path),
        auth_token="test-secret-token-999",
    )
    port = httpd.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def _req(
        path: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], dict[str, Any]]:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        req_headers = dict(headers or {})
        if body is not None:
            req_headers.setdefault("Content-Type", "application/json")
        req = Request(f"{base_url}{path}", data=body, headers=req_headers, method=method)
        try:
            with _DIRECT_OPENER.open(req, timeout=5) as resp:
                return (
                    resp.status,
                    {k.lower(): v for k, v in resp.headers.items()},
                    json.loads(resp.read().decode("utf-8")),
                )
        except HTTPError as exc:
            return (
                exc.code,
                {k.lower(): v for k, v in exc.headers.items()},
                json.loads(exc.read().decode("utf-8")),
            )

    try:
        # 1. Missing X-Sidecar-Token on /api/* returns 401 Unauthorized
        code, resp_headers, data = _req("/api/status")
        assert code == 401
        assert data["status"] == "error"
        assert "access-control-allow-origin" not in resp_headers
        assert resp_headers.get("x-frame-options") == "SAMEORIGIN"
        assert "default-src 'self'" in resp_headers.get("content-security-policy", "")

        # 2. Valid X-Sidecar-Token succeeds
        code, _, data = _req(
            "/api/status",
            headers={"X-Sidecar-Token": "test-secret-token-999"},
        )
        assert code == 200
        assert data["status"] == "ok"

        # 3. Cross-origin request from external website is rejected with 403 Forbidden even with token
        code, resp_headers, data = _req(
            "/api/status",
            headers={
                "X-Sidecar-Token": "test-secret-token-999",
                "Origin": "https://evil.example",
            },
        )
        assert code == 403
        assert "access-control-allow-origin" not in resp_headers

        # 4. Arbitrary static file access (/server.py, /sidecar.json) returns 404 Not Found
        code, _, data = _req("/server.py")
        assert code == 404
        code, _, data = _req("/sidecar.json")
        assert code == 404

        # 5. Invalid page_size returns 400 Bad Request instead of 500
        code, _, data = _req(
            "/api/notebooks?page_size=not-an-int",
            headers={"X-Sidecar-Token": "test-secret-token-999"},
        )
        assert code == 400

        # 6. Escaping bound workspace_dir via query or POST body returns 400 Bad Request
        code, _, data = _req(
            "/api/status?workspace_dir=/tmp",
            headers={"X-Sidecar-Token": "test-secret-token-999"},
        )
        assert code == 400
        assert "outside the configured server workspace" in data["error"]

        # 7. Syncing outside-workspace file or .env via POST /api/sync returns 400 Bad Request
        code, _, data = _req(
            "/api/sync",
            method="POST",
            payload={"file_paths": [".env"]},
            headers={"X-Sidecar-Token": "test-secret-token-999"},
        )
        assert code == 400
        assert "not permitted" in data["error"]

        code, _, data = _req(
            "/api/sync",
            method="POST",
            payload={"file_paths": ["../outside.md"]},
            headers={"X-Sidecar-Token": "test-secret-token-999"},
        )
        assert code == 400
        assert "outside the active workspace" in data["error"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_sidecar_artifacts_endpoints_and_storage_badge_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Lot 5 `/api/status` storage metadata, `/api/artifacts`, and `/api/artifacts/download`."""
    from agy_gemini_notebook.config import WorkspaceNotebookBinding, save_workspace_binding

    monkeypatch.setenv("SIDECAR_QUIET", "1")
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    nb_home = tmp_path / "nb_home"
    prof_dir = nb_home / "profiles" / "default"
    prof_dir.mkdir(parents=True)
    os.chmod(nb_home, 0o700)
    os.chmod(nb_home / "profiles", 0o700)
    os.chmod(prof_dir, 0o700)
    storage_file = prof_dir / "storage_state.json"
    storage_file.write_text('{"cookies": []}', encoding="utf-8")
    os.chmod(storage_file, 0o600)

    monkeypatch.setenv("NOTEBOOKLM_HOME", str(nb_home))
    monkeypatch.delenv("NOTEBOOKLM_STORAGE_PATH", raising=False)
    monkeypatch.delenv("NOTEBOOKLM_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("NOTEBOOKLM_AUTH_JSON", raising=False)

    server_mod = _load_server_module()
    calls: list[dict[str, Any]] = []
    mode_state = {"behavior": "ok"}

    async def fake_notebook_artifacts(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        action = kwargs.get("action")
        if action == "list":
            if mode_state["behavior"] == "auth_required":
                return {
                    "status": "auth_required",
                    "error": "Session missing",
                    "remediation": "Connect Engine 2",
                }
            if mode_state["behavior"] == "strict":
                return {
                    "status": "official_api_limitation",
                    "capability": "list_artifacts",
                    "message": "Blocked by NOTEBOOK_STRICT_OFFICIAL_ONLY=1",
                    "remediation": "Disable strict mode",
                }
            artifacts = [
                {
                    "artifactId": "art-slides-1",
                    "title": "Executive Deck",
                    "kind": "slide_deck",
                    "status": "completed",
                },
                {
                    "artifactId": "art-evil-1",
                    "title": "../../../.env",
                    "kind": "report",
                    "status": "completed",
                },
                {
                    "artifactId": "art-pending-1",
                    "title": "Podcast Draft",
                    "kind": "audio",
                    "status": "in_progress",
                    "durationSeconds": 125.0,
                },
            ]
            art_type = kwargs.get("artifact_type")
            if art_type:
                artifacts = [a for a in artifacts if a["kind"] == art_type]
            return {
                "engine": "rpc_bridge",
                "notebookId": kwargs.get("notebook_id"),
                "count": len(artifacts),
                "artifacts": artifacts,
            }
        if action == "download":
            return {
                "status": "downloaded",
                "notebookId": kwargs.get("notebook_id") or "nb-lot5",
                "artifactType": kwargs.get("artifact_type"),
                "artifactId": kwargs.get("artifact_id"),
                "outputPath": kwargs.get("output_path"),
                "engine": "rpc_bridge",
            }
        raise AssertionError(f"Unexpected action: {action}")

    monkeypatch.setattr(server_mod, "notebook_artifacts", fake_notebook_artifacts)

    httpd = server_mod.create_server("127.0.0.1", 0, workspace_dir=str(ws_dir))
    port = httpd.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    try:
        # 1. Storage metadata in /api/status for file 0600 (or ntfs_acl), insecure 0644, and keyring mode
        code, st_ok = _http_json(f"{base_url}/api/status")
        assert code == 200
        assert st_ok["rpc_bridge"]["storage_backend"] == "file"
        assert st_ok["rpc_bridge"]["storage_permissions_ok"] is True
        assert st_ok["rpc_bridge"]["storage_file_mode"] == ("ntfs_acl" if os.name == "nt" else "0600")
        assert st_ok["rpc_bridge"]["env_auth_json_set"] is False
        assert st_ok["rpc_bridge"]["keyring_service"] == "agy-gemini-notebook"
        assert st_ok["rpc_bridge"]["keyring_username"] == "profile:default"

        if os.name != "nt":
            os.chmod(storage_file, 0o644)
            code, st_warn = _http_json(f"{base_url}/api/status")
            assert code == 200
            assert st_warn["rpc_bridge"]["storage_permissions_ok"] is False
            assert st_warn["rpc_bridge"]["storage_file_mode"] == "0644"

        monkeypatch.setenv("NOTEBOOKLM_STORAGE_BACKEND", "keyring")
        code, st_kr = _http_json(f"{base_url}/api/status")
        assert code == 200
        assert st_kr["rpc_bridge"]["storage_backend"] == "keyring"
        monkeypatch.delenv("NOTEBOOKLM_STORAGE_BACKEND", raising=False)

        # 2. Unattached GET /api/artifacts
        code, unattached = _http_json(f"{base_url}/api/artifacts")
        assert code == 200
        assert unattached["status"] == "unattached"
        assert unattached["artifacts"] == []

        # 3. Attach notebook and list/filter artifacts
        save_workspace_binding(
            WorkspaceNotebookBinding(notebook_id="nb-lot5", title="Lot 5 Notebook"),
            workspace_dir=ws_dir,
        )
        code, listed = _http_json(f"{base_url}/api/artifacts")
        assert code == 200
        assert listed["status"] == "ok"
        assert listed["count"] == 3
        slides = listed["artifacts"][0]
        assert slides["availableFormats"] == ["pdf", "pptx"]
        assert slides["defaultFilename"] == "executive-deck.pdf"
        assert slides["suggestedPath"] == "docs/artifacts/executive-deck.pdf"
        assert slides["downloadable"] is True

        evil = listed["artifacts"][1]
        assert evil["defaultFilename"] == "env.md"
        assert evil["suggestedPath"] == "docs/artifacts/env.md"

        pending = listed["artifacts"][2]
        assert pending["downloadable"] is False

        # Filter by artifact_type
        code, filtered = _http_json(f"{base_url}/api/artifacts?artifact_type=slide_deck")
        assert code == 200
        assert filtered["count"] == 1
        assert filtered["artifacts"][0]["artifactId"] == "art-slides-1"

        # Invalid artifact_type returns 400
        code, bad_filter = _http_json(f"{base_url}/api/artifacts?artifact_type=invalid_kind")
        assert code == 400
        assert "Unsupported artifact_type" in bad_filter["error"]

        # auth_required and official_api_limitation passthrough
        mode_state["behavior"] = "auth_required"
        code, auth_res = _http_json(f"{base_url}/api/artifacts")
        assert code == 200
        assert auth_res["status"] == "auth_required"

        mode_state["behavior"] = "strict"
        code, strict_res = _http_json(f"{base_url}/api/artifacts")
        assert code == 200
        assert strict_res["status"] == "official_api_limitation"
        assert strict_res["capability"] == "list_artifacts"
        mode_state["behavior"] = "ok"

        # 4. POST /api/artifacts/download success & validation
        code, dl_res = _http_json(
            f"{base_url}/api/artifacts/download",
            method="POST",
            payload={
                "artifact_type": "slide_deck",
                "artifact_id": "art-slides-1",
                "output_path": "docs/artifacts/deck.pptx",
                "output_format": "pptx",
            },
        )
        assert code == 200
        assert dl_res["status"] == "downloaded"
        assert dl_res["relativeOutputPath"] == "docs/artifacts/deck.pptx"

        # Validation failures return 400
        for bad_payload in (
            {"output_path": "docs/out.pdf"},
            {"artifact_type": "slide_deck"},
            {"artifact_type": "invalid_kind", "output_path": "docs/out.pdf"},
            {
                "artifact_type": "slide_deck",
                "output_path": "docs/out.exe",
                "output_format": "exe",
            },
        ):
            code, err_res = _http_json(
                f"{base_url}/api/artifacts/download",
                method="POST",
                payload=bad_payload,
            )
            assert code == 400
            assert err_res["status"] == "error"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_sidecar_artifacts_security_token_origin_and_output_containment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify X-Sidecar-Token, Origin checks, workspace pinning, and output containment on artifact endpoints."""
    monkeypatch.setenv("SIDECAR_QUIET", "1")
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    symlink_created = False
    try:
        (ws_dir / "link_outside").symlink_to(outside_dir, target_is_directory=True)
        symlink_created = True
    except OSError:
        symlink_created = False

    server_mod = _load_server_module()
    mock_artifacts = AsyncMock()
    monkeypatch.setattr(server_mod, "notebook_artifacts", mock_artifacts)

    httpd = server_mod.create_server(
        "127.0.0.1",
        0,
        workspace_dir=str(ws_dir),
        auth_token="lot5-sidecar-token",
    )
    port = httpd.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def _req(
        path: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        req_headers = dict(headers or {})
        if body is not None:
            req_headers.setdefault("Content-Type", "application/json")
        req = Request(f"{base_url}{path}", data=body, headers=req_headers, method=method)
        try:
            with _DIRECT_OPENER.open(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    valid_headers = {"X-Sidecar-Token": "lot5-sidecar-token"}

    try:
        # 1. Missing X-Sidecar-Token -> 401
        code, _ = _req("/api/artifacts")
        assert code == 401
        code, _ = _req(
            "/api/artifacts/download",
            method="POST",
            payload={"artifact_type": "report", "output_path": "docs/report.md"},
        )
        assert code == 401

        # 2. Cross-origin request -> 403 even with valid token
        code, _ = _req(
            "/api/artifacts",
            headers={**valid_headers, "Origin": "https://evil.example"},
        )
        assert code == 403
        code, _ = _req(
            "/api/artifacts/download",
            method="POST",
            payload={"artifact_type": "report", "output_path": "docs/report.md"},
            headers={**valid_headers, "Origin": "https://evil.example"},
        )
        assert code == 403

        # 3. Workspace escape -> 400
        code, data = _req("/api/artifacts?workspace_dir=/tmp", headers=valid_headers)
        assert code == 400
        assert "outside the configured server workspace" in data["error"]

        code, data = _req(
            "/api/artifacts/download",
            method="POST",
            payload={
                "workspace_dir": "/tmp",
                "artifact_type": "report",
                "output_path": "docs/report.md",
            },
            headers=valid_headers,
        )
        assert code == 400
        assert "outside the configured server workspace" in data["error"]

        # 4. Path traversal, symlink escape, and protected files -> 400 (and never call notebook_artifacts)
        bad_outputs = [
            "../escape.pdf",
            ".env",
            ".git/config",
            ".agents/notebook.json",
            "server_info.json",
        ]
        if symlink_created:
            bad_outputs.insert(1, "link_outside/pwned.pdf")
        for bad_output in bad_outputs:
            code, data = _req(
                "/api/artifacts/download",
                method="POST",
                payload={"artifact_type": "report", "output_path": bad_output},
                headers=valid_headers,
            )
            assert code == 400, f"Expected 400 for {bad_output!r}, got {code}: {data}"

        mock_artifacts.assert_not_awaited()
    finally:
        httpd.shutdown()
        httpd.server_close()



