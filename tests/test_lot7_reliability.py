"""Regression tests for Lot 7 (v1.7.0): Sidecar reliability, headless login, JSONC, wheel hygiene & workspace resilience."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import textwrap
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import httpx
import pytest

import agy_gemini_notebook.doctor as doctor_mod
import agy_gemini_notebook.engines.google_notebook_v1 as v1_mod
import agy_gemini_notebook.engines.rpc_bridge as rpc_mod
import agy_gemini_notebook.harness_setup as hs
from agy_gemini_notebook import __version__, auth_store
from agy_gemini_notebook.config import (
    CorruptWorkspaceBindingError,
    NotebookNotFoundError,
    WorkspaceNotebookBinding,
    clear_adc_token_cache,
    describe_environment,
    get_binding_path,
    load_workspace_binding,
    resolve_workspace_dir,
    save_workspace_binding,
    workspace_path_from_uri,
)
from agy_gemini_notebook.engines.gcp_enterprise_rest import GcpNotebookEnterpriseClient
from agy_gemini_notebook.engines.rpc_bridge import NotebookRpcBridge
from agy_gemini_notebook.mcp_server import (
    notebook_attach,
    notebook_delete,
    notebook_get,
    notebook_list,
    notebook_query,
    notebook_search_sources,
    notebook_status,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PANEL_DIR = REPO_ROOT / "sidecars" / "notebook_context_panel"
_DIRECT_OPENER = build_opener(ProxyHandler({}))


def _load_sidecar_module(name: str = "sidecar_server_lot7") -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, PANEL_DIR / "server.py")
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


def _run_panel_scenario(scenario: dict[str, Any]) -> dict[str, Any]:
    node = shutil.which("node")
    assert node is not None, "Node.js is required to run panel_harness.js"
    done = subprocess.run(
        [node, str(REPO_ROOT / "tests" / "panel_harness.js"), str(PANEL_DIR / "ui.html"), json.dumps(scenario)],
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
        "NOTEBOOK_API_PROJECT_ID",
        "NOTEBOOK_API_ACCESS_TOKEN",
        "NOTEBOOK_STRICT_OFFICIAL_ONLY",
    ):
        monkeypatch.delenv(var, raising=False)
    clear_adc_token_cache()
    return home


# -----------------------------------------------------------------------------
# 1. Sidecar open workspace targeting (file:// URIs, unscoped CWD guard, SDK)
# -----------------------------------------------------------------------------


def test_workspace_uri_resolution_and_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_env(tmp_path, monkeypatch)
    ws = tmp_path / "My Project Folder"
    ws.mkdir()

    file_uri = ws.as_uri()
    assert "%20" in file_uri
    assert workspace_path_from_uri(file_uri) == ws.resolve()
    assert resolve_workspace_dir(file_uri) == ws.resolve()
    assert get_binding_path(file_uri) == ws.resolve() / ".agents" / "notebook.json"

    remote_uri = f"vscode-remote://ssh-remote+box{file_uri.removeprefix('file://')}"
    assert workspace_path_from_uri(remote_uri) == ws.resolve()

    env = describe_environment(file_uri)
    assert env["workspace_dir"] == str(ws.resolve())
    assert env["workspace_name"] == "My Project Folder"
    assert env["binding_error"] is None

    with pytest.raises(ValueError, match="non-local file URI"):
        workspace_path_from_uri("file://evil.example/share")
    with pytest.raises(ValueError, match="Unsupported workspace URI scheme"):
        workspace_path_from_uri("https://example.com/repo")


def test_sidecar_unscoped_cwd_guard_and_file_uri_attach(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(tmp_path, monkeypatch)
    monkeypatch.setenv("SIDECAR_QUIET", "1")
    monkeypatch.chdir(PANEL_DIR)

    project = tmp_path / "open project"
    project.mkdir()
    (project / "README.md").write_text("# Open Project\n", encoding="utf-8")

    server_mod = _load_sidecar_module("sidecar_server_unscoped")
    httpd = server_mod.create_server("127.0.0.1", 0)
    port = httpd.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    try:
        # Unscoped GET /api/status must not expose the plugin checkout as the active workspace
        code, st = _http_json(f"{base_url}/api/status")
        assert code == 200
        assert st["workspace_dir"] is None
        assert st["workspace_name"] is None
        assert st["attached_notebook"] is None
        assert st["workspace_docs"] == []

        # Unscoped POST /api/attach must be refused instead of writing into REPO_ROOT
        code, refused = _http_json(
            f"{base_url}/api/attach",
            method="POST",
            payload={"notebook_id": "nb-wrong", "title": "Should Fail"},
        )
        assert code == 400
        assert "No active workspace folder" in refused["error"]

        # Passing the open project's file:// URI targets that project accurately
        ws_uri = project.as_uri()
        code, st_ws = _http_json(f"{base_url}/api/status?workspace_dir={ws_uri}")
        assert code == 200
        assert st_ws["workspace_dir"] == str(project.resolve())
        assert st_ws["workspace_name"] == "open project"
        assert st_ws["workspace_docs"] == ["README.md"]

        code, attached = _http_json(
            f"{base_url}/api/attach",
            method="POST",
            payload={"workspace_dir": ws_uri, "notebook_id": "nb-open", "title": "Open NB"},
        )
        assert code == 200
        assert attached["status"] == "attached"
        assert (project / ".agents" / "notebook.json").is_file()
        assert not (REPO_ROOT / ".agents" / "notebook.json").exists() or (
            load_workspace_binding(REPO_ROOT) is None
            or load_workspace_binding(REPO_ROOT).notebook_id != "nb-open"
        )
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_panel_ui_uses_get_workspace_uris_and_on_workspace_change() -> None:
    seen = _run_panel_scenario(
        {
            "handler": "initSidecar",
            "attached": None,
            "workspaceUris": ["file:///workspaces/alpha%20app"],
            "nextWorkspaceUris": ["file:///workspaces/beta%20app"],
            "answers": {
                "/api/status": {
                    "status": "ok",
                    "attached_notebook": None,
                    "workspace_docs": [],
                },
                "/api/notebooks": {"status": "ok", "notebooks": []},
            },
        }
    )
    assert seen["workspaceName"] == "beta app"
    assert any("workspace_dir=file%3A%2F%2F%2Fworkspaces%2Falpha%2520app" in u for u in seen["requestsWithQuery"])
    assert any("workspace_dir=file%3A%2F%2F%2Fworkspaces%2Fbeta%2520app" in u for u in seen["requestsWithQuery"])


# -----------------------------------------------------------------------------
# 2. Sidecar .venv Python re-exec and ABI safety
# -----------------------------------------------------------------------------


def test_sidecar_venv_reexec_and_abi_matching(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server_mod = _load_sidecar_module("sidecar_server_venv")

    fake_repo = tmp_path / "repo"
    wrong_site = fake_repo / ".venv" / "lib" / "python3.99" / "site-packages"
    right_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    right_site = fake_repo / ".venv" / "lib" / right_ver / "site-packages"
    wrong_site.mkdir(parents=True)
    right_site.mkdir(parents=True)

    matched = server_mod._matching_venv_site_packages(fake_repo)
    assert matched == [right_site]
    assert wrong_site not in matched

    # Local notebooklm.py shim directory must be stripped from sys.path
    monkeypatch.setattr(sys, "path", [str(PANEL_DIR), *sys.path])
    server_mod._strip_sidecar_dir_from_sys_path(PANEL_DIR)
    assert all(Path(p).resolve() != PANEL_DIR.resolve() for p in sys.path if p)

    # _maybe_reexec_in_venv must pass the unresolved .venv python launcher path
    venv_bin = fake_repo / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    venv_bin.mkdir(parents=True)
    venv_py = venv_bin / ("python.exe" if os.name == "nt" else "python")
    if os.name == "nt":
        venv_py.write_bytes(b"")
    else:
        real_py = tmp_path / "system-python"
        real_py.write_text("#!/bin/sh\n", encoding="utf-8")
        real_py.chmod(0o755)
        venv_py.symlink_to(real_py)

    captured: list[tuple[str, list[str]]] = []
    monkeypatch.delenv("_AGY_SIDECAR_VENV_REEXEC", raising=False)
    if os.name == "nt":
        def fake_call(args: list[str]) -> int:
            captured.append((args[0], list(args)))
            return 0

        monkeypatch.setattr(server_mod.subprocess, "call", fake_call)
    else:
        monkeypatch.setattr(os, "execv", lambda path, args: captured.append((path, list(args))))
    monkeypatch.setattr(server_mod, "_is_running_in_repo_venv", lambda _root: False)

    if os.name == "nt":
        with pytest.raises(SystemExit) as exc_info:
            server_mod._maybe_reexec_in_venv(fake_repo, argv=["--test"])
        assert exc_info.value.code == 0
    else:
        server_mod._maybe_reexec_in_venv(fake_repo, argv=["--test"])
    assert len(captured) == 1
    exec_path, exec_args = captured[0]
    assert exec_path == str(venv_py)
    assert exec_args[0] == str(venv_py)
    assert exec_args[-1] == "--test"
    assert os.environ.get("_AGY_SIDECAR_VENV_REEXEC") == "1"

    # Guard prevents re-exec loop when sentinel env var is already set
    captured.clear()
    assert server_mod._maybe_reexec_in_venv(fake_repo, argv=[]) is False
    assert captured == []


# -----------------------------------------------------------------------------
# 3. Headless --no-launch-browser OAuth URL streaming
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_official_api_login_streams_oauth_url_before_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(tmp_path, monkeypatch)
    fake_gcloud_dir = tmp_path / "bin"
    fake_gcloud_dir.mkdir()
    oauth_url = "https://accounts.google.com/o/oauth2/auth?client_id=demo&scope=notebook"
    fake_gcloud = fake_gcloud_dir / "gcloud"
    fake_gcloud.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import sys
            if sys.argv[1:3] == ["services", "enable"]:
                raise SystemExit(0)
            if "--no-launch-browser" in sys.argv:
                sys.stderr.write("Go to the following link in your browser:\\n{oauth_url}\\n")
                sys.stderr.write("Enter authorization code: ")
                sys.stderr.flush()
                code = sys.stdin.readline().strip()
                if not code:
                    sys.stderr.write("\\nMissing authorization code\\n")
                    raise SystemExit(1)
                sys.stdout.write(f"Saved credentials for {{code}}\\n")
                raise SystemExit(0)
            raise SystemExit(2)
            """
        ),
        encoding="utf-8",
    )
    fake_gcloud.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_gcloud_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setattr(v1_mod.PluginConfig, "has_notebook_v1_token", lambda self: True)

    # Interactive test: verify URL is flushed to prompt_stream BEFORE we write the code to stdin
    url_seen = asyncio.Event()
    collected_prompt = io.StringIO()
    proc_holder: dict[str, Any] = {}
    proc_ready = asyncio.Event()

    class _SignalingStream:
        def write(self, text: str) -> int:
            collected_prompt.write(text)
            if oauth_url in collected_prompt.getvalue():
                url_seen.set()
            return len(text)

        def flush(self) -> None:
            pass

    real_exec = asyncio.create_subprocess_exec

    async def _exec_with_pipe(*cmd: str, **kwargs: Any) -> Any:
        if cmd[0] == "gcloud" and "--no-launch-browser" in cmd:
            if kwargs.get("stdin") is None:
                kwargs["stdin"] = asyncio.subprocess.PIPE
            if os.name == "nt":
                proc = await real_exec(sys.executable, str(fake_gcloud), *cmd[1:], **kwargs)
            else:
                proc = await real_exec(*cmd, **kwargs)
            if kwargs.get("stdin") == asyncio.subprocess.PIPE:
                proc_holder["proc"] = proc
                proc_ready.set()
            return proc
        if cmd[0] == "gcloud" and os.name == "nt":
            return await real_exec(sys.executable, str(fake_gcloud), *cmd[1:], **kwargs)
        return await real_exec(*cmd, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _exec_with_pipe)

    async def _feed_code_after_url() -> None:
        await asyncio.wait_for(url_seen.wait(), timeout=5.0)
        await asyncio.wait_for(proc_ready.wait(), timeout=5.0)
        proc = proc_holder["proc"]
        assert proc.stdin is not None
        proc.stdin.write(b"auth-code-123\n")
        await proc.stdin.drain()
        proc.stdin.close()

    login_res, _ = await asyncio.gather(
        v1_mod.official_api_login(
            project_id="my-proj-123",
            no_launch_browser=True,
            enable_service=False,
            interactive_stdin=True,
            prompt_stream=_SignalingStream(),
        ),
        _feed_code_after_url(),
    )

    assert login_res["status"] == "authenticated"
    assert login_res["oauth_url"] == oauth_url
    assert oauth_url in collected_prompt.getvalue()

    # Non-interactive test: never hangs on stdin, still captures oauth_url + remediation
    non_int_prompt = io.StringIO()
    non_int = await v1_mod.official_api_login(
        project_id="my-proj-123",
        no_launch_browser=True,
        enable_service=False,
        interactive_stdin=False,
        prompt_stream=non_int_prompt,
    )
    assert non_int["status"] == "login_failed"
    assert non_int["oauth_url"] == oauth_url
    assert "remediation" in non_int
    assert oauth_url in non_int_prompt.getvalue()


# -----------------------------------------------------------------------------
# 4. Multi-harness JSONC support & setup.sh incomplete .venv repair
# -----------------------------------------------------------------------------


def test_install_harness_merges_vscode_jsonc_and_rejects_unterminated_comment(
    tmp_path: Path,
) -> None:
    home_dir = tmp_path / "home"
    ws_dir = tmp_path / "ws"
    (ws_dir / ".vscode").mkdir(parents=True)
    home_dir.mkdir()

    jsonc_path = ws_dir / ".vscode" / "mcp.json"
    jsonc_content = (
        "\ufeff// VS Code MCP configuration (JSONC)\n"
        "{\n"
        "  /* block comment\n"
        "     spanning multiple lines */\n"
        '  "inputs": [],\n'
        '  "servers": {\n'
        '    "docs_mcp": {\n'
        '      "type": "stdio",\n'
        '      "command": "echo",\n'
        '      "args": ["https://example.com//keep", "/* not a comment */",],\n'
        "    },\n"
        "  },\n"
        "}\n"
    )
    jsonc_path.write_text(jsonc_content, encoding="utf-8")

    res = hs.install_harness(
        target="all",
        scope="workspace",
        workspace_dir=ws_dir,
        home_dir=home_dir,
        repo_root=REPO_ROOT,
    )
    assert res["status"] == "ok"
    merged = json.loads(jsonc_path.read_text(encoding="utf-8"))
    assert merged["inputs"] == []
    assert merged["servers"]["docs_mcp"]["args"] == [
        "https://example.com//keep",
        "/* not a comment */",
    ]
    assert "gemini_notebook_mcp" in merged["servers"]

    # Unterminated block comment must fail cleanly without overwriting
    bad_jsonc = ws_dir / "broken.json"
    bad_jsonc.write_text('{\n /* unclosed comment\n "servers": {}\n}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="Unterminated JSONC block comment"):
        hs.merge_mcp_json_file(
            bad_jsonc,
            "servers",
            "gemini_notebook_mcp",
            {"type": "stdio", "command": "echo", "args": []},
        )
    assert "unclosed comment" in bad_jsonc.read_text(encoding="utf-8")


@pytest.mark.skipif(os.name == "nt", reason="scripts/setup.sh targets POSIX shells")
def test_setup_sh_repairs_incomplete_venv_and_skips_repo_auth_dir(tmp_path: Path) -> None:
    copy_dir = tmp_path / "plugin-copy"
    copy_dir.mkdir()
    for rel in ("pyproject.toml", "uv.lock", "plugin.json", "mcp_config.json", "README.md", "LICENSE"):
        shutil.copy2(REPO_ROOT / rel, copy_dir / rel)
    for folder in ("src", "scripts", "skills", "rules", "sidecars"):
        shutil.copytree(REPO_ROOT / folder, copy_dir / folder)

    # Create an incomplete .venv containing only a python symlink (no entrypoints or deps)
    broken_bin = copy_dir / ".venv" / "bin"
    broken_bin.mkdir(parents=True)
    (broken_bin / "python").symlink_to(sys.executable)

    home_dir = tmp_path / "setup-home"
    home_dir.mkdir()
    uv_bin = shutil.which("uv")
    assert uv_bin is not None, "uv is required to test setup.sh .venv repair"
    env = {
        k: v
        for k, v in os.environ.items()
        if k != "VIRTUAL_ENV"
    }
    env.update(
        {
            "HOME": str(home_dir),
            "XDG_CONFIG_HOME": str(home_dir / ".config"),
            "PATH": f"{Path(uv_bin).parent}:{os.environ.get('PATH', '')}",
            "UV_CONCURRENT_INSTALLS": "3",
            "UV_CONCURRENT_BUILDS": "3",
            "UV_CONCURRENT_DOWNLOADS": "3",
        }
    )

    proc = subprocess.run(
        ["bash", str(copy_dir / "scripts" / "setup.sh"), "--check"],
        cwd=copy_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "incomplete; repairing" in proc.stdout
    assert (copy_dir / ".venv" / "bin" / "agy-gemini-notebook").is_file()
    assert (copy_dir / ".venv" / "bin" / "agy-gemini-notebook-mcp").is_file()
    assert not (copy_dir / ".notebooklm-auth").exists()


# -----------------------------------------------------------------------------
# 5. PyPI wheel doctor status & per-user session storage
# -----------------------------------------------------------------------------


def test_doctor_wheel_install_reports_info_for_sidecar_and_symlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(tmp_path, monkeypatch)
    monkeypatch.setenv("GCP_PROJECT_ID", "demo-proj-wheel")
    monkeypatch.setenv("NOTEBOOK_API_ACCESS_TOKEN", "ya29.fake-wheel-token")

    fake_site_packages = tmp_path / "site-packages"
    fake_site_packages.mkdir()
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    plugins_dir = tmp_path / "agy_plugins"
    plugins_dir.mkdir()

    report = doctor_mod.run_doctor(
        workspace_dir=ws_dir,
        check_gcloud_services=False,
        plugin_root=fake_site_packages,
        plugins_dir=plugins_dir,
        sidecar_data_dirs=[tmp_path / "empty_sidecar_data"],
        fallback_dir=tmp_path / "empty_auth",
    )
    by_id = {c["id"]: c for c in report["checks"]}
    assert report["overall_status"] == "healthy"
    assert by_id["environment.python_runtime"]["status"] == "pass"
    assert by_id["antigravity.plugin_symlink"]["status"] == "info"
    assert by_id["sidecar.status"]["status"] == "info"
    assert by_id["sidecar.status"]["details"]["install_mode"] == "wheel"
    assert report["version"] == __version__


@pytest.mark.asyncio
async def test_rpc_bridge_login_uses_user_auth_dir_not_readonly_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = _isolate_env(tmp_path, monkeypatch)
    readonly_pkg = tmp_path / "readonly_pkg"
    readonly_pkg.mkdir()
    os.chmod(readonly_pkg, 0o555)
    monkeypatch.setattr(rpc_mod, "PLUGIN_ROOT", readonly_pkg)
    monkeypatch.setattr(auth_store, "PLUGIN_ROOT", readonly_pkg)
    monkeypatch.setattr(NotebookRpcBridge, "is_available", staticmethod(lambda: True))

    async def fake_subproc(*cmd: str, **kwargs: Any) -> Any:
        storage_path = Path(cmd[cmd.index("--storage") + 1])
        storage_path.parent.mkdir(parents=True, exist_ok=True)
        storage_path.write_text('{"cookies": [{"name": "SID", "value": "ok"}]}', encoding="utf-8")
        proc = MagicMock()
        proc.returncode = 0
        proc.communicate = AsyncMock(return_value=(b"Saved", b""))
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_subproc)

    try:
        bridge = NotebookRpcBridge()
        res = await bridge.login(browser_cookies="chrome")
        assert res["status"] == "authenticated"
        expected_dir = auth_store.default_user_auth_dir()
        assert expected_dir.is_relative_to(home)
        saved_path = Path(res["storage_path"])
        assert saved_path.is_relative_to(expected_dir)
        assert saved_path.is_file()
        if os.name != "nt":
            assert stat.S_IMODE(saved_path.stat().st_mode) == 0o600
            assert stat.S_IMODE(saved_path.parent.stat().st_mode) == 0o700
        assert not (home / ".notebooklm").exists()
        assert not (readonly_pkg / ".notebooklm-auth").exists()
    finally:
        os.chmod(readonly_pkg, 0o755)


# -----------------------------------------------------------------------------
# 6. Project state resilience (corrupt binding, deleted notebook, 0 sources)
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_corrupt_binding_keeps_status_list_explicit_id_usable_and_attach_repairs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(tmp_path, monkeypatch)
    ws = tmp_path / "ws"
    (ws / ".agents").mkdir(parents=True)
    binding_file = ws / ".agents" / "notebook.json"
    binding_file.write_text("{corrupt-json", encoding="utf-8")

    st = await notebook_status(workspace_dir=str(ws))
    assert st["attached_notebook"] is None
    assert "Corrupt workspace binding file" in (st["binding_error"] or "")

    monkeypatch.setattr(
        NotebookRpcBridge,
        "list_notebooks",
        AsyncMock(return_value=[{"notebookId": "nb-ok", "title": "Working"}]),
    )
    listed = await notebook_list(workspace_dir=str(ws))
    assert listed["count"] == 1

    monkeypatch.setattr(
        NotebookRpcBridge,
        "get_notebook",
        AsyncMock(return_value={"notebookId": "nb-other", "title": "Other", "sources": []}),
    )
    explicit = await notebook_get(notebook_id="nb-other", workspace_dir=str(ws))
    assert explicit["notebookId"] == "nb-other"

    with pytest.raises(CorruptWorkspaceBindingError, match="notebook.json"):
        await notebook_get(workspace_dir=str(ws))

    repaired = await notebook_attach("nb-fixed", title="Fixed", workspace_dir=str(ws))
    assert repaired["status"] == "attached"
    assert repaired["repaired_corrupt_binding"] is True
    assert load_workspace_binding(ws).notebook_id == "nb-fixed"

    # Sidecar UI shows corrupt binding clearly
    seen = _run_panel_scenario(
        {
            "handler": "refreshAll",
            "attached": None,
            "answers": {
                "/api/status": {
                    "status": "ok",
                    "attached_notebook": None,
                    "binding_error": "Corrupt workspace binding file at .agents/notebook.json",
                    "workspace_docs": [],
                },
                "/api/notebooks": {"status": "ok", "notebooks": []},
            },
        }
    )
    assert seen["bindingBadge"] == "Corrupt JSON"
    assert "Corrupt workspace binding file" in seen["activeIdText"]


@pytest.mark.asyncio
async def test_deleted_attached_notebook_detection_and_detachment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(tmp_path, monkeypatch)
    ws = tmp_path / "ws"
    ws.mkdir()
    save_workspace_binding(
        WorkspaceNotebookBinding(notebook_id="nb-gone", title="Deleted NB", aliases={"gone": "nb-gone"}),
        ws,
    )

    # 1. Explicit delete detaches the deleted active notebook from .agents/notebook.json
    monkeypatch.setattr(
        NotebookRpcBridge,
        "delete_notebooks",
        AsyncMock(return_value={"deleted": ["nb-gone"], "engine": "rpc_bridge"}),
    )
    deleted = await notebook_delete(["nb-gone"], confirm=True, workspace_dir=str(ws))
    assert deleted["detached_from_workspace"] is True
    assert not get_binding_path(ws).exists()

    # 2. Remotely deleted attached notebook in Engine 1b (HTTP 404) & Engine 2 (None / error)
    save_workspace_binding(WorkspaceNotebookBinding(notebook_id="nb-gone", title="Deleted NB"), ws)

    def handler_404(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": {"message": "Not found"}})

    monkeypatch.setenv("GCP_ACCESS_TOKEN", "fake-tok")
    ent_client = GcpNotebookEnterpriseClient(
        project_number="123456789012",
        transport=httpx.MockTransport(handler_404),
    )
    with pytest.raises(NotebookNotFoundError, match="nb-gone"):
        await ent_client.get_notebook("nb-gone")

    fake_client = MagicMock()
    fake_client.notebooks.get = AsyncMock(return_value=None)

    @asynccontextmanager
    async def open_client(_self: NotebookRpcBridge):
        yield fake_client

    monkeypatch.setattr(NotebookRpcBridge, "_open_client", open_client)
    monkeypatch.setattr(NotebookRpcBridge, "is_available", staticmethod(lambda: True))
    missing = await notebook_get(workspace_dir=str(ws))
    assert missing["status"] == "notebook_not_found"
    assert missing["stale_workspace_binding"] is True

    # 3. Sidecar UI renders Missing / Deleted and POST /api/detach removes .agents/notebook.json
    seen = _run_panel_scenario(
        {
            "handler": "refreshAll",
            "answers": {
                "/api/status": {
                    "status": "ok",
                    "attached_notebook": {"notebook_id": "nb-gone", "title": "Deleted NB"},
                    "workspace_docs": [],
                },
                "/api/notebooks": {"status": "ok", "notebooks": []},
                "/api/notebook": {
                    "status": "notebook_not_found",
                    "stale_workspace_binding": True,
                    "error": "Attached notebook 'nb-gone' was not found.",
                },
            },
        }
    )
    assert seen["bindingBadge"] == "Missing / Deleted"
    assert "missing / deleted" in seen["notebooks"]

    server_mod = _load_sidecar_module("sidecar_server_detach")
    detached = await server_mod.api_detach_notebook({}, workspace_dir=str(ws))
    assert detached["status"] == "detached"
    assert detached["removed"] is True
    assert not get_binding_path(ws).exists()


@pytest.mark.asyncio
async def test_unchecking_last_active_source_keeps_zero_sources_active(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(tmp_path, monkeypatch)
    ws = tmp_path / "ws"
    ws.mkdir()
    save_workspace_binding(WorkspaceNotebookBinding(notebook_id="nb-src", title="Filtered"), ws)
    server_mod = _load_sidecar_module("sidecar_server_sources")

    # Uncheck src-1 then src-2 (last active source)
    r1 = await server_mod.api_toggle_sources(
        {"source_id": "src-1", "enabled": False, "all_source_ids": ["src-1", "src-2"]},
        workspace_dir=str(ws),
    )
    assert r1["active_source_ids"] == ["src-2"]
    assert r1["no_active_sources"] is False

    r2 = await server_mod.api_toggle_sources(
        {"source_id": "src-2", "enabled": False, "all_source_ids": ["src-1", "src-2"]},
        workspace_dir=str(ws),
    )
    assert r2["active_source_ids"] == []
    assert r2["no_active_sources"] is True

    binding = load_workspace_binding(ws)
    assert binding is not None and binding.no_active_sources is True

    # Query and search must NOT fall back to querying all sources when 0 are active
    rpc_query = AsyncMock()
    rpc_search = AsyncMock()
    monkeypatch.setattr(NotebookRpcBridge, "query_notebook", rpc_query)
    monkeypatch.setattr(NotebookRpcBridge, "search_sources", rpc_search)
    q_res = await notebook_query("What is the SLA?", workspace_dir=str(ws))
    s_res = await notebook_search_sources("SLA", workspace_dir=str(ws))
    assert q_res["status"] == "no_active_sources"
    assert s_res["status"] == "no_active_sources"
    rpc_query.assert_not_awaited()
    rpc_search.assert_not_awaited()

    # Checking a single source re-enables only that source
    r3 = await server_mod.api_toggle_sources(
        {"source_id": "src-1", "enabled": True, "all_source_ids": ["src-1", "src-2"]},
        workspace_dir=str(ws),
    )
    assert r3["active_source_ids"] == ["src-1"]
    assert r3["no_active_sources"] is False

    # Sidecar UI displays 0 checked checkboxes when no_active_sources is True
    seen = _run_panel_scenario(
        {
            "handler": "refreshAll",
            "answers": {
                "/api/status": {
                    "status": "ok",
                    "attached_notebook": {
                        "notebook_id": "nb-src",
                        "title": "Filtered",
                        "active_source_ids": [],
                        "no_active_sources": True,
                    },
                    "workspace_docs": [],
                },
                "/api/notebooks": {"status": "ok", "notebooks": []},
                "/api/notebook": {
                    "status": "ok",
                    "notebook": {"notebookId": "nb-src", "title": "Filtered"},
                    "sources": [
                        {"sourceId": "src-1", "title": "Doc 1", "kind": "md", "status": "ready"},
                        {"sourceId": "src-2", "title": "Doc 2", "kind": "md", "status": "ready"},
                    ],
                    "active_source_ids": [],
                    "no_active_sources": True,
                },
            },
        }
    )
    assert seen["checkedSources"] == []
    assert seen["selectAllChecked"] is False
    assert seen["selectAllIndeterminate"] is False
    assert seen["activeFilterHint"] == "0 / 2 active"

    # Unchecking Select All sends no_active_sources: true
    toggled_all_off = _run_panel_scenario(
        {
            "handler": "handleSelectAllSourcesChange",
            "selectAllChecked": False,
            "answers": {
                "/api/sources/toggle": {
                    "status": "updated",
                    "active_source_ids": [],
                    "no_active_sources": True,
                    "binding": {
                        "notebook_id": "nb-src",
                        "title": "Filtered",
                        "active_source_ids": [],
                        "no_active_sources": True,
                    },
                }
            },
        }
    )
    assert toggled_all_off["bodies"][0] == {"active_source_ids": [], "no_active_sources": True}
    assert toggled_all_off["toastClass"].endswith("ok")
