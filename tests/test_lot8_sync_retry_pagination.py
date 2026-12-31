"""Regression tests for Lot 8 (v1.8.0): idempotent sync, HTTP 429 retry, pagination, session expiry, auto-engine reset & gcloud token cache."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import httpx
import pytest

import agy_gemini_notebook.config as config_mod
import agy_gemini_notebook.doctor as doctor_mod
import agy_gemini_notebook.engines.gcp_enterprise_rest as gcp_mod
import agy_gemini_notebook.engines.google_notebook_v1 as v1_mod
from agy_gemini_notebook import auth_store
from agy_gemini_notebook.cli import _dispatch, build_parser
from agy_gemini_notebook.config import (
    PluginConfig,
    WorkspaceNotebookBinding,
    clear_adc_token_cache,
    clear_gcloud_token_cache,
    compute_file_sha256,
    get_sync_ledger_path,
    load_sync_ledger,
    load_workspace_binding,
    save_workspace_binding,
)
from agy_gemini_notebook.engines._http_retry import (
    MAX_RATE_LIMIT_DELAY_SECONDS,
    MAX_RATE_LIMIT_RETRIES,
    compute_rate_limit_delay,
    parse_retry_after_seconds,
)
from agy_gemini_notebook.engines.gcp_enterprise_rest import GcpNotebookEnterpriseClient
from agy_gemini_notebook.engines.google_notebook_v1 import (
    GoogleNotebookV1Client,
    GoogleNotebookV1Error,
)
from agy_gemini_notebook.engines.router import (
    OperationCapability,
    resolve_engine_for_capability,
)
from agy_gemini_notebook.engines.rpc_bridge import NotebookRpcBridge
from agy_gemini_notebook.mcp_server import (
    notebook_attach,
    notebook_create,
    notebook_delete,
    notebook_delete_sources,
    notebook_invoke,
    notebook_list,
    notebook_status,
    notebook_sync_files,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PANEL_DIR = REPO_ROOT / "sidecars" / "notebook_context_panel"
_DIRECT_OPENER = build_opener(ProxyHandler({}))


def _load_sidecar_module(name: str = "sidecar_server_lot8") -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, PANEL_DIR / "server.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _http_json(url: str) -> tuple[int, dict[str, Any]]:
    req = Request(url, method="GET")
    try:
        with _DIRECT_OPENER.open(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _run_panel_scenario(scenario: dict[str, Any]) -> dict[str, Any]:
    node = shutil.which("node")
    assert node is not None, "Node.js is required to run panel_harness.js"
    done = subprocess.run(
        [
            node,
            str(REPO_ROOT / "tests" / "panel_harness.js"),
            str(PANEL_DIR / "ui.html"),
            json.dumps(scenario),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "AppData" / "Local"))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    for var in (
        "AGY_WORKSPACE_DIR",
        "VSCODE_WORKSPACE_FOLDER",
        "NOTEBOOKLM_HOME",
        "NOTEBOOKLM_STORAGE_PATH",
        "NOTEBOOKLM_STORAGE_BACKEND",
        "NOTEBOOKLM_AUTH_JSON",
        "GCP_PROJECT_ID",
        "GCP_PROJECT_NUMBER",
        "GCP_LOCATION",
        "GCP_ENDPOINT_LOCATION",
        "GCP_ENGINE_ID",
        "GCP_ACCESS_TOKEN",
        "NOTEBOOK_API_PROJECT_ID",
        "NOTEBOOK_API_ACCESS_TOKEN",
        "NOTEBOOK_STRICT_OFFICIAL_ONLY",
    ):
        monkeypatch.delenv(var, raising=False)
    clear_adc_token_cache()
    clear_gcloud_token_cache()
    return home


# -----------------------------------------------------------------------------
# 1. Idempotent workspace file sync by SHA-256 fingerprint
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_idempotent_fingerprint_sync_skip_update_force_and_prune(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(tmp_path, monkeypatch)
    ws = tmp_path / "project"
    (ws / "docs").mkdir(parents=True)
    readme = ws / "README.md"
    arch = ws / "docs" / "arch.md"
    readme.write_text("# v1 readme\n", encoding="utf-8")
    arch.write_text("# architecture\n", encoding="utf-8")
    save_workspace_binding(WorkspaceNotebookBinding(notebook_id="nb-sync-1", title="Sync NB"), ws)

    upload_calls: list[str] = []

    async def fake_upload(
        self: NotebookRpcBridge,
        notebook_id: str,
        file_path: str | Path,
        **kwargs: Any,
    ) -> dict[str, Any]:
        name = Path(file_path).name
        upload_calls.append(name)
        return {
            "notebookId": notebook_id,
            "source": {"sourceId": f"src-{len(upload_calls)}", "title": name},
            "engine": "rpc_bridge",
        }

    monkeypatch.setattr(NotebookRpcBridge, "upload_file_source", fake_upload)
    monkeypatch.setattr(
        NotebookRpcBridge,
        "delete_sources",
        AsyncMock(return_value={"notebookId": "nb-sync-1", "deletedSourceIds": ["src-2"]}),
    )
    monkeypatch.setattr(
        NotebookRpcBridge,
        "delete_notebooks",
        AsyncMock(return_value={"deleted": ["nb-sync-1"], "engine": "rpc_bridge"}),
    )

    # First sync uploads both files and writes 0600 ledger with relative POSIX keys only
    first = await notebook_sync_files(
        ["README.md", "docs/arch.md"],
        workspace_dir=str(ws),
    )
    assert first["uploaded_count"] == 2
    assert first["skipped_count"] == 0
    assert upload_calls == ["README.md", "arch.md"]

    ledger_path = get_sync_ledger_path(ws)
    assert ledger_path.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(ledger_path.stat().st_mode) == 0o600
    raw_ledger = ledger_path.read_text(encoding="utf-8")
    assert str(ws) not in raw_ledger
    ledger = load_sync_ledger(ws)
    assert set(ledger["nb-sync-1"].keys()) == {"README.md", "docs/arch.md"}
    assert ledger["nb-sync-1"]["README.md"]["sha256"] == compute_file_sha256(readme)

    # Second sync skips both unchanged files
    second = await notebook_sync_files(
        ["README.md", "docs/arch.md"],
        workspace_dir=str(ws),
    )
    assert second["uploaded_count"] == 0
    assert second["skipped_count"] == 2
    assert all(item["reason"] == "unchanged_fingerprint" for item in second["skipped"])
    assert len(upload_calls) == 2

    # Modifying one file uploads only the modified file
    readme.write_text("# v2 readme modified\n", encoding="utf-8")
    third = await notebook_sync_files(
        ["README.md", "docs/arch.md"],
        workspace_dir=str(ws),
    )
    assert third["uploaded_count"] == 1
    assert third["skipped_count"] == 1
    assert upload_calls == ["README.md", "arch.md", "README.md"]

    # Duplicate relative path in the same batch uploads only once
    readme.write_text("# v3 readme dedup\n", encoding="utf-8")
    dedup = await notebook_sync_files(
        ["README.md", "./README.md"],
        workspace_dir=str(ws),
    )
    assert dedup["uploaded_count"] == 1
    assert dedup["skipped_count"] == 1

    # force=True and CLI --force bypass fingerprint skipping
    forced = await notebook_sync_files(
        ["README.md"],
        force=True,
        workspace_dir=str(ws),
    )
    assert forced["uploaded_count"] == 1
    assert forced["skipped_count"] == 0

    args = build_parser().parse_args(["-w", str(ws), "sync", "--force", "README.md"])
    cli_forced = await _dispatch(args)
    assert cli_forced["uploaded_count"] == 1

    # Deleting a source prunes it from the ledger so subsequent sync re-uploads it
    await notebook_delete_sources(["src-2"], confirm=True, workspace_dir=str(ws))
    assert "docs/arch.md" not in load_sync_ledger(ws).get("nb-sync-1", {})
    reup = await notebook_sync_files(["docs/arch.md"], workspace_dir=str(ws))
    assert reup["uploaded_count"] == 1

    # Deleting the notebook prunes its ledger entry completely
    await notebook_delete(["nb-sync-1"], confirm=True, workspace_dir=str(ws))
    assert "nb-sync-1" not in load_sync_ledger(ws)


def test_sidecar_sync_skipped_toast_in_panel_ui() -> None:
    all_skipped = _run_panel_scenario(
        {
            "handler": "handleSyncWorkspaceDocs",
            "ticked": ["README.md", "AGENTS.md"],
            "answers": {
                "/api/sync": {
                    "status": "synced",
                    "uploaded": [],
                    "skipped": [
                        {"file": "README.md", "reason": "unchanged_fingerprint"},
                        {"file": "AGENTS.md", "reason": "unchanged_fingerprint"},
                    ],
                    "uploaded_count": 0,
                    "skipped_count": 2,
                }
            },
        }
    )
    assert all_skipped["toastClass"].endswith("ok")
    assert "All 2 workspace file(s) already up to date" in all_skipped["toast"]

    mixed = _run_panel_scenario(
        {
            "handler": "handleSyncWorkspaceDocs",
            "ticked": ["README.md", "AGENTS.md"],
            "answers": {
                "/api/sync": {
                    "status": "synced",
                    "uploaded": [{"file": "README.md", "result": {"status": "ok"}}],
                    "skipped": [{"file": "AGENTS.md", "reason": "unchanged_fingerprint"}],
                    "uploaded_count": 1,
                    "skipped_count": 1,
                }
            },
        }
    )
    assert mixed["toastClass"].endswith("ok")
    assert "Synced 1 workspace file(s)" in mixed["toast"]
    assert "1 unchanged skipped" in mixed["toast"]


# -----------------------------------------------------------------------------
# 2. HTTP 429 retry with Retry-After, bounded backoff & jitter
# -----------------------------------------------------------------------------


def test_retry_after_parser_and_delay_bounds() -> None:
    now_ts = 1_700_000_000.0
    assert parse_retry_after_seconds("7", now=now_ts) == 7.0
    assert parse_retry_after_seconds("2.5", now=now_ts) == 2.5
    assert parse_retry_after_seconds("-3", now=now_ts) == 0.0
    assert parse_retry_after_seconds("not-a-date", now=now_ts) is None
    assert parse_retry_after_seconds("inf", now=now_ts) is None
    assert parse_retry_after_seconds(None, now=now_ts) is None

    http_date = format_datetime(
        datetime.fromtimestamp(now_ts + 12.0, tz=UTC),
        usegmt=True,
    )
    assert parse_retry_after_seconds(http_date, now=now_ts) == pytest.approx(12.0, abs=0.5)

    # Numeric Retry-After + zero jitter
    assert (
        compute_rate_limit_delay("5", 0, jitter_fn=lambda _a, _b: 0.0)
        == 5.0
    )
    # Huge Retry-After is clamped at MAX_RATE_LIMIT_DELAY_SECONDS
    assert (
        compute_rate_limit_delay("999", 0, jitter_fn=lambda _a, _b: 1.0)
        == MAX_RATE_LIMIT_DELAY_SECONDS
    )
    # Fallback exponential backoff without header: 3.0 -> 6.0 -> 12.0
    assert compute_rate_limit_delay(None, 0, jitter_fn=lambda _a, _b: 0.0) == 3.0
    assert compute_rate_limit_delay(None, 1, jitter_fn=lambda _a, _b: 0.0) == 6.0
    assert compute_rate_limit_delay(None, 2, jitter_fn=lambda _a, _b: 0.0) == 12.0


@pytest.mark.asyncio
async def test_google_notebook_v1_429_retries_and_exhaustion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(v1_mod.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(v1_mod, "compute_rate_limit_delay", lambda hdr, att: float(hdr or (3 * 2**att)))

    future_dt = format_datetime(datetime.now(UTC) + timedelta(seconds=9), usegmt=True)
    responses = iter(
        [
            httpx.Response(429, headers={"Retry-After": "4"}, json={"error": {"message": "Quota"}}),
            httpx.Response(429, json={"error": {"message": "Quota again"}}),
            httpx.Response(200, json={"notebooks": [{"name": "notebooks/nb-ok", "displayName": "OK"}]}),
        ]
    )

    client = GoogleNotebookV1Client(
        config=PluginConfig(gcp_project_id="my-proj-123", notebook_api_access_token="tok"),
        transport=httpx.MockTransport(lambda _req: next(responses)),
    )
    items = await client.list_notebooks()
    assert len(items) == 1
    assert items[0]["notebookId"] == "nb-ok"
    assert sleeps == [4.0, 6.0]

    # Verify HTTP-date Retry-After parses properly via real compute_rate_limit_delay
    monkeypatch.undo()
    parsed = parse_retry_after_seconds(future_dt)
    assert parsed is not None and 0.0 < parsed <= 12.0

    # Exhausting retries raises GoogleNotebookV1Error(code="rate_limited", status_code=429)
    exhaust_sleeps: list[float] = []

    async def fake_sleep_exhaust(delay: float) -> None:
        exhaust_sleeps.append(delay)

    monkeypatch.setattr(v1_mod.asyncio, "sleep", fake_sleep_exhaust)
    attempts = 0

    def always_429(_req: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, headers={"Retry-After": "2"}, json={"error": {"message": "Too many"}})

    c_fail = GoogleNotebookV1Client(
        config=PluginConfig(gcp_project_id="my-proj-123", notebook_api_access_token="tok"),
        transport=httpx.MockTransport(always_429),
    )
    with pytest.raises(GoogleNotebookV1Error) as exc_info:
        await c_fail.list_notebooks()
    assert exc_info.value.status_code == 429
    assert exc_info.value.code == "rate_limited"
    assert attempts == MAX_RATE_LIMIT_RETRIES + 1
    assert len(exhaust_sleeps) == MAX_RATE_LIMIT_RETRIES


@pytest.mark.asyncio
async def test_gcp_enterprise_429_retries_and_exhaustion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(gcp_mod.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(gcp_mod, "compute_rate_limit_delay", lambda hdr, att: float(hdr or (3 * 2**att)))

    responses = iter(
        [
            httpx.Response(429, headers={"Retry-After": "4"}, json={"error": {"message": "Quota"}}),
            httpx.Response(200, json={"notebooks": [{"notebookId": "nb-ent", "title": "Enterprise"}]}),
        ]
    )
    client = GcpNotebookEnterpriseClient(
        config=PluginConfig(gcp_project_number="123456789012", gcp_access_token="tok"),
        transport=httpx.MockTransport(lambda _req: next(responses)),
    )
    listed = await client.list_recently_viewed()
    assert [n["notebookId"] for n in listed] == ["nb-ent"]
    assert sleeps == [4.0]

    def always_429(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "1"})

    c_fail = GcpNotebookEnterpriseClient(
        config=PluginConfig(gcp_project_number="123456789012", gcp_access_token="tok"),
        transport=httpx.MockTransport(always_429),
    )
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        await c_fail.list_recently_viewed()
    assert exc_info.value.response.status_code == 429


# -----------------------------------------------------------------------------
# 3. Complete nextPageToken pagination & single-word title matching
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v1_and_enterprise_full_pagination_and_cycle_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(tmp_path, monkeypatch)

    # 3 pages of notebooks + >10 pages (12 pages) of sources in GoogleNotebookV1Client
    def v1_handler(request: httpx.Request) -> httpx.Response:
        tok = request.url.params.get("pageToken")
        if request.url.path == "/v1/notebooks":
            if tok is None:
                return httpx.Response(
                    200,
                    json={
                        "notebooks": [{"name": "notebooks/nb-1", "displayName": "One"}],
                        "nextPageToken": "tok-2",
                    },
                )
            if tok == "tok-2":
                return httpx.Response(
                    200,
                    json={
                        "notebooks": [{"name": "notebooks/nb-2", "displayName": "Two"}],
                        "nextPageToken": "tok-3",
                    },
                )
            # Repeat token "tok-2" to verify cycle protection stops cleanly
            return httpx.Response(
                200,
                json={
                    "notebooks": [{"name": "notebooks/nb-3", "displayName": "Three"}],
                    "nextPageToken": "tok-2",
                },
            )
        if request.url.path == "/v1/notebooks/nb-1/sources":
            page_idx = int(tok) if tok is not None else 0
            body: dict[str, Any] = {
                "sources": [
                    {
                        "name": f"notebooks/nb-1/sources/src-{page_idx}",
                        "displayName": f"Doc {page_idx}",
                        "state": "ACTIVE",
                        "mimeType": "text/markdown",
                    }
                ]
            }
            if page_idx < 11:
                body["nextPageToken"] = str(page_idx + 1)
            return httpx.Response(200, json=body)
        return httpx.Response(404)

    v1 = GoogleNotebookV1Client(
        config=PluginConfig(gcp_project_id="my-proj-123", notebook_api_access_token="tok"),
        transport=httpx.MockTransport(v1_handler),
    )
    all_nbs = await v1.list_notebooks(page_size=1)
    assert [nb["notebookId"] for nb in all_nbs] == ["nb-1", "nb-2", "nb-3"]

    all_sources = await v1.list_sources("nb-1", page_size=1)
    assert len(all_sources) == 12
    assert all_sources[-1]["sourceId"] == "src-11"

    # 3 pages of notebooks in GcpNotebookEnterpriseClient + query finding page 3 via notebook_list
    def ent_handler(request: httpx.Request) -> httpx.Response:
        tok = request.url.params.get("pageToken")
        if tok is None:
            return httpx.Response(
                200,
                json={
                    "notebooks": [{"notebookId": "e-1", "title": "Alpha"}],
                    "nextPageToken": "p2",
                },
            )
        if tok == "p2":
            return httpx.Response(
                200,
                json={
                    "notebooks": [{"notebookId": "e-2", "title": "Beta"}],
                    "nextPageToken": "p3",
                },
            )
        return httpx.Response(
            200,
            json={"notebooks": [{"notebookId": "e-3", "title": "Roadmap"}]},
        )

    orig_init = GcpNotebookEnterpriseClient.__init__
    transport = httpx.MockTransport(ent_handler)

    def patched_init(self: GcpNotebookEnterpriseClient, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("transport", transport)
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(GcpNotebookEnterpriseClient, "__init__", patched_init)
    monkeypatch.setenv("GCP_PROJECT_NUMBER", "123456789012")
    monkeypatch.setenv("GCP_ACCESS_TOKEN", "tok")

    filtered = await notebook_list(page_size=1, query="roadmap", workspace_dir=str(tmp_path))
    assert filtered["count"] == 1
    assert filtered["notebooks"][0]["notebookId"] == "e-3"


@pytest.mark.asyncio
async def test_notebook_invoke_matches_single_word_titles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(tmp_path, monkeypatch)
    monkeypatch.setattr(
        NotebookRpcBridge,
        "list_notebooks",
        AsyncMock(
            return_value=[
                {"notebookId": "uuid-roadmap", "title": "Roadmap"},
                {"notebookId": "uuid-security", "title": "Sécurité"},
                {"notebookId": "uuid-arch", "title": "System Architecture"},
            ]
        ),
    )

    async def fake_get(self: NotebookRpcBridge, notebook_id: str, **_: Any) -> dict[str, Any]:
        return {"notebookId": notebook_id, "title": f"Title:{notebook_id}", "sources": []}

    monkeypatch.setattr(NotebookRpcBridge, "get_notebook", fake_get)

    res_roadmap = await notebook_invoke(target="roadmap", workspace_dir=str(tmp_path))
    assert res_roadmap["invoked_notebook_id"] == "uuid-roadmap"

    res_sec = await notebook_invoke(target="Sécurité", workspace_dir=str(tmp_path))
    assert res_sec["invoked_notebook_id"] == "uuid-security"

    # Substring single-word match works too
    res_arch = await notebook_invoke(target="Architecture", workspace_dir=str(tmp_path))
    assert res_arch["invoked_notebook_id"] == "uuid-arch"


# -----------------------------------------------------------------------------
# 4. Expired session detection (file, keyring, env, status, doctor & Sidecar UI)
# -----------------------------------------------------------------------------


def test_inspect_session_expiry_cases() -> None:
    now_ts = 1_800_000_000.0
    expired_payload = {
        "cookies": [
            {"name": "SID", "value": "secret-sid", "expires": now_ts - 60},
            {"name": "__Secure-1PSIDTS", "value": "secret-ts", "expires": now_ts + 3600},
        ]
    }
    res_exp = auth_store.inspect_session_expiry(expired_payload, now=now_ts)
    assert res_exp["valid_json"] is True
    assert res_exp["expired"] is True
    assert res_exp["expired_cookies"] == ["SID"]
    assert res_exp["expires_at"] is not None

    # Firefox 142+ millisecond expiry timestamp in the past
    ms_expired = {
        "cookies": [
            {"name": "__Secure-1PSIDTS", "value": "secret", "expires": int((now_ts - 120) * 1000)}
        ]
    }
    assert auth_store.inspect_session_expiry(ms_expired, now=now_ts)["expired"] is True

    # Valid future cookie
    valid_payload = {"cookies": [{"name": "SID", "value": "ok", "expires": now_ts + 7200}]}
    res_ok = auth_store.inspect_session_expiry(valid_payload, now=now_ts)
    assert res_ok["expired"] is False
    assert res_ok["expired_cookies"] == []

    # Non-critical expired cookie does NOT mark session expired if SID is valid
    mixed_ok = {
        "cookies": [
            {"name": "SID", "value": "ok", "expires": now_ts + 7200},
            {"name": "NID", "value": "old", "expires": now_ts - 10},
        ]
    }
    assert auth_store.inspect_session_expiry(mixed_ok, now=now_ts)["expired"] is False

    # Empty cookie list and session cookies (-1, None, 0) stay valid (not expired)
    assert auth_store.inspect_session_expiry({"cookies": []}, now=now_ts)["expired"] is False
    session_cookies = {
        "cookies": [
            {"name": "SID", "value": "s1", "expires": -1},
            {"name": "OSID", "value": "s2", "expires": None},
            {"name": "LSID", "value": "s3", "expires": 0},
        ]
    }
    assert auth_store.inspect_session_expiry(session_cookies, now=now_ts)["expired"] is False
    assert auth_store.inspect_session_expiry("{not-json", now=now_ts)["valid_json"] is False


@pytest.mark.asyncio
async def test_expired_session_surfaced_in_status_doctor_and_sidecar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(tmp_path, monkeypatch)
    ws = tmp_path / "ws"
    ws.mkdir()
    nb_home = tmp_path / "nlm_home"
    prof_dir = nb_home / "profiles" / "default"
    prof_dir.mkdir(parents=True)
    os.chmod(nb_home, 0o700)
    os.chmod(nb_home / "profiles", 0o700)
    os.chmod(prof_dir, 0o700)
    storage_file = prof_dir / "storage_state.json"
    expired_json = json.dumps(
        {
            "cookies": [
                {
                    "name": "SID",
                    "value": "TOP-SECRET-EXPIRED-COOKIE",
                    "expires": int(time.time()) - 3600,
                }
            ]
        }
    )
    storage_file.write_text(expired_json, encoding="utf-8")
    os.chmod(storage_file, 0o600)
    monkeypatch.setenv("NOTEBOOKLM_HOME", str(nb_home))
    monkeypatch.setattr(NotebookRpcBridge, "is_available", staticmethod(lambda: True))

    # 1. notebook_status marks expired session as not ready
    st = await notebook_status(workspace_dir=str(ws))
    assert st["setup_ready"] is False
    assert st["rpc_bridge"]["has_saved_session"] is False
    assert st["rpc_bridge"]["session_present"] is True
    assert st["rpc_bridge"]["session_expired"] is True
    assert st["rpc_bridge"]["expired_cookies"] == ["SID"]

    # 2. doctor reports engine_2.session as warn without leaking cookie value
    report = doctor_mod.run_doctor(
        workspace_dir=ws,
        check_gcloud_services=False,
        fallback_dir=tmp_path / "empty_fb",
        sidecar_data_dirs=[tmp_path / "empty_sc"],
    )
    by_id = {c["id"]: c for c in report["checks"]}
    assert by_id["engine_2.session"]["status"] == "warn"
    assert "expired" in by_id["engine_2.session"]["summary"].lower()
    assert "TOP-SECRET-EXPIRED-COOKIE" not in json.dumps(report)

    # 3. Sidecar /api/status surfaces session_expired without calling keyring in file mode
    monkeypatch.setenv("SIDECAR_QUIET", "1")
    keyring_spy = MagicMock(side_effect=AssertionError("Must not read keyring in file mode"))
    monkeypatch.setattr(auth_store, "read_keyring_secret", keyring_spy)
    server_mod = _load_sidecar_module("sidecar_server_expiry")
    httpd = server_mod.create_server("127.0.0.1", 0, workspace_dir=str(ws))
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        code, sc_st = _http_json(f"http://127.0.0.1:{port}/api/status")
        assert code == 200
        assert sc_st["rpc_bridge"]["session_expired"] is True
        assert sc_st["rpc_bridge"]["has_saved_session"] is False
        assert sc_st["rpc_bridge"]["expired_cookies"] == ["SID"]
        keyring_spy.assert_not_called()
    finally:
        httpd.shutdown()
        httpd.server_close()

    # 4. Sidecar ui.html displays Session Expired badge
    seen = _run_panel_scenario(
        {
            "handler": "refreshAll",
            "answers": {
                "/api/status": {
                    "status": "ok",
                    "attached_notebook": None,
                    "workspace_docs": [],
                    "rpc_bridge": {
                        "notebooklm_py_installed": True,
                        "has_saved_session": False,
                        "session_present": True,
                        "session_expired": True,
                        "expired_cookies": ["SID"],
                        "profile": "default",
                    },
                },
                "/api/notebooks": {"status": "ok", "notebooks": []},
            },
        }
    )
    assert seen["rpcBadge"] == "Session Expired"
    assert "expired" in seen["rpcSub"].lower()


# -----------------------------------------------------------------------------
# 5. Sticky engine / preferred_engine reset on engine="auto"
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_engine_auto_resets_sticky_and_legacy_preferred_engine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(tmp_path, monkeypatch)
    ws = tmp_path / "ws"
    (ws / ".agents").mkdir(parents=True)
    (ws / ".agents" / "notebook.json").write_text(
        json.dumps({"notebook_id": "nb-sticky", "preferred_engine": "rpc_bridge", "title": "Sticky"}),
        encoding="utf-8",
    )

    loaded = load_workspace_binding(ws)
    assert loaded is not None and loaded.engine == "rpc_bridge"

    # Re-attaching with engine="auto" clears sticky preference and drops legacy key
    await notebook_attach("nb-sticky", engine="auto", workspace_dir=str(ws))
    raw_saved = json.loads((ws / ".agents" / "notebook.json").read_text(encoding="utf-8"))
    assert raw_saved["engine"] == "auto"
    assert "preferred_engine" not in raw_saved

    # Verify Official-First routing resumes (Engine 1a takes priority when ready)
    monkeypatch.setenv("GCP_PROJECT_ID", "demo-proj-123")
    monkeypatch.setenv("NOTEBOOK_API_ACCESS_TOKEN", "ya29.fake-token")
    selected, _ = resolve_engine_for_capability(
        OperationCapability.LIST_NOTEBOOKS,
        engine="auto",
        workspace_dir=str(ws),
    )
    assert selected == "google_notebook_v1"

    # CLI attach with -e auto resets sticky engine too
    save_workspace_binding(
        WorkspaceNotebookBinding(notebook_id="nb-sticky", engine="rpc_bridge", title="Sticky"),
        ws,
    )
    args = build_parser().parse_args(["-w", str(ws), "-e", "auto", "attach", "nb-sticky"])
    await _dispatch(args)
    assert load_workspace_binding(ws).engine == "auto"

    # notebook_create with engine="auto" stores "auto" rather than preserving sticky "rpc_bridge"
    save_workspace_binding(
        WorkspaceNotebookBinding(notebook_id="nb-sticky", engine="rpc_bridge", title="Sticky"),
        ws,
    )
    monkeypatch.setattr(
        NotebookRpcBridge,
        "create_notebook",
        AsyncMock(return_value={"notebookId": "nb-new-rpc", "title": "New Auto", "engine": "rpc_bridge"}),
    )
    created = await notebook_create(
        "New Auto",
        attach_to_workspace=True,
        engine="auto",
        workspace_dir=str(ws),
    )
    assert created["notebookId"] == "nb-new-rpc"
    assert load_workspace_binding(ws).engine == "auto"

    # Sidecar UI handleEngineChange posts engine: "auto" to /api/attach
    seen = _run_panel_scenario(
        {
            "handler": "handleEngineChange",
            "attached": {"notebook_id": "nb-sticky", "title": "Sticky", "engine": "rpc_bridge"},
            "engineSelectValue": "auto",
            "answers": {
                "/api/attach": {
                    "status": "attached",
                    "binding": {"notebook_id": "nb-sticky", "title": "Sticky", "engine": "auto"},
                },
                "/api/status": {
                    "status": "ok",
                    "attached_notebook": {"notebook_id": "nb-sticky", "title": "Sticky", "engine": "auto"},
                    "workspace_docs": [],
                },
                "/api/notebooks": {"status": "ok", "notebooks": []},
                "/api/notebook": {"status": "ok", "notebook": {"notebookId": "nb-sticky"}, "sources": []},
                "/api/artifacts": {"status": "ok", "artifacts": []},
            },
        }
    )
    assert "/api/attach" in seen["requests"]
    attach_idx = seen["requests"].index("/api/attach")
    assert seen["bodies"][attach_idx]["engine"] == "auto"
    assert seen["engineSelectValue"] == "auto"


# -----------------------------------------------------------------------------
# 6. In-memory gcloud token cache (~50 min TTL + single HTTP 401 refresh-and-retry)
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gcloud_token_cache_ttl_and_401_refresh_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_gcloud_token_cache()
    tokens = ["tok-1", "tok-2", "tok-3"]
    subproc_calls = 0

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        nonlocal subproc_calls
        assert cmd == ["gcloud", "auth", "print-access-token"]
        subproc_calls += 1
        return SimpleNamespace(stdout=tokens.pop(0) + "\n")

    fake_clock = {"now": 100.0}
    monkeypatch.setattr(config_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(config_mod.time, "monotonic", lambda: fake_clock["now"])

    cfg = PluginConfig(gcp_project_number="123456789012", gcp_access_token=None)
    assert cfg.get_gcloud_token() == "tok-1"
    fake_clock["now"] += 1500.0  # 25 minutes: still cached
    assert cfg.get_gcloud_token() == "tok-1"
    assert subproc_calls == 1

    fake_clock["now"] += 1600.0  # > 50 minutes total: refreshes automatically
    assert cfg.get_gcloud_token() == "tok-2"
    assert subproc_calls == 2

    # GcpNotebookEnterpriseClient transparently refreshes once on HTTP 401
    seen_auth: list[str] = []

    def handler_401(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers["Authorization"])
        if request.headers["Authorization"] == "Bearer tok-2":
            return httpx.Response(401, json={"error": {"message": "Expired"}})
        return httpx.Response(200, json={"notebooks": [{"notebookId": "nb-ok", "title": "OK"}]})

    client = GcpNotebookEnterpriseClient(
        config=cfg,
        transport=httpx.MockTransport(handler_401),
    )
    items = await client.list_recently_viewed()
    assert [nb["notebookId"] for nb in items] == ["nb-ok"]
    assert seen_auth == ["Bearer tok-2", "Bearer tok-3"]
    assert subproc_calls == 3
