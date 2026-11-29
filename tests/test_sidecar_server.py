"""Unit and HTTP integration tests for `sidecars/notebook_context_panel/server.py` and `ui.html`."""

from __future__ import annotations

import importlib.util
import json
import threading
from pathlib import Path
from typing import Any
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



