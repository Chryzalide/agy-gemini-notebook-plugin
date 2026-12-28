"""Unit tests for Lot 6 (v1.6.1): one regression test per fixed defect.

Covers sharing, local file containment, overwrite and note guardrails, the Google Cloud region,
the scope of Enterprise answers, refusals shown by the sidecar panel, and README commands.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import shlex
import shutil
import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agy_gemini_notebook.cli import _dispatch, build_parser
from agy_gemini_notebook.config import (
    WorkspaceNotebookBinding,
    clear_adc_token_cache,
    load_workspace_binding,
    save_workspace_binding,
    validate_workspace_file_path,
    validate_workspace_output_path,
)
from agy_gemini_notebook.engines.gcp_enterprise_rest import GcpNotebookEnterpriseClient
from agy_gemini_notebook.engines.router import OperationCapability, resolve_engine_for_capability
from agy_gemini_notebook.engines.rpc_bridge import NotebookAuthRequiredError, NotebookRpcBridge
from agy_gemini_notebook.mcp_server import (
    notebook_artifacts,
    notebook_attach,
    notebook_chat,
    notebook_create,
    notebook_list,
    notebook_notes,
    notebook_query,
    notebook_share,
    notebook_sync_files,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PANEL_DIR = REPO_ROOT / "sidecars" / "notebook_context_panel"


@pytest.fixture()
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project with an attached notebook, used as current directory, next to an isolated home."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for name in (
        "AGY_WORKSPACE_DIR",
        "VSCODE_WORKSPACE_FOLDER",
        "GCP_PROJECT_ID",
        "GCP_PROJECT_NUMBER",
        "GCP_LOCATION",
        "GCP_ENDPOINT_LOCATION",
        "GCP_ENGINE_ID",
        "GCP_DATA_STORE_ID",
        "GOOGLE_CLOUD_PROJECT",
        "NOTEBOOK_API_PROJECT_ID",
        "NOTEBOOK_API_ACCESS_TOKEN",
        "NOTEBOOK_STRICT_OFFICIAL_ONLY",
    ):
        monkeypatch.delenv(name, raising=False)
    clear_adc_token_cache()

    root = (tmp_path / "project").resolve()
    (root / ".git").mkdir(parents=True)
    (root / "README.md").write_text("# Project", encoding="utf-8")
    monkeypatch.chdir(root)
    save_workspace_binding(WorkspaceNotebookBinding(notebook_id="nb-1", title="Specs"), root)
    return root


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """The fake `NotebookLMClient` opened by the RPC bridge."""

    async def set_public(_notebook_id: str, public: bool) -> SimpleNamespace:
        return SimpleNamespace(is_public=public)

    async def download_report(_notebook_id: str, path: str, **_: Any) -> str:
        Path(path).write_text("new report", encoding="utf-8")
        return path

    fake = MagicMock()
    fake.sharing.add_user = AsyncMock(return_value=SimpleNamespace(is_public=False))
    fake.sharing.remove_user = AsyncMock(return_value=SimpleNamespace(is_public=False))
    fake.sharing.set_public = AsyncMock(side_effect=set_public)
    fake.notebooks.get_share_url.return_value = "https://notebooklm.google.com/notebook/nb-1"
    fake.notebooks.get = AsyncMock(return_value=SimpleNamespace(title="Specs"))
    fake.sources.add_file = AsyncMock(return_value=SimpleNamespace(id="src-1", title="README.md"))
    fake.artifacts.download_report = AsyncMock(side_effect=download_report)
    fake.notes.delete = AsyncMock()
    fake.chat.get_conversation_id = AsyncMock(return_value="conv-1")
    fake.chat.get_history = AsyncMock(return_value=[("What is the SLA?", "45 ms.")])

    @asynccontextmanager
    async def open_client(_self: NotebookRpcBridge) -> AsyncIterator[MagicMock]:
        yield fake

    monkeypatch.setattr(NotebookRpcBridge, "_open_client", open_client)
    monkeypatch.setattr(NotebookRpcBridge, "is_available", staticmethod(lambda: True))
    return fake


@pytest.fixture()
def panel() -> ModuleType:
    """The sidecar server module, loaded from its file as Antigravity does."""
    spec = importlib.util.spec_from_file_location("panel_server_lot6", PANEL_DIR / "server.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# -----------------------------------------------------------------------------
# 1. Sharing
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "permission"),
    [("PROJECT_ROLE_READER", "VIEWER"), ("PROJECT_ROLE_WRITER", "EDITOR")],
)
async def test_sharing_by_email_invites_one_person_and_keeps_the_link_closed(
    project: Path, client: MagicMock, role: str, permission: str
) -> None:
    from notebooklm import SharePermission

    res = await notebook_share(email="ana@example.com", role=role, notify_via_email=False)

    client.sharing.add_user.assert_awaited_once_with(
        "nb-1", "ana@example.com", permission=SharePermission[permission], notify=False
    )
    client.sharing.set_public.assert_not_awaited()
    assert (res["status"], res["email"], res["public"]) == ("shared", "ana@example.com", False)


@pytest.mark.asyncio
async def test_not_shared_role_revokes_the_access(project: Path, client: MagicMock) -> None:
    res = await notebook_share(email="ana@example.com", role="PROJECT_ROLE_NOT_SHARED")

    client.sharing.remove_user.assert_awaited_once_with("nb-1", "ana@example.com")
    client.sharing.set_public.assert_not_awaited()
    assert res["status"] == "revoked"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_args", "reason"),
    [
        ({}, "Nothing to share"),
        ({"email": "  "}, "Nothing to share"),
        ({"email": "ana@example.com", "public": True}, "not both"),
        ({"email": "ana@example.com, bob@example.com"}, "single address"),
        ({"email": "ana@example.com", "role": "PROJECT_ROLE_OWNER"}, "Unsupported role"),
    ],
)
async def test_ambiguous_sharing_is_refused_instead_of_going_public(
    project: Path, client: MagicMock, request_args: dict[str, Any], reason: str
) -> None:
    with pytest.raises(ValueError, match=reason):
        await notebook_share(**request_args)

    client.sharing.set_public.assert_not_awaited()
    client.sharing.add_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_public_link_requires_confirmation(project: Path, client: MagicMock) -> None:
    asked = await notebook_share(public=True)
    assert asked["status"] == "confirmation_required"
    assert (asked["action"], asked["targets"]) == ("make_notebook_public", ["nb-1"])
    client.sharing.set_public.assert_not_awaited()

    opened = await notebook_share(public=True, confirm=True)
    assert opened["public"] is True
    client.sharing.set_public.assert_awaited_once_with("nb-1", public=True)

    closed = await notebook_share(public=False)
    assert closed["public"] is False


@pytest.mark.asyncio
async def test_sharing_reports_what_google_did(project: Path, client: MagicMock) -> None:
    bridge = NotebookRpcBridge()

    # An organization policy can keep the link closed although the call succeeds.
    client.sharing.set_public = AsyncMock(return_value=SimpleNamespace(is_public=False))
    res = await bridge.share_notebook("nb-1", public=True)
    assert res["public"] is False

    # `notebooklm-py` before 0.3.0 has no sharing API at all.
    client.sharing = None
    with pytest.raises(RuntimeError, match="nothing was changed"):
        await bridge.share_notebook("nb-1", public=True)


# -----------------------------------------------------------------------------
# 2. Local files stay inside the project
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upload_without_workspace_dir_stays_inside_the_project(
    project: Path, client: MagicMock
) -> None:
    outside = project.parent / "outside.md"
    outside.write_text("private", encoding="utf-8")

    with pytest.raises(ValueError, match="outside the active workspace") as refusal:
        await notebook_sync_files([str(outside)])

    assert "workspace_dir" in str(refusal.value)
    client.sources.add_file.assert_not_awaited()


@pytest.mark.parametrize("workspace", ["~", "~/..", "/"])
def test_home_and_its_parents_are_not_a_project(project: Path, workspace: str) -> None:
    note = Path.home() / "note.md"
    note.write_text("private", encoding="utf-8")

    with pytest.raises(ValueError, match="not a project folder"):
        validate_workspace_file_path(note, workspace)
    with pytest.raises(ValueError, match="not a project folder"):
        validate_workspace_output_path(Path.home() / "new.md", workspace)


@pytest.mark.parametrize("folder", [".ssh", ".aws", ".config/gcloud"])
def test_credential_folders_are_refused_even_as_workspace(project: Path, folder: str) -> None:
    store = Path.home() / folder
    store.mkdir(parents=True)
    (store / "config").write_text("secret", encoding="utf-8")

    with pytest.raises(ValueError, match="not permitted"):
        validate_workspace_file_path("config", store)


@pytest.mark.parametrize(
    "name",
    [
        ".docker/config.json",
        ".env-prod",
        ".envrc",
        ".git-credentials",
        ".htpasswd",
        ".kube/config",
        ".netrc",
        ".npmrc",
        ".pgpass",
        ".pypirc",
        "SERVER.PEM",
        "application_default_credentials.json",
        "client_secret_1234.json",
        "config/secrets.yaml",
        "cookies.txt",
        "credentials.json",
        "deploy_rsa",
        "id_ecdsa",
        "prod.env",
        "prod.tfvars",
        "release.keystore",
        "server.key",
        "service-account.json",
        "signing.p12",
        "terraform.tfstate",
        "terraform.tfstate.backup",
        "token.json",
        "vault.kdbx",
    ],
)
def test_files_named_like_secrets_are_not_uploaded(project: Path, name: str) -> None:
    secret = project / name
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text("secret", encoding="utf-8")

    with pytest.raises(ValueError, match="not permitted"):
        validate_workspace_file_path(name, project)


PEM_KEY = "-----BEGIN " + "PRIVATE KEY-----\nMII"


@pytest.mark.parametrize(
    ("name", "content"),
    [
        # Google's default name for a service account key says nothing about what it holds.
        ("acme-prod-4f1c2d3e4a5b.json", json.dumps({"private_key": PEM_KEY})),
        ("deploy-key", PEM_KEY),
    ],
)
def test_private_key_is_recognized_by_its_content(project: Path, name: str, content: str) -> None:
    (project / name).write_text(content, encoding="utf-8")

    with pytest.raises(ValueError, match="private key"):
        validate_workspace_file_path(name, project)


def test_documentation_may_quote_a_key_header(project: Path) -> None:
    (project / "ssh.md").write_text(f"# Keys\n\n{PEM_KEY}", encoding="utf-8")
    assert validate_workspace_file_path("ssh.md", project) == project / "ssh.md"


@pytest.mark.parametrize(
    "name",
    ["docs/credentials.md", "docs/key-rotation.md", "env.md", "id_mapping.csv", "tokenizer.json"],
)
def test_ordinary_documents_are_still_uploaded(project: Path, name: str) -> None:
    document = project / name
    document.parent.mkdir(parents=True, exist_ok=True)
    document.write_text("{}", encoding="utf-8")

    assert validate_workspace_file_path(name, project) == document


def test_relative_paths_work_from_a_subfolder(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / "docs").mkdir()
    (project / "docs" / "guide.md").write_text("guide", encoding="utf-8")
    monkeypatch.chdir(project / "docs")

    assert validate_workspace_file_path("guide.md") == project / "docs" / "guide.md"
    assert validate_workspace_file_path("README.md") == project / "README.md"


@pytest.mark.asyncio
async def test_one_refused_file_stops_the_whole_upload(project: Path, client: MagicMock) -> None:
    (project / ".env").write_text("TOKEN=secret", encoding="utf-8")

    with pytest.raises(ValueError, match="not permitted"):
        await notebook_sync_files(["README.md", ".env"])

    client.sources.add_file.assert_not_awaited()


# -----------------------------------------------------------------------------
# 3. Replacing files and deleting notes need an explicit agreement
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "write",
    [
        lambda **kw: notebook_artifacts(action="download", artifact_type="report", **kw),
        lambda **kw: notebook_chat(action="export", **kw),
    ],
    ids=["artifact-download", "chat-export"],
)
async def test_existing_file_is_replaced_only_after_confirmation(
    project: Path, client: MagicMock, write: Any
) -> None:
    makefile = project / "Makefile"
    makefile.write_text("test:", encoding="utf-8")

    asked = await write(output_path="Makefile")
    assert asked["status"] == "confirmation_required"
    assert (asked["action"], asked["targets"]) == ("overwrite_file", [str(makefile)])
    assert makefile.read_text(encoding="utf-8") == "test:"

    await write(output_path="Makefile", confirm=True)
    assert makefile.read_text(encoding="utf-8") != "test:"


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [".github/workflows/ci.yml", ".vscode/tasks.json", ".mcp.json"])
async def test_hidden_settings_are_never_written(
    project: Path, client: MagicMock, target: str
) -> None:
    with pytest.raises(ValueError, match="protected or sensitive"):
        await notebook_artifacts(
            action="download", artifact_type="report", output_path=target, confirm=True
        )
    assert not (project / target).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["delete", " DELETE "])
async def test_note_deletion_requires_confirmation(
    project: Path, client: MagicMock, action: str
) -> None:
    asked = await notebook_notes(action=action, note_id="note-1")
    assert asked["status"] == "confirmation_required"
    assert (asked["action"], asked["targets"]) == ("delete_note", ["note-1"])
    client.notes.delete.assert_not_awaited()

    await notebook_notes(action=action, note_id="note-1", confirm=True)
    client.notes.delete.assert_awaited_once_with("nb-1", "note-1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [
        "notes delete --note-id note-1",
        "artifacts download report README.md",
        "chat export -o README.md",
    ],
)
async def test_cli_asks_first_then_obeys_confirm(
    project: Path, client: MagicMock, command: str
) -> None:
    asked = await _dispatch(build_parser().parse_args(command.split()))
    assert asked["status"] == "confirmation_required"

    done = await _dispatch(build_parser().parse_args([*command.split(), "--confirm"]))
    assert done.get("status") != "confirmation_required"


# -----------------------------------------------------------------------------
# 4. Google Cloud region and other binding settings
# -----------------------------------------------------------------------------

ENTERPRISE_SETTINGS = {
    "gcp_project_number": "123456789012",
    "gcp_location": "eu",
    "gcp_endpoint_location": "eu",
    "gcp_engine_id": "app-1",
    "strict_official_only": True,
}


def _settings(project: Path) -> dict[str, Any]:
    binding = load_workspace_binding(project)
    assert binding is not None
    return binding.model_dump(include=set(ENTERPRISE_SETTINGS))


@pytest.mark.asyncio
async def test_attaching_another_notebook_keeps_the_enterprise_settings(project: Path) -> None:
    save_workspace_binding(
        WorkspaceNotebookBinding(notebook_id="nb-1", **ENTERPRISE_SETTINGS), project
    )
    await notebook_attach("nb-2")
    assert _settings(project) == ENTERPRISE_SETTINGS


def test_filtering_sources_in_the_panel_keeps_the_enterprise_settings(
    project: Path, panel: ModuleType
) -> None:
    save_workspace_binding(
        WorkspaceNotebookBinding(notebook_id="nb-1", **ENTERPRISE_SETTINGS), project
    )
    payload = {"notebook_id": "nb-2", "active_source_ids": ["src-1"]}
    asyncio.run(panel.api_toggle_sources(payload, workspace_dir=str(project)))
    assert _settings(project) == ENTERPRISE_SETTINGS


@pytest.mark.asyncio
async def test_created_notebook_remembers_its_region(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = AsyncMock(return_value={"notebookId": "nb-new", "title": "New"})
    monkeypatch.setattr(GcpNotebookEnterpriseClient, "create_notebook", created)
    monkeypatch.setenv("GCP_PROJECT_NUMBER", "123456789012")
    monkeypatch.setenv("GCP_LOCATION", "eu")
    monkeypatch.setenv("GCP_ENDPOINT_LOCATION", "eu")

    await notebook_create("New")

    settings = _settings(project)
    assert (settings["gcp_location"], settings["gcp_endpoint_location"]) == ("eu", "eu")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored",
    [{}, {"gcp_location": "global", "gcp_endpoint_location": "global"}],
    ids=["no-region", "global-written-by-v1.6.0"],
)
async def test_environment_region_still_applies_once_attached(
    project: Path, monkeypatch: pytest.MonkeyPatch, stored: dict[str, str]
) -> None:
    monkeypatch.setenv("GCP_LOCATION", "eu")
    monkeypatch.setenv("GCP_ENDPOINT_LOCATION", "eu")
    (project / ".agents" / "notebook.json").write_text(
        json.dumps({"notebook_id": "nb-1", **stored}), encoding="utf-8"
    )

    await notebook_attach("nb-2")

    _, bundle = resolve_engine_for_capability(OperationCapability.GET_NOTEBOOK)
    assert (bundle.enterprise.location, bundle.enterprise.endpoint_location) == ("eu", "eu")


# -----------------------------------------------------------------------------
# 5. Enterprise answers cover the whole Discovery Engine app
# -----------------------------------------------------------------------------


@pytest.fixture()
def enterprise_app(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def query_enterprise(_self: GcpNotebookEnterpriseClient, **_: Any) -> dict[str, Any]:
        return {"status": "ok", "engine": "gcp_enterprise_rest", "answer": "42"}

    monkeypatch.setattr(GcpNotebookEnterpriseClient, "query_enterprise", query_enterprise)
    monkeypatch.setenv("GCP_PROJECT_NUMBER", "123456789012")
    monkeypatch.setenv("GCP_ENGINE_ID", "app-1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("engine", "rpc_outcome"),
    [
        ("gcp_rest", None),
        ("rpc_bridge", NotebookAuthRequiredError("session expired")),
        ("rpc_bridge", {"status": "rpc_unavailable"}),
    ],
    ids=["direct", "rpc-session-expired", "rpc-not-installed"],
)
async def test_enterprise_answer_says_it_covers_the_whole_app(
    enterprise_app: None, monkeypatch: pytest.MonkeyPatch, engine: str, rpc_outcome: Any
) -> None:
    query_rpc = AsyncMock(side_effect=[rpc_outcome])
    monkeypatch.setattr(NotebookRpcBridge, "query_notebook", query_rpc)

    res = await notebook_query("What is the SLA?", source_ids=["src-1"], engine=engine)

    assert res["answer"] == "42"
    assert res["answer_scope"] == "discovery_engine_app"
    assert res["requested_notebook_id"] == "nb-1"
    assert res["ignored_parameters"] == ["source_ids"]
    assert "not only the requested notebook" in res["warning"]
    assert res["compliance_status"] == "official_google_cloud_api"


@pytest.mark.asyncio
async def test_enterprise_cross_query_warns_against_comparing_notebooks(
    enterprise_app: None,
) -> None:
    res = await notebook_query("Compare", notebook_ids=["nb-1", "nb-2"], engine="gcp_rest")

    assert "cannot be compared" in res["warning"]
    assert {item["answer_scope"] for item in res["results"]} == {"discovery_engine_app"}


# -----------------------------------------------------------------------------
# 6. Sidecar panel: refusals are shown, files are never replaced
# -----------------------------------------------------------------------------

GOOGLE_REFUSAL = {
    "status": "official_api_error",
    "error": "403 WORKSPACE_ACCOUNT_NOT_SUPPORTED",
    "remediation": "Use a personal Google Account.",
}
LIMITATION = {
    "status": "official_api_limitation",
    "error": "Operation is not exposed by the official API.",
    "remediation": "Connect Engine 2.",
}


@pytest.mark.parametrize("refusal", [GOOGLE_REFUSAL, LIMITATION], ids=lambda r: r["status"])
@pytest.mark.parametrize(
    ("endpoint", "tool", "payload"),
    [
        ("api_list_notebooks", "notebook_list", None),
        ("api_get_notebook", "notebook_get", None),
        ("api_list_artifacts", "notebook_artifacts", None),
        ("api_create_notebook", "notebook_create", {"title": "New"}),
        ("api_sync_workspace_docs", "notebook_sync_files", {"file_paths": ["README.md"]}),
        (
            "api_download_artifact",
            "notebook_artifacts",
            {"artifact_type": "report", "output_path": "docs/report.md"},
        ),
    ],
)
def test_panel_server_forwards_every_refusal(
    project: Path,
    panel: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    refusal: dict[str, str],
    endpoint: str,
    tool: str,
    payload: dict[str, Any] | None,
) -> None:
    monkeypatch.setattr(panel, tool, AsyncMock(return_value=dict(refusal)))
    args = () if payload is None else (payload,)

    res = asyncio.run(getattr(panel, endpoint)(*args, workspace_dir=str(project)))

    assert {key: res.get(key) for key in refusal} == refusal


def test_panel_download_never_replaces_a_file(
    project: Path, panel: ModuleType, client: MagicMock
) -> None:
    folder = project / "docs"
    folder.mkdir()
    for name in ("report.md", "report-2.md"):
        (folder / name).write_text("mine", encoding="utf-8")

    payload = {"artifact_type": "report", "output_path": "docs/report.md"}
    res = asyncio.run(panel.api_download_artifact(payload, workspace_dir=str(project)))

    assert res["status"] == "downloaded"
    assert res["relativeOutputPath"] == "docs/report-3.md"
    assert (folder / "report.md").read_text(encoding="utf-8") == "mine"
    assert (folder / "report-2.md").read_text(encoding="utf-8") == "mine"


def test_panel_uploads_nothing_when_no_document_is_ticked(
    project: Path, panel: ModuleType, client: MagicMock
) -> None:
    with pytest.raises(ValueError, match="selected"):
        asyncio.run(
            panel.api_sync_workspace_docs({"file_paths": []}, workspace_dir=str(project))
        )
    client.sources.add_file.assert_not_awaited()


def _use_panel(handler: str, answers: dict[str, Any], **scenario: Any) -> dict[str, Any]:
    """Run one handler of `ui.html` in Node.js and return what the user would see."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is needed to run the panel script")
    done = subprocess.run(
        [
            node,
            str(REPO_ROOT / "tests" / "panel_harness.js"),
            str(PANEL_DIR / "ui.html"),
            json.dumps({"handler": handler, "answers": answers, **scenario}),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize(
    ("handler", "route", "answer", "reason"),
    [
        ("handleCreateNotebook", "/api/create", GOOGLE_REFUSAL, GOOGLE_REFUSAL["error"]),
        ("handleSyncWorkspaceDocs", "/api/sync", GOOGLE_REFUSAL, GOOGLE_REFUSAL["error"]),
        ("refreshAll", "/api/notebooks", GOOGLE_REFUSAL, GOOGLE_REFUSAL["error"]),
        (
            # An older session can still exist when the new import fails.
            "handleRpcLogin",
            "/api/login",
            {"status": "login_failed", "authenticated": True, "error": "Browser profile locked"},
            "Browser profile locked",
        ),
        (
            "handleOpenSystemBrowser",
            "/api/login",
            {"status": "browser_opened", "opened": False, "url": "https://notebooklm.google.com/"},
            "no browser could be started",
        ),
    ],
    ids=["create", "sync", "list", "session-import", "open-browser"],
)
def test_panel_shows_the_refusal_not_a_success(
    handler: str, route: str, answer: dict[str, Any], reason: str
) -> None:
    seen = _use_panel(handler, {route: answer})
    assert reason in seen["toast"]
    assert seen["toastClass"].endswith("err")


@pytest.mark.parametrize("refusal", [GOOGLE_REFUSAL, LIMITATION], ids=lambda r: r["status"])
def test_panel_does_not_present_a_refusal_as_an_empty_notebook(refusal: dict[str, str]) -> None:
    seen = _use_panel("refreshAll", {"/api/notebook": refusal, "/api/artifacts": refusal})
    assert refusal["error"] in seen["sources"]
    assert refusal["error"] in seen["artifacts"]


@pytest.mark.asyncio
async def test_strict_mode_does_not_blame_google_for_an_operation_it_exposes(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NOTEBOOK_STRICT_OFFICIAL_ONLY", "1")
    listing = await notebook_list()
    assert "Strict official-only mode" in listing["error"]
    assert "not yet exposed" not in listing["error"]

    query = await notebook_query("What is the SLA?")
    assert "not yet exposed" in query["error"]


def test_panel_invites_to_connect_before_the_first_sign_in() -> None:
    seen = _use_panel("refreshAll", {"/api/notebooks": {"status": "auth_required"}})
    assert "Connect an engine above" in seen["notebooks"]
    assert seen["toast"] == ""


def test_panel_sends_nothing_when_no_document_is_ticked() -> None:
    seen = _use_panel("handleSyncWorkspaceDocs", {}, ticked=[])
    assert seen["requests"] == []
    assert seen["toastClass"].endswith("err")


def test_panel_still_announces_real_successes() -> None:
    answer = {"status": "created", "notebook": {"notebookId": "nb-2", "title": "New notebook"}}
    seen = _use_panel("handleCreateNotebook", {"/api/create": answer})
    assert seen["toast"] == 'Created & attached "New notebook"'
    assert seen["toastClass"].endswith("ok")


# -----------------------------------------------------------------------------
# 7. README commands
# -----------------------------------------------------------------------------


def _readme_commands() -> list[str]:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```bash\n(.*?)```", readme, flags=re.DOTALL)
    lines = [line.strip().removeprefix(".venv/bin/") for block in blocks for line in block.splitlines()]
    return sorted({line for line in lines if line.startswith("agy-gemini-notebook ")})


@pytest.mark.parametrize("command", _readme_commands())
def test_readme_command_is_accepted_by_the_cli(command: str) -> None:
    build_parser().parse_args(shlex.split(command, comments=True)[1:])
