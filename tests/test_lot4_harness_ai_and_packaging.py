"""Unit and integration tests for Lot 4 (v1.5.0): Multi-Harness Setup, CLI `--ai` & PyPI Packaging."""

from __future__ import annotations

import importlib.metadata
import json
import os
import sys
import tomllib
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

import agy_gemini_notebook.cli as cli_mod
import agy_gemini_notebook.harness_setup as hs
from agy_gemini_notebook import __version__
from agy_gemini_notebook.cli import _dispatch, build_parser, format_ai_reference, main

REPO_ROOT = Path(__file__).resolve().parent.parent


# -----------------------------------------------------------------------------
# 1. Bundled asset loading & checkout detection
# -----------------------------------------------------------------------------


def test_load_bundled_asset_checkout_and_wheel_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content_skill, source_skill = hs.load_bundled_asset("SKILL.md", repo_root=REPO_ROOT)
    assert source_skill == "source_checkout"
    assert "gemini-notebook" in content_skill

    content_rules, source_rules = hs.load_bundled_asset("AGENTS.md", repo_root=REPO_ROOT)
    assert source_rules == "source_checkout"
    assert "Gemini Notebook by Chryzalide" in content_rules

    with pytest.raises(ValueError, match="Unsupported bundled asset"):
        hs.load_bundled_asset("secret.txt", repo_root=REPO_ROOT)

    # Simulate wheel install where `_assets/SKILL.md` exists inside package resources
    fake_pkg = tmp_path / "pkg"
    assets_dir = fake_pkg / "_assets"
    assets_dir.mkdir(parents=True)
    (assets_dir / "SKILL.md").write_text("# Wheel Bundled Skill\n", encoding="utf-8")

    monkeypatch.setattr(hs.importlib.resources, "files", lambda _name: fake_pkg)
    wheel_content, wheel_source = hs.load_bundled_asset("SKILL.md", repo_root=tmp_path / "missing")
    assert wheel_source == "wheel_asset"
    assert wheel_content == "# Wheel Bundled Skill\n"


def test_detect_plugin_checkout_root(tmp_path: Path) -> None:
    assert hs.detect_plugin_checkout_root(REPO_ROOT) == REPO_ROOT.resolve()
    empty_dir = tmp_path / "not-a-checkout"
    empty_dir.mkdir()
    assert hs.detect_plugin_checkout_root(empty_dir) is None


# -----------------------------------------------------------------------------
# 2. Non-destructive JSON & Codex TOML merging
# -----------------------------------------------------------------------------


def test_merge_mcp_json_preserves_siblings_and_rejects_corrupt_json(tmp_path: Path) -> None:
    cfg_path = tmp_path / ".claude.json"
    cfg_path.write_text(
        json.dumps(
            {
                "numStartups": 42,
                "theme": "dark",
                "mcpServers": {
                    "other_server": {"type": "stdio", "command": "npx", "args": ["other"]}
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    entry = {"type": "stdio", "command": "agy-gemini-notebook-mcp", "args": []}
    res1 = hs.merge_mcp_json_file(cfg_path, "mcpServers", "gemini_notebook_mcp", entry)
    assert res1["action"] == "updated"

    merged = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert merged["numStartups"] == 42
    assert merged["theme"] == "dark"
    assert merged["mcpServers"]["other_server"]["command"] == "npx"
    assert merged["mcpServers"]["gemini_notebook_mcp"] == entry

    # Idempotent re-run
    res2 = hs.merge_mcp_json_file(cfg_path, "mcpServers", "gemini_notebook_mcp", entry)
    assert res2["action"] == "unchanged"

    # Corrupt JSON fails safely without overwriting file
    bad_path = tmp_path / "bad.json"
    bad_path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid JSON"):
        hs.merge_mcp_json_file(bad_path, "mcpServers", "gemini_notebook_mcp", entry)
    assert bad_path.read_text(encoding="utf-8") == "{not valid json"


def test_merge_codex_toml_preserves_comments_siblings_and_env_subtable(tmp_path: Path) -> None:
    toml_path = tmp_path / "config.toml"
    initial = (
        "# Global Codex config\n"
        'model = "gpt-5"\n\n'
        "[mcp_servers.other_tool]\n"
        'command = "uvx"\n'
        'args = ["other-mcp"]\n\n'
        "[mcp_servers.gemini_notebook_mcp]\n"
        'command = "/old/path"\n'
        'args = ["--old"]\n\n'
        "[mcp_servers.gemini_notebook_mcp.env]\n"
        'NOTEBOOK_STRICT_OFFICIAL_ONLY = "1"\n'
    )
    toml_path.write_text(initial, encoding="utf-8")

    entry = {"command": "/new/run_mcp.sh", "args": []}
    res = hs.merge_codex_toml_file(toml_path, "gemini_notebook_mcp", entry)
    assert res["action"] == "updated"

    updated_text = toml_path.read_text(encoding="utf-8")
    assert "# Global Codex config" in updated_text
    parsed = tomllib.loads(updated_text)
    assert parsed["model"] == "gpt-5"
    assert parsed["mcp_servers"]["other_tool"]["command"] == "uvx"
    assert parsed["mcp_servers"]["gemini_notebook_mcp"]["command"] == "/new/run_mcp.sh"
    assert parsed["mcp_servers"]["gemini_notebook_mcp"]["args"] == []
    assert parsed["mcp_servers"]["gemini_notebook_mcp"]["env"]["NOTEBOOK_STRICT_OFFICIAL_ONLY"] == "1"

    # Idempotent re-run
    res2 = hs.merge_codex_toml_file(toml_path, "gemini_notebook_mcp", entry)
    assert res2["action"] == "unchanged"

    # Invalid TOML fails safely without modifying file
    bad_toml = tmp_path / "bad.toml"
    bad_toml.write_text("[broken\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid TOML"):
        hs.merge_codex_toml_file(bad_toml, "gemini_notebook_mcp", entry)
    assert bad_toml.read_text(encoding="utf-8") == "[broken\n"


def test_merge_codex_toml_rejects_inline_table_collision(tmp_path: Path) -> None:
    toml_path = tmp_path / "inline.toml"
    original = 'mcp_servers = { gemini_notebook_mcp = { command = "old", args = [] } }\n'
    toml_path.write_text(original, encoding="utf-8")
    with pytest.raises(ValueError, match="inline table"):
        hs.merge_codex_toml_file(
            toml_path,
            "gemini_notebook_mcp",
            {"command": "new", "args": []},
        )
    assert toml_path.read_text(encoding="utf-8") == original


# -----------------------------------------------------------------------------
# 3. install_harness across all 5 targets, user/workspace scopes, and --dry-run
# -----------------------------------------------------------------------------


@pytest.mark.parametrize("target", ["antigravity", "vscode", "cursor", "claude", "codex", "t3code"])
def test_install_harness_dry_run_writes_nothing(tmp_path: Path, target: str) -> None:
    home_dir = tmp_path / "home"
    ws_dir = tmp_path / "workspace"
    home_dir.mkdir()
    ws_dir.mkdir()

    for scope in ("user", "workspace"):
        res = hs.install_harness(
            target=target,
            scope=scope,
            workspace_dir=ws_dir,
            dry_run=True,
            home_dir=home_dir,
            repo_root=REPO_ROOT,
        )
        assert res["status"] == "ok"
        assert res["dry_run"] is True
        assert list(home_dir.rglob("*")) == []
        assert list(ws_dir.rglob("*")) == []


def test_install_harness_all_workspace_scope(tmp_path: Path) -> None:
    home_dir = tmp_path / "home"
    ws_dir = tmp_path / "workspace"
    home_dir.mkdir()
    ws_dir.mkdir()

    res = hs.install_harness(
        target="all",
        scope="workspace",
        workspace_dir=ws_dir,
        dry_run=False,
        home_dir=home_dir,
        repo_root=REPO_ROOT,
    )
    assert res["status"] == "ok"
    assert res["target"] == "all"
    assert len(res["results"]) == 6

    # Nothing written to user home in workspace scope
    assert list(home_dir.rglob("*")) == []

    # Verify workspace MCP files & skills
    vscode_mcp = json.loads((ws_dir / ".vscode" / "mcp.json").read_text(encoding="utf-8"))
    assert vscode_mcp["servers"]["gemini_notebook_mcp"]["type"] == "stdio"
    assert (
        vscode_mcp["servers"]["gemini_notebook_mcp"]["env"]["AGY_WORKSPACE_DIR"]
        == "${workspaceFolder}"
    )
    assert (ws_dir / ".github" / "skills" / "gemini-notebook" / "SKILL.md").is_file()

    cursor_mcp = json.loads((ws_dir / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    assert "gemini_notebook_mcp" in cursor_mcp["mcpServers"]
    assert (ws_dir / ".cursor" / "skills" / "gemini-notebook" / "SKILL.md").is_file()

    claude_mcp = json.loads((ws_dir / ".mcp.json").read_text(encoding="utf-8"))
    assert claude_mcp["mcpServers"]["gemini_notebook_mcp"]["type"] == "stdio"
    assert (ws_dir / ".claude" / "skills" / "gemini-notebook" / "SKILL.md").is_file()

    codex_cfg = tomllib.loads((ws_dir / ".codex" / "config.toml").read_text(encoding="utf-8"))
    assert "gemini_notebook_mcp" in codex_cfg["mcp_servers"]
    assert (ws_dir / ".agents" / "skills" / "gemini-notebook" / "SKILL.md").is_file()


def test_install_harness_antigravity_user_checkout_and_wheel_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home_checkout = tmp_path / "home_checkout"
    home_checkout.mkdir()

    # Checkout mode creates symlink (or skips cleanly when Windows lacks symlink privilege)
    res_checkout = hs.install_harness(
        target="antigravity",
        scope="user",
        home_dir=home_checkout,
        repo_root=REPO_ROOT,
    )
    link_path = home_checkout / ".gemini" / "config" / "plugins" / "gemini-notebook"
    if not str(res_checkout["plugin_link"]["action"]).startswith("skipped ("):
        assert link_path.is_symlink()
        assert link_path.resolve() == REPO_ROOT.resolve()
        assert res_checkout["plugin_link"]["action"] == "created"

        # Re-run is idempotent
        res_checkout2 = hs.install_harness(
            target="antigravity",
            scope="user",
            home_dir=home_checkout,
            repo_root=REPO_ROOT,
        )
        assert res_checkout2["plugin_link"]["action"] == "already_present"

        # Foreign symlink is never overwritten
        other_target = tmp_path / "other_plugin"
        other_target.mkdir()
        link_path.unlink()
        link_path.symlink_to(other_target, target_is_directory=True)
        res_foreign = hs.install_harness(
            target="antigravity",
            scope="user",
            home_dir=home_checkout,
            repo_root=REPO_ROOT,
        )
        assert res_foreign["plugin_link"]["action"] == "skipped_existing_target"
        assert link_path.resolve() == other_target.resolve()

    # Wheel mode (no checkout root) writes ~/.gemini/antigravity/mcp_config.json + skill
    home_wheel = tmp_path / "home_wheel"
    home_wheel.mkdir()
    fake_pkg = tmp_path / "wheel_pkg"
    (fake_pkg / "_assets").mkdir(parents=True)
    (fake_pkg / "_assets" / "SKILL.md").write_text("# Wheel Skill\n", encoding="utf-8")
    monkeypatch.setattr(hs.importlib.resources, "files", lambda _name: fake_pkg)

    non_checkout = tmp_path / "no-plugin-json"
    non_checkout.mkdir()
    res_wheel = hs.install_harness(
        target="antigravity",
        scope="user",
        home_dir=home_wheel,
        repo_root=non_checkout,
    )
    assert res_wheel["install_mode"] == "wheel"
    mcp_cfg = json.loads(
        (home_wheel / ".gemini" / "antigravity" / "mcp_config.json").read_text(encoding="utf-8")
    )
    assert "gemini_notebook_mcp" in mcp_cfg["mcpServers"]
    assert (
        home_wheel / ".gemini" / "antigravity" / "skills" / "gemini-notebook" / "SKILL.md"
    ).read_text(encoding="utf-8") == "# Wheel Skill\n"


def test_install_harness_all_user_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home_dir / ".config"))
    monkeypatch.setenv("APPDATA", str(home_dir / "AppData" / "Roaming"))
    if sys.platform == "darwin":
        expected_vsc = home_dir / "Library" / "Application Support" / "Code" / "User" / "mcp.json"
    elif os.name == "nt":
        expected_vsc = home_dir / "AppData" / "Roaming" / "Code" / "User" / "mcp.json"
    else:
        expected_vsc = home_dir / ".config" / "Code" / "User" / "mcp.json"

    res = hs.install_harness(
        target="all",
        scope="user",
        home_dir=home_dir,
        repo_root=REPO_ROOT,
    )
    assert res["status"] == "ok"
    assert expected_vsc.is_file()
    assert (home_dir / ".copilot" / "skills" / "gemini-notebook" / "SKILL.md").is_file()
    assert (home_dir / ".cursor" / "mcp.json").is_file()
    assert (home_dir / ".claude.json").is_file()
    assert (home_dir / ".codex" / "config.toml").is_file()
    assert (home_dir / ".codex" / "skills" / "gemini-notebook" / "SKILL.md").is_file()
    assert (home_dir / ".t3" / "userdata" / "settings.json").is_file()
    assert (home_dir / ".agents" / "skills" / "gemini-notebook" / "SKILL.md").is_file()


# -----------------------------------------------------------------------------
# 4. CLI `--ai`, `--version`, and `setup --target` integration
# -----------------------------------------------------------------------------


def test_cli_ai_reference_and_version(capsys: pytest.CaptureFixture[str]) -> None:
    ref = format_ai_reference()
    assert f"v{__version__}" in ref
    assert "Official-First Tri-Engine" in ref
    assert "NOTEBOOK_STRICT_OFFICIAL_ONLY=1" in ref
    assert "--confirm" in ref
    assert "setup --target" in ref
    assert "query" in ref and "--notebooks" in ref
    assert "sync-drive" in ref
    assert "artifacts" in ref
    assert "auth-storage" in ref
    assert "doctor" in ref
    assert len(ref) < 8000

    main(["--ai"])
    captured = capsys.readouterr()
    assert f"v{__version__}" in captured.out
    assert "Official-First Tri-Engine" in captured.out

    # No command and no --ai triggers argparse error (exit code 2)
    with pytest.raises(SystemExit) as exc_info:
        main([])
    assert exc_info.value.code == 2


@pytest.mark.asyncio
async def test_cli_setup_dispatch_with_target_and_dry_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    monkeypatch.setattr(
        cli_mod,
        "notebook_status",
        AsyncMock(return_value={"status": "ok", "setup_ready": False}),
    )

    parser = build_parser()
    args_pre = parser.parse_args(
        ["-w", str(ws_dir), "setup", "--target", "cursor", "--scope", "workspace", "--dry-run"]
    )
    assert args_pre.workspace == str(ws_dir)
    args_post = parser.parse_args(
        ["setup", "--target", "vscode", "--scope", "workspace", "--dry-run", "-w", str(ws_dir)]
    )
    assert args_post.workspace == str(ws_dir)

    out = await _dispatch(args_pre)
    assert out["status"] == "ok"
    assert out["target"] == "cursor"
    assert out["scope"] == "workspace"
    assert out["dry_run"] is True
    assert out["harness_setup"]["mcp_config"]["action"] == "would_create"
    assert out["harness_setup"]["skill"]["action"] == "would_create"
    assert list(ws_dir.rglob("*")) == []


# -----------------------------------------------------------------------------
# 5. PyPI packaging & GitHub Actions workflow validation
# -----------------------------------------------------------------------------


def test_pyproject_pypi_metadata_and_version_parity() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    plugin = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))

    assert "version" in project["dynamic"]
    assert "version" not in project
    assert pyproject["tool"]["hatch"]["version"]["path"] == "src/agy_gemini_notebook/__init__.py"
    assert importlib.metadata.version("agy-gemini-notebook-plugin") == __version__
    assert plugin["version"] == __version__
    assert len(project["classifiers"]) >= 8
    for url_key in ("Homepage", "Repository", "Documentation", "Issues", "Changelog", "Author"):
        assert url_key in project["urls"]

    assert "all" in project["optional-dependencies"]
    all_extra: list[str] = project["optional-dependencies"]["all"]
    assert any("notebooklm-py" in dep for dep in all_extra)
    assert any("keyring" in dep for dep in all_extra)

    force_include = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert force_include["skills/gemini-notebook/SKILL.md"] == "agy_gemini_notebook/_assets/SKILL.md"
    assert force_include["rules/AGENTS.md"] == "agy_gemini_notebook/_assets/AGENTS.md"
    for src_rel in force_include:
        assert (REPO_ROOT / src_rel).is_file()

    sdist_cfg: dict[str, Any] = pyproject["tool"]["hatch"]["build"]["targets"]["sdist"]
    assert "/.agents" in sdist_cfg["exclude"]
    assert "/.notebooklm-auth" in sdist_cfg["exclude"]


def test_github_workflows_ci_and_release_present() -> None:
    ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    release_path = REPO_ROOT / ".github" / "workflows" / "release.yml"
    assert ci_path.is_file()
    assert release_path.is_file()

    ci_text = ci_path.read_text(encoding="utf-8")
    assert "actions/checkout@v6" in ci_text
    assert "astral-sh/setup-uv@v9.0.0" in ci_text
    assert 'cache-dependency-glob: "uv.lock"' in ci_text
    assert "uv sync --locked --all-extras" in ci_text
    assert "ruff check ." in ci_text
    assert "pytest" in ci_text
    assert "--cov=agy_gemini_notebook" in ci_text
    assert "uv build" in ci_text
    assert "agy_gemini_notebook/_assets/SKILL.md" in ci_text

    release_text = release_path.read_text(encoding="utf-8")
    assert "actions/checkout@v6" in release_text
    assert "astral-sh/setup-uv@v9.0.0" in release_text
    assert 'cache-dependency-glob: "uv.lock"' in release_text
    assert "uv sync --locked --all-extras" in release_text
    assert "actions/upload-artifact@v7" in release_text
    assert "actions/download-artifact@v8" in release_text
    assert "id-token: write" in release_text
    assert "pypa/gh-action-pypi-publish" in release_text
    assert "uv build" in release_text
    assert "agy_gemini_notebook/_assets/SKILL.md" in release_text
    assert "--ai" in release_text
