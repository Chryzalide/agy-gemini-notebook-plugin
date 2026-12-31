"""Regression tests for Lot 11 (v1.11.0): T3 Code setup target, Git worktree binding inheritance & standalone panel Web UI."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

import agy_gemini_notebook.harness_setup as hs
import agy_gemini_notebook.panel as panel_mod
from agy_gemini_notebook import __version__
from agy_gemini_notebook.cli import build_parser, main
from agy_gemini_notebook.config import (
    WorkspaceNotebookBinding,
    clear_workspace_binding,
    describe_environment,
    get_binding_path,
    load_workspace_binding,
    resolve_effective_binding_path,
    resolve_git_main_worktree_dir,
    resolve_workspace_dir,
    save_workspace_binding,
)
from agy_gemini_notebook.doctor import run_doctor

REPO_ROOT = Path(__file__).resolve().parent.parent
PANEL_DIR = REPO_ROOT / "sidecars" / "notebook_context_panel"
_DIRECT_OPENER = build_opener(ProxyHandler({}))


def _find_node() -> str:
    node = shutil.which("node")
    if node:
        return node
    # Support isolated nodejs-wheel dev tools if installed outside PATH
    raise AssertionError("Node.js is required to run tests/panel_harness.js")


def _run_panel_harness(scenario: dict[str, Any]) -> dict[str, Any]:
    node = _find_node()
    proc = subprocess.run(
        [node, str(REPO_ROOT / "tests" / "panel_harness.js"), str(PANEL_DIR / "ui.html"), json.dumps(scenario)],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    return json.loads(proc.stdout)


def _create_linked_worktree(tmp_path: Path, *, relative_gitdir: bool = False) -> tuple[Path, Path]:
    main_repo = (tmp_path / "main-repo").resolve()
    wt_dir = (tmp_path / "wt-feature").resolve()
    git_wt_meta = main_repo / ".git" / "worktrees" / "wt-feature"
    git_wt_meta.mkdir(parents=True)
    wt_dir.mkdir(parents=True)

    (git_wt_meta / "commondir").write_text("../..\n", encoding="utf-8")
    gitdir_target = (
        os.path.relpath(git_wt_meta, wt_dir) if relative_gitdir else str(git_wt_meta)
    )
    (wt_dir / ".git").write_text(f"gitdir: {gitdir_target}\n", encoding="utf-8")
    return main_repo, wt_dir


def _http_get_json(url: str, headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    req = Request(url, headers=dict(headers or {}), method="GET")
    try:
        with _DIRECT_OPENER.open(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


# -----------------------------------------------------------------------------
# 1. `--target t3code` (and `t3` / `t3-code` aliases)
# -----------------------------------------------------------------------------


@pytest.mark.parametrize("alias", ["t3code", "t3", "t3-code", "T3CODE"])
def test_t3code_target_user_scope_merges_settings_and_preserves_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    alias: str,
) -> None:
    monkeypatch.delenv("T3_ACP_MCP_NODE", raising=False)
    monkeypatch.delenv("T3_ACP_MCP_CALL", raising=False)

    home_dir = tmp_path / "home"
    settings_path = home_dir / ".t3" / "userdata" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps(
            {
                "theme": "dark",
                "mcpServers": {
                    "other_mcp": {
                        "url": "https://example.com/mcp",
                        "headers": {"Authorization": {"stored": True}},
                    }
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    res = hs.install_harness(
        target=alias,
        scope="user",
        home_dir=home_dir,
        repo_root=REPO_ROOT,
    )
    assert res["status"] == "ok"
    assert res["target"] == "t3code"
    assert res["mcp_config"]["action"] == "updated"
    assert res["mcp_config"]["path"] == str(settings_path)
    assert res["skill"]["action"] == "created"
    assert (home_dir / ".agents" / "skills" / "gemini-notebook" / "SKILL.md").is_file()

    merged = json.loads(settings_path.read_text(encoding="utf-8"))
    assert merged["theme"] == "dark"
    assert merged["mcpServers"]["other_mcp"]["headers"]["Authorization"] == {"stored": True}
    assert "command" in merged["mcpServers"]["gemini_notebook_mcp"]
    assert "args" in merged["mcpServers"]["gemini_notebook_mcp"]


def test_t3code_target_honors_t3code_home_when_home_dir_omitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    custom_t3 = tmp_path / "custom-t3"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    monkeypatch.setenv("T3CODE_HOME", str(custom_t3))
    monkeypatch.delenv("T3_HOME", raising=False)
    monkeypatch.delenv("T3_ACP_MCP_NODE", raising=False)
    monkeypatch.delenv("T3_ACP_MCP_CALL", raising=False)

    res = hs.install_harness(target="t3code", scope="user", repo_root=REPO_ROOT)
    expected_settings = custom_t3.resolve() / "userdata" / "settings.json"
    assert res["mcp_config"]["path"] == str(expected_settings)
    assert expected_settings.is_file()
    assert (fake_home / ".agents" / "skills" / "gemini-notebook" / "SKILL.md").is_file()


def test_t3code_target_defers_settings_write_inside_live_t3_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    settings_path = fake_home / ".t3" / "userdata" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    original_content = '{"mcpServers": {"keep": {"command": "echo"}}}\n'
    settings_path.write_text(original_content, encoding="utf-8")

    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    monkeypatch.delenv("T3CODE_HOME", raising=False)
    monkeypatch.delenv("T3_HOME", raising=False)
    monkeypatch.setenv("T3_ACP_MCP_NODE", "/usr/bin/node")

    res = hs.install_harness(target="t3code", scope="user", repo_root=REPO_ROOT)
    assert res["mcp_config"]["action"] == "deferred_to_t3_mcp_server_update"
    assert res["mcp_config"]["t3_mcp_server_update"]["name"] == "gemini_notebook_mcp"
    assert res["mcp_config"]["t3_mcp_server_update"]["server"]["enabled"] is True
    assert "command" in res["mcp_config"]["t3_mcp_server_update"]["server"]
    assert settings_path.read_text(encoding="utf-8") == original_content
    assert (fake_home / ".agents" / "skills" / "gemini-notebook" / "SKILL.md").is_file()


def test_t3code_target_workspace_scope_and_cli_alias(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()

    res = hs.install_harness(
        target="t3code",
        scope="workspace",
        workspace_dir=ws_dir,
        repo_root=REPO_ROOT,
    )
    assert res["mcp_config"]["action"] == "skipped_user_scoped"
    assert "t3_mcp_server_update" in res["mcp_config"]["note"]
    assert (ws_dir / ".agents" / "skills" / "gemini-notebook" / "SKILL.md").is_file()

    parser = build_parser()
    parsed = parser.parse_args(["setup", "--target", "t3", "--scope", "workspace", "--dry-run"])
    assert parsed.target == "t3"


# -----------------------------------------------------------------------------
# 2. Git linked-worktree `.agents/notebook.json` inheritance
# -----------------------------------------------------------------------------


@pytest.mark.parametrize("relative_gitdir", [False, True])
def test_git_worktree_inherits_main_binding_read_only_and_supports_local_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    relative_gitdir: bool,
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("AGY_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("VSCODE_WORKSPACE_FOLDER", raising=False)

    main_repo, wt_dir = _create_linked_worktree(tmp_path, relative_gitdir=relative_gitdir)
    main_binding = WorkspaceNotebookBinding(
        notebook_id="nb-main",
        title="Main Architecture",
        aliases={"arch": "nb-main"},
        active_source_ids=["src-1"],
        strict_official_only=True,
    )
    main_binding_path = save_workspace_binding(main_binding, main_repo)

    # Containment and write paths remain strictly in the active worktree
    assert resolve_workspace_dir(wt_dir) == wt_dir
    assert resolve_git_main_worktree_dir(wt_dir) == main_repo
    assert get_binding_path(wt_dir) == wt_dir / ".agents" / "notebook.json"

    eff_path, inherited, detected_main = resolve_effective_binding_path(wt_dir)
    assert eff_path == main_binding_path
    assert inherited is True
    assert detected_main == main_repo

    loaded = load_workspace_binding(wt_dir)
    assert loaded is not None
    assert loaded.notebook_id == "nb-main"
    assert loaded.title == "Main Architecture"
    assert loaded.aliases == {"arch": "nb-main"}
    assert loaded.active_source_ids == ["src-1"]
    assert loaded.strict_official_only is True

    env_info = describe_environment(wt_dir)
    assert env_info["binding_file"] == str(main_binding_path)
    assert env_info["binding_inherited_from_worktree"] is True
    assert env_info["git_main_worktree"] == str(main_repo)

    doctor = run_doctor(workspace_dir=wt_dir, check_gcloud_services=False)
    ws_check = next(c for c in doctor["checks"] if c["id"] == "workspace.binding")
    assert ws_check["status"] == "pass"
    assert "inherited from main Git worktree" in ws_check["summary"]
    assert ws_check["details"]["inherited_from_main_worktree"] is True
    assert ws_check["details"]["git_main_worktree"] == str(main_repo)

    # Saving inside the worktree creates a local override without mutating main repo
    local_override = WorkspaceNotebookBinding(notebook_id="nb-wt", title="Feature Spec")
    local_path = save_workspace_binding(local_override, wt_dir)
    assert local_path == wt_dir / ".agents" / "notebook.json"
    assert load_workspace_binding(wt_dir) == local_override
    assert load_workspace_binding(main_repo) == main_binding
    eff_after, inherited_after, _ = resolve_effective_binding_path(wt_dir)
    assert eff_after == local_path
    assert inherited_after is False

    # Clearing inside the worktree removes only the local override and falls back cleanly
    assert clear_workspace_binding(wt_dir) is True
    assert main_binding_path.is_file()
    assert load_workspace_binding(wt_dir) == main_binding
    assert clear_workspace_binding(wt_dir) is False
    assert main_binding_path.is_file()


def test_panel_ui_displays_worktree_inherited_badge_and_hides_detach() -> None:
    seen = _run_panel_harness(
        {
            "handler": "refreshAll",
            "answers": {
                "/api/status": {
                    "status": "ok",
                    "attached_notebook": {"notebook_id": "nb-main", "title": "Main Specs"},
                    "binding_inherited_from_worktree": True,
                    "workspace_docs": ["README.md"],
                },
                "/api/notebooks": {"status": "ok", "notebooks": []},
                "/api/notebook": {"status": "ok", "sources": []},
                "/api/artifacts": {"status": "ok", "artifacts": []},
            },
        }
    )
    assert seen["bindingBadge"] == "Attached (Worktree)"
    assert seen["detachDisplay"] == "none"


# -----------------------------------------------------------------------------
# 3. Standalone `agy-gemini-notebook panel` Web UI
# -----------------------------------------------------------------------------


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "192.168.1.10", "example.com"])
def test_panel_rejects_non_loopback_hosts(tmp_path: Path, bad_host: str) -> None:
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    with pytest.raises(ValueError, match="Refusing non-loopback host"):
        panel_mod.create_panel_server(host=bad_host, port=0, workspace_dir=ws_dir, repo_root=REPO_ROOT)


def test_panel_serves_authenticated_ui_and_api_without_server_info_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SIDECAR_QUIET", "1")
    fake_app_data = tmp_path / "agy-app-data"
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(fake_app_data))
    monkeypatch.delenv("ANTIGRAVITY_EXECUTABLE_DATA_DIR", raising=False)

    ws_dir = tmp_path / "project"
    ws_dir.mkdir()
    (ws_dir / "README.md").write_text("# Demo\n", encoding="utf-8")

    handle = panel_mod.create_panel_server(
        host="127.0.0.1",
        port=0,
        workspace_dir=ws_dir,
        token="panel-test-token-123",
        repo_root=REPO_ROOT,
    )
    thread = threading.Thread(target=handle.server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{handle.port}"
    try:
        assert handle.asset_source == "source_checkout"
        assert handle.url == f"{base_url}/ui.html?token=panel-test-token-123"
        assert not list(fake_app_data.rglob("server_info.json")) if fake_app_data.exists() else True

        with _DIRECT_OPENER.open(handle.url, timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert resp.status == 200
            assert f"Tri-Engine v{__version__}" in html

        code_unauth, data_unauth = _http_get_json(f"{base_url}/api/status")
        assert code_unauth == 401
        assert data_unauth["status"] == "error"

        code_ok, data_ok = _http_get_json(
            f"{base_url}/api/status",
            headers={"X-Sidecar-Token": "panel-test-token-123"},
        )
        assert code_ok == 200
        assert data_ok["status"] == "ok"

        code_qs, data_qs = _http_get_json(f"{base_url}/api/status?token=panel-test-token-123")
        assert code_qs == 200
        assert data_qs["status"] == "ok"
    finally:
        handle.server.shutdown()
        handle.server.server_close()


def test_panel_falls_back_when_default_port_is_busy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_dir = tmp_path / "project"
    ws_dir.mkdir()
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        busy_port = int(blocker.getsockname()[1])
        monkeypatch.setattr(panel_mod, "DEFAULT_PANEL_PORT", busy_port)

        handle = panel_mod.create_panel_server(
            host="127.0.0.1",
            port=None,
            workspace_dir=ws_dir,
            repo_root=REPO_ROOT,
        )
        try:
            assert handle.port != busy_port
            assert handle.port > 0
        finally:
            handle.server.server_close()
    finally:
        blocker.close()


def test_panel_wheel_asset_fallback_and_cli_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_pkg = tmp_path / "pkg"
    assets_dir = fake_pkg / "_assets"
    assets_dir.mkdir(parents=True)
    shutil.copy2(PANEL_DIR / "server.py", assets_dir / "panel_server.py")
    shutil.copy2(PANEL_DIR / "ui.html", assets_dir / "ui.html")

    non_checkout = tmp_path / "non-checkout"
    non_checkout.mkdir()
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()

    monkeypatch.setattr(panel_mod.importlib.resources, "files", lambda _name: fake_pkg)
    info = panel_mod.run_panel_server(
        host="127.0.0.1",
        port=0,
        workspace_dir=ws_dir,
        check_only=True,
        repo_root=non_checkout,
    )
    assert info["status"] == "ok"
    assert info["mode"] == "check"
    assert info["asset_source"] == "wheel_asset"
    assert info["workspace_dir"] == str(ws_dir.resolve())

    main(["-w", str(ws_dir), "panel", "--port", "0", "--check"])
    captured = capsys.readouterr()
    cli_payload = json.loads(captured.out)
    assert cli_payload["status"] == "ok"
    assert cli_payload["mode"] == "check"
    assert cli_payload["workspace_dir"] == str(ws_dir.resolve())
