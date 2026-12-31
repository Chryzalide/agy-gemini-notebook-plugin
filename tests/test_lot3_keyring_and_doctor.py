"""Unit tests for Lot 3 (v1.4.0): Optional OS Keyring Storage & Diagnostic `doctor` Command."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
import subprocess
import sys
import types
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import agy_gemini_notebook.doctor as doctor_mod
import agy_gemini_notebook.engines.rpc_bridge as rpc_mod
from agy_gemini_notebook import __version__, auth_store
from agy_gemini_notebook.cli import _dispatch, build_parser, main
from agy_gemini_notebook.config import (
    WorkspaceNotebookBinding,
    clear_adc_token_cache,
    save_workspace_binding,
)
from agy_gemini_notebook.engines.rpc_bridge import (
    NotebookAuthRequiredError,
    NotebookRpcBridge,
)
from agy_gemini_notebook.mcp_server import notebook_status


class _FakeUsableKeyringBackend:
    """Fake OS keyring backend class for testing."""


class _FailKeyringBackend:
    """Fake unusable keyring backend mimicking `keyring.backends.fail.Keyring`."""

    __module__ = "keyring.backends.fail"


def _install_fake_keyring(
    monkeypatch: pytest.MonkeyPatch,
    *,
    usable: bool = True,
    initial: dict[tuple[str, str], str] | None = None,
    corrupt_readback: bool = False,
) -> tuple[types.ModuleType, dict[tuple[str, str], str]]:
    """Inject an in-memory fake `keyring` module into `sys.modules`."""
    store: dict[tuple[str, str], str] = dict(initial or {})
    mod = types.ModuleType("keyring")

    class _PasswordDeleteError(Exception):
        pass

    def get_keyring() -> Any:
        if usable:
            return _FakeUsableKeyringBackend()
        obj = _FailKeyringBackend()
        return obj

    def get_password(service: str, username: str) -> str | None:
        val = store.get((service, username))
        if corrupt_readback and val is not None:
            return '{"corrupted": true}'
        return val

    def set_password(service: str, username: str, password: str) -> None:
        store[(service, username)] = password

    def delete_password(service: str, username: str) -> None:
        if (service, username) not in store:
            raise _PasswordDeleteError("Password not found")
        del store[(service, username)]

    mod.get_keyring = get_keyring  # type: ignore[attr-defined]
    mod.get_password = get_password  # type: ignore[attr-defined]
    mod.set_password = set_password  # type: ignore[attr-defined]
    mod.delete_password = delete_password  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "keyring", mod)
    return mod, store


def _write_secure_storage(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    path.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


# -----------------------------------------------------------------------------
# 1. auth_store unit tests (backend resolution, ephemeral files, migration)
# -----------------------------------------------------------------------------


def test_storage_backend_validation_and_profile_normalization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NOTEBOOKLM_STORAGE_BACKEND", raising=False)
    assert auth_store.resolve_storage_backend() == "file"

    monkeypatch.setenv("NOTEBOOKLM_STORAGE_BACKEND", "KEYRING")
    assert auth_store.resolve_storage_backend() == "keyring"
    assert auth_store.resolve_storage_backend("file") == "file"

    with pytest.raises(ValueError, match="Invalid NOTEBOOKLM_STORAGE_BACKEND"):
        auth_store.resolve_storage_backend("sqlite")

    assert auth_store.keyring_username(None) == "profile:default"
    assert auth_store.keyring_username("work") == "profile:work"
    with pytest.raises(ValueError, match="Invalid profile"):
        auth_store.keyring_username("../escape")


def test_describe_keyring_backend_states(monkeypatch: pytest.MonkeyPatch) -> None:
    # Missing keyring package
    monkeypatch.setattr(auth_store, "is_keyring_installed", lambda: False)
    missing = auth_store.describe_keyring_backend()
    assert missing["installed"] is False
    assert missing["available"] is False

    # Installed but unusable fail backend
    monkeypatch.setattr(auth_store, "is_keyring_installed", lambda: True)
    _install_fake_keyring(monkeypatch, usable=False)
    unusable = auth_store.describe_keyring_backend()
    assert unusable["installed"] is True
    assert unusable["available"] is False
    assert "No usable OS keyring backend" in (unusable["error"] or "")

    # Installed and usable OS backend
    _install_fake_keyring(monkeypatch, usable=True)
    ok = auth_store.describe_keyring_backend()
    assert ok["installed"] is True
    assert ok["available"] is True
    assert ok["error"] is None


def test_ephemeral_storage_file_permissions_and_cleanup_on_success_and_error() -> None:
    env_before = dict(os.environ)
    secret = json.dumps({"cookies": [{"name": "SID", "value": "secret-val"}]})

    captured_file: Path | None = None
    captured_dir: Path | None = None
    with auth_store.ephemeral_storage_file(secret) as path:
        captured_file = path
        captured_dir = path.parent
        assert path.is_file()
        assert path.read_text(encoding="utf-8") == secret
        if os.name != "nt":
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert dict(os.environ) == env_before

    assert captured_file is not None and not captured_file.exists()
    assert captured_dir is not None and not captured_dir.exists()
    assert dict(os.environ) == env_before

    # Cleanup must also run when an exception is raised inside the context
    err_file: Path | None = None
    err_dir: Path | None = None
    with pytest.raises(RuntimeError, match="boom"), auth_store.ephemeral_storage_file(secret) as path:
        err_file = path
        err_dir = path.parent
        raise RuntimeError("boom")

    assert err_file is not None and not err_file.exists()
    assert err_dir is not None and not err_dir.exists()

    with pytest.raises(ValueError, match="must not be empty"), auth_store.ephemeral_storage_file(""):
        pass
    with pytest.raises(TypeError, match="JSON object"), auth_store.ephemeral_storage_file("[1, 2, 3]"):
        pass


def test_migrate_to_keyring_and_back_to_file_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, store = _install_fake_keyring(monkeypatch, usable=True)
    nlm_home = tmp_path / "home_nlm"
    fallback_dir = tmp_path / "fallback_nlm"
    monkeypatch.setenv("NOTEBOOKLM_HOME", str(nlm_home))
    monkeypatch.delenv("NOTEBOOKLM_AUTH_JSON", raising=False)

    payload = {"cookies": [{"name": "SID", "value": "tok-123"}]}
    home_file = _write_secure_storage(
        nlm_home / "profiles" / "work" / "storage_state.json",
        payload,
    )
    fb_file = _write_secure_storage(
        fallback_dir / "profiles" / "work" / "storage_state.json",
        payload,
    )

    # Migrate to keyring (deletes both plaintext files by default)
    res_kr = auth_store.migrate_to_keyring(profile="work", fallback_dir=fallback_dir)
    assert res_kr["status"] == "migrated"
    assert res_kr["service"] == "agy-gemini-notebook"
    assert res_kr["username"] == "profile:work"
    assert not home_file.exists()
    assert not fb_file.exists()
    assert len(res_kr["removed_files"]) == 2
    assert store[("agy-gemini-notebook", "profile:work")] == json.dumps(payload)

    # Status in keyring mode should show clean keyring source and zero warnings
    monkeypatch.setenv("NOTEBOOKLM_STORAGE_BACKEND", "keyring")
    st = auth_store.get_auth_storage_status(profile="work", fallback_dir=fallback_dir)
    assert st["active_backend"] == "keyring"
    assert st["effective_source"] == "keyring"
    assert st["keyring"]["has_secret"] is True
    assert st["file"]["has_file"] is False
    assert st["warnings"] == []

    # Migrate back to file (removes keyring entry by default and writes 0600 file on POSIX)
    res_file = auth_store.migrate_to_file(profile="work")
    assert res_file["status"] == "migrated"
    assert res_file["backend"] == "file"
    assert res_file["file_mode"] == ("ntfs_acl" if os.name == "nt" else "0600")
    assert res_file["permissions_ok"] is True
    assert res_file["keyring_entry_removed"] is True
    assert ("agy-gemini-notebook", "profile:work") not in store

    restored_path = Path(res_file["storage_path"])
    assert restored_path.is_file()
    assert json.loads(restored_path.read_text(encoding="utf-8")) == payload
    if os.name != "nt":
        assert stat.S_IMODE(restored_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(restored_path.parent.stat().st_mode) == 0o700


def test_migrate_to_keyring_aborts_deletion_if_readback_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_keyring(monkeypatch, usable=True, corrupt_readback=True)
    nlm_home = tmp_path / "home_nlm"
    monkeypatch.setenv("NOTEBOOKLM_HOME", str(nlm_home))
    src_file = _write_secure_storage(
        nlm_home / "profiles" / "default" / "storage_state.json",
        {"cookies": [{"name": "SID", "value": "original"}]},
    )

    with pytest.raises(RuntimeError, match="read-back verification failed"):
        auth_store.migrate_to_keyring(profile="default", fallback_dir=tmp_path / "empty_fb")

    # Plaintext file MUST remain untouched when read-back verification fails
    assert src_file.is_file()


# -----------------------------------------------------------------------------
# 2. NotebookRpcBridge keyring materialization, concurrency, login & status
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rpc_bridge_open_client_keyring_concurrent_profiles_and_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work_secret = json.dumps({"cookies": [{"name": "ACCOUNT", "value": "work-cookie"}]})
    personal_secret = json.dumps({"cookies": [{"name": "ACCOUNT", "value": "personal-cookie"}]})
    _install_fake_keyring(
        monkeypatch,
        usable=True,
        initial={
            ("agy-gemini-notebook", "profile:work"): work_secret,
            ("agy-gemini-notebook", "profile:personal"): personal_secret,
        },
    )
    monkeypatch.setenv("NOTEBOOKLM_STORAGE_BACKEND", "keyring")
    monkeypatch.delenv("NOTEBOOKLM_AUTH_JSON", raising=False)

    env_snapshot = dict(os.environ)
    observed: list[dict[str, Any]] = []
    both_entered = asyncio.Event()
    entered_count = 0

    @asynccontextmanager
    async def fake_from_storage(**kwargs: Any):
        nonlocal entered_count
        storage_path = Path(kwargs["path"])
        assert storage_path.is_file()
        if os.name != "nt":
            assert stat.S_IMODE(storage_path.stat().st_mode) == 0o600
            assert stat.S_IMODE(storage_path.parent.stat().st_mode) == 0o700
        content = json.loads(storage_path.read_text(encoding="utf-8"))
        observed.append({"path": storage_path, "dir": storage_path.parent, "content": content})

        entered_count += 1
        if entered_count == 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=2.0)

        fake_client = MagicMock()
        fake_client.account_cookie = content["cookies"][0]["value"]
        yield fake_client

    import notebooklm

    monkeypatch.setattr(notebooklm.NotebookLMClient, "from_storage", staticmethod(fake_from_storage))

    async def _use_profile(prof: str) -> str:
        bridge = NotebookRpcBridge(profile=prof)
        assert bridge.has_saved_session() is True
        async with bridge._open_client() as client:
            return str(client.account_cookie)

    res_work, res_personal = await asyncio.gather(
        _use_profile("work"),
        _use_profile("personal"),
    )
    assert res_work == "work-cookie"
    assert res_personal == "personal-cookie"
    assert len(observed) == 2
    # Each concurrent profile got a distinct ephemeral directory
    assert observed[0]["dir"] != observed[1]["dir"]
    # Both ephemeral files and directories were cleaned up in `finally`
    for entry in observed:
        assert not entry["path"].exists()
        assert not entry["dir"].exists()
    # Process environment was never mutated
    assert dict(os.environ) == env_snapshot


@pytest.mark.asyncio
async def test_rpc_bridge_keyring_missing_secret_and_login_to_keyring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, store = _install_fake_keyring(monkeypatch, usable=True)
    monkeypatch.setenv("NOTEBOOKLM_STORAGE_BACKEND", "keyring")
    monkeypatch.delenv("NOTEBOOKLM_AUTH_JSON", raising=False)
    monkeypatch.setattr(rpc_mod, "FALLBACK_AUTH_DIR", tmp_path / ".notebooklm-auth")

    bridge = NotebookRpcBridge(profile="work")
    assert bridge.has_saved_session() is False
    with pytest.raises(NotebookAuthRequiredError, match="OS keyring"):
        async with bridge._open_client():
            pass

    # Test login() writes directly into keyring and leaves zero files on disk
    ephemeral_paths_seen: list[Path] = []

    async def fake_subproc(*cmd: str, **kwargs: Any) -> Any:
        storage_idx = cmd.index("--storage") + 1
        target_path = Path(cmd[storage_idx])
        ephemeral_paths_seen.append(target_path)
        target_path.write_text(
            json.dumps({"cookies": [{"name": "SID", "value": "fresh-keyring"}]}),
            encoding="utf-8",
        )
        proc = MagicMock()
        proc.returncode = 0
        proc.communicate = AsyncMock(return_value=(b"Login OK", b""))
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_subproc)
    login_res = await bridge.login(browser_cookies="chrome")
    assert login_res["status"] == "authenticated"
    assert login_res["storage_backend"] == "keyring"
    assert login_res["storage_service"] == "agy-gemini-notebook"
    assert login_res["storage_username"] == "profile:work"
    assert ("agy-gemini-notebook", "profile:work") in store
    # Ephemeral login file and its directory were cleaned up
    assert len(ephemeral_paths_seen) == 1
    assert not ephemeral_paths_seen[0].exists()
    assert not ephemeral_paths_seen[0].parent.exists()
    assert not (tmp_path / ".notebooklm-auth").exists()

    # notebook_status should reflect keyring backend and setup_ready=True
    clear_adc_token_cache()
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    monkeypatch.delenv("GCP_PROJECT_NUMBER", raising=False)
    monkeypatch.setenv("NOTEBOOKLM_PROFILE", "work")
    status = await notebook_status(workspace_dir=str(tmp_path))
    assert status["rpc_bridge"]["storage_backend"] == "keyring"
    assert status["rpc_bridge"]["has_saved_session"] is True
    assert status["rpc_bridge"]["keyring_service"] == "agy-gemini-notebook"
    assert status["rpc_bridge"]["keyring_username"] == "profile:work"
    assert status["setup_ready"] is True


# -----------------------------------------------------------------------------
# 3. Doctor diagnostic engine tests
# -----------------------------------------------------------------------------


def test_doctor_healthy_full_stack_and_no_secret_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_adc_token_cache()
    _install_fake_keyring(
        monkeypatch,
        usable=True,
        initial={("agy-gemini-notebook", "profile:default"): json.dumps({"cookies": []})},
    )
    monkeypatch.setenv("NOTEBOOKLM_STORAGE_BACKEND", "keyring")
    monkeypatch.setenv("NOTEBOOKLM_HOME", str(tmp_path / "empty_nlm_home"))
    monkeypatch.setenv("GCP_PROJECT_ID", "demo-proj-123")
    monkeypatch.setenv("NOTEBOOK_API_ACCESS_TOKEN", "ya29.fake-v1-secret")
    monkeypatch.setenv("GCP_PROJECT_NUMBER", "987654321012")
    monkeypatch.setenv("GCP_ACCESS_TOKEN", "ya29.fake-gcp-secret")
    monkeypatch.delenv("NOTEBOOK_STRICT_OFFICIAL_ONLY", raising=False)
    monkeypatch.delenv("NOTEBOOKLM_AUTH_JSON", raising=False)

    # Create mock plugin root with .venv, plugin.json, and sidecar files
    fake_root = tmp_path / "plugin_repo"
    (fake_root / ".venv" / "bin").mkdir(parents=True)
    (fake_root / ".venv" / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
    (fake_root / "plugin.json").write_text(
        json.dumps({"name": "gemini-notebook", "version": __version__}),
        encoding="utf-8",
    )
    sidecar_dir = fake_root / "sidecars" / "notebook_context_panel"
    sidecar_dir.mkdir(parents=True)
    for fname in ("sidecar.json", "server.py", "ui.html"):
        (sidecar_dir / fname).write_text("{}", encoding="utf-8")

    # Create valid Antigravity 2 plugin symlink (copy directory if Windows lacks symlink privilege)
    import shutil

    plugins_dir = tmp_path / "agy_plugins"
    plugins_dir.mkdir(parents=True)
    link_target = plugins_dir / "gemini-notebook"
    try:
        link_target.symlink_to(fake_root, target_is_directory=True)
    except OSError:
        shutil.copytree(fake_root, link_target)

    # Create valid workspace binding
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir()
    save_workspace_binding(
        WorkspaceNotebookBinding(notebook_id="nb-123", title="Architecture Spec"),
        workspace_dir=ws_dir,
    )

    # Mock gcloud binary + enabled notebook.googleapis.com check
    monkeypatch.setattr(doctor_mod.shutil, "which", lambda name: "/usr/bin/gcloud" if name == "gcloud" else None)

    def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="notebook.googleapis.com\n", stderr="")

    monkeypatch.setattr(doctor_mod.subprocess, "run", fake_run)

    # Start an ephemeral loopback socket so sidecar liveness check passes
    sidecar_data_dir = tmp_path / "sidecar_data"
    sidecar_data_dir.mkdir(mode=0o700)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        info_path = sidecar_data_dir / "server_info.json"
        info_path.write_text(
            json.dumps(
                {
                    "host": "127.0.0.1",
                    "port": port,
                    "pid": os.getpid(),
                    "token": "SUPER-SECRET-SIDECAR-TOKEN",
                }
            ),
            encoding="utf-8",
        )
        os.chmod(info_path, 0o600)

        report = doctor_mod.run_doctor(
            workspace_dir=ws_dir,
            plugin_root=fake_root,
            plugins_dir=plugins_dir,
            sidecar_data_dirs=[sidecar_data_dir],
            fallback_dir=tmp_path / "empty_fb",
        )

    assert report["overall_status"] == "healthy"
    assert report["setup_ready"] is True
    assert report["summary"]["fail"] == 0
    assert report["summary"]["warn"] == 0

    by_id = {c["id"]: c for c in report["checks"]}
    assert by_id["environment.python_runtime"]["status"] == "pass"
    assert by_id["environment.packages"]["status"] == "pass"
    assert by_id["engine_1a.official_v1"]["status"] == "pass"
    assert by_id["engine_1b.gcp_enterprise"]["status"] == "pass"
    assert by_id["engine_2.session"]["status"] == "pass"
    assert by_id["engine_2.permissions"]["status"] == "pass"
    assert by_id["routing.readiness"]["status"] == "pass"
    assert by_id["workspace.binding"]["status"] == "pass"
    assert by_id["antigravity.plugin_symlink"]["status"] == "pass"
    assert by_id["sidecar.status"]["status"] == "pass"
    assert by_id["sidecar.status"]["details"]["running"] is True

    # Ensure NO secret tokens appear in JSON or human output
    human_text = doctor_mod.format_doctor_human(report)
    json_text = json.dumps(report)
    for secret in ("SUPER-SECRET-SIDECAR-TOKEN", "ya29.fake-v1-secret", "ya29.fake-gcp-secret"):
        assert secret not in json_text
        assert secret not in human_text
    assert "Overall Status: HEALTHY" in human_text
    assert "[PASS] sidecar.status" in human_text


def test_doctor_detects_insecure_permissions_broken_symlink_invalid_binding_and_strict_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_adc_token_cache()
    monkeypatch.setenv("NOTEBOOKLM_STORAGE_BACKEND", "file")
    monkeypatch.setenv("NOTEBOOK_STRICT_OFFICIAL_ONLY", "1")
    monkeypatch.setenv("GCP_PROJECT_ID", "demo-proj-456")
    monkeypatch.setenv("NOTEBOOK_API_ACCESS_TOKEN", "ya29.fake-v1")
    monkeypatch.delenv("GCP_PROJECT_NUMBER", raising=False)
    monkeypatch.delenv("GCP_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("NOTEBOOKLM_AUTH_JSON", raising=False)

    # Create world-readable 0644 storage file inside 0755 dir
    nlm_home = tmp_path / "nlm_home"
    bad_dir = nlm_home / "profiles" / "default"
    bad_dir.mkdir(parents=True)
    os.chmod(bad_dir, 0o755)
    bad_file = bad_dir / "storage_state.json"
    bad_file.write_text(json.dumps({"cookies": []}), encoding="utf-8")
    os.chmod(bad_file, 0o644)
    monkeypatch.setenv("NOTEBOOKLM_HOME", str(nlm_home))

    # Broken Antigravity symlink (or directory missing plugin.json if Windows lacks symlink privilege)
    plugins_dir = tmp_path / "agy_plugins"
    plugins_dir.mkdir()
    bad_link = plugins_dir / "gemini-notebook"
    try:
        bad_link.symlink_to(tmp_path / "does-not-exist", target_is_directory=True)
    except OSError:
        bad_link.mkdir()

    # Invalid workspace binding JSON
    ws_dir = tmp_path / "workspace"
    (ws_dir / ".agents").mkdir(parents=True)
    (ws_dir / ".agents" / "notebook.json").write_text("{not-valid-json", encoding="utf-8")

    # Stale Sidecar server_info.json (closed port, dead PID)
    sidecar_data_dir = tmp_path / "sidecar_data"
    sidecar_data_dir.mkdir(mode=0o700)
    stale_info = sidecar_data_dir / "server_info.json"
    stale_info.write_text(
        json.dumps({"host": "127.0.0.1", "port": 1, "pid": 999999999, "token": "abc"}),
        encoding="utf-8",
    )
    os.chmod(stale_info, 0o600)

    # Engine 1a has notebook.googleapis.com disabled
    monkeypatch.setattr(doctor_mod.shutil, "which", lambda name: "/usr/bin/gcloud" if name == "gcloud" else None)
    monkeypatch.setattr(
        doctor_mod.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
    )

    report = doctor_mod.run_doctor(
        workspace_dir=ws_dir,
        plugins_dir=plugins_dir,
        sidecar_data_dirs=[sidecar_data_dir],
        fallback_dir=tmp_path / "empty_fb",
    )

    assert report["overall_status"] == "unhealthy"
    by_id = {c["id"]: c for c in report["checks"]}
    assert by_id["engine_1a.official_v1"]["status"] == "warn"
    assert "gcloud services enable notebook.googleapis.com" in (
        by_id["engine_1a.official_v1"]["remediation"] or ""
    )
    assert by_id["engine_2.session"]["status"] == "info"
    assert "strict_official_only=True" in by_id["engine_2.session"]["summary"]
    if os.name != "nt":
        assert by_id["engine_2.permissions"]["status"] == "fail"
    else:
        assert by_id["engine_2.permissions"]["status"] == "pass"
    assert by_id["workspace.binding"]["status"] == "fail"
    assert by_id["antigravity.plugin_symlink"]["status"] == "fail"
    assert by_id["sidecar.status"]["status"] == "warn"

    human = doctor_mod.format_doctor_human(report)
    assert "Overall Status: UNHEALTHY" in human
    if os.name != "nt":
        assert "[FAIL] engine_2.permissions" in human
    else:
        assert "[FAIL] workspace.binding" in human
    assert "Fix:" in human


# -----------------------------------------------------------------------------
# 4. CLI parser, dispatch & exit code tests
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cli_auth_storage_and_doctor_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = build_parser()

    args_st = parser.parse_args(["auth-storage", "status", "--profile", "work"])
    assert args_st.command == "auth-storage"
    assert args_st.auth_storage_action == "status"
    assert args_st.profile == "work"

    args_mkr = parser.parse_args(
        ["auth-storage", "migrate-to-keyring", "--profile", "work", "--keep-files"]
    )
    assert args_mkr.auth_storage_action == "migrate-to-keyring"
    assert args_mkr.keep_files is True

    args_mf = parser.parse_args(
        ["auth-storage", "migrate-to-file", "--profile", "work", "--keep-keyring"]
    )
    assert args_mf.auth_storage_action == "migrate-to-file"
    assert args_mf.keep_keyring is True

    args_doc = parser.parse_args(["doctor", "--human", "--no-gcloud-service-check"])
    assert args_doc.command == "doctor"
    assert args_doc.human is True
    assert args_doc.no_gcloud_service_check is True

    # Dispatch auth-storage roundtrip via CLI
    _install_fake_keyring(monkeypatch, usable=True)
    nlm_home = tmp_path / "cli_nlm_home"
    monkeypatch.setenv("NOTEBOOKLM_HOME", str(nlm_home))
    monkeypatch.setenv("NOTEBOOKLM_STORAGE_BACKEND", "file")
    monkeypatch.delenv("NOTEBOOKLM_AUTH_JSON", raising=False)
    monkeypatch.setattr(auth_store, "DEFAULT_FALLBACK_AUTH_DIR", tmp_path / "empty_fb")

    src_file = _write_secure_storage(
        nlm_home / "profiles" / "work" / "storage_state.json",
        {"cookies": [{"name": "SID", "value": "cli-test"}]},
    )

    st_res = await _dispatch(args_st)
    assert st_res["status"] == "ok"
    assert st_res["file"]["has_file"] is True

    mkr_res = await _dispatch(args_mkr)
    assert mkr_res["status"] == "migrated"
    assert src_file.is_file()  # --keep-files was passed

    mf_res = await _dispatch(args_mf)
    assert mf_res["status"] == "migrated"
    assert mf_res["keyring_entry_removed"] is False  # --keep-keyring was passed


def test_cli_main_doctor_human_exit_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Unhealthy doctor report should print human output and exit with code 1
    monkeypatch.setattr(
        "agy_gemini_notebook.cli.run_doctor",
        lambda **_kw: {
            "status": "ok",
            "version": __version__,
            "overall_status": "unhealthy",
            "setup_ready": False,
            "routing_mode": "unconfigured",
            "strict_official_only": False,
            "workspace_dir": str(tmp_path),
            "summary": {"pass": 1, "warn": 0, "fail": 1, "info": 0, "total": 2},
            "checks": [
                {
                    "id": "routing.readiness",
                    "category": "routing",
                    "status": "fail",
                    "summary": "No authenticated engine.",
                    "details": {},
                    "remediation": "Run login.",
                }
            ],
        },
    )
    with pytest.raises(SystemExit) as exc_info:
        main(["doctor", "--human"])
    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "Overall Status: UNHEALTHY" in captured.out
    assert "Fix: Run login." in captured.out

    # Healthy doctor report should exit normally with code 0
    monkeypatch.setattr(
        "agy_gemini_notebook.cli.run_doctor",
        lambda **_kw: {
            "status": "ok",
            "version": __version__,
            "overall_status": "healthy",
            "setup_ready": True,
            "routing_mode": "official_v1_hybrid",
            "strict_official_only": False,
            "workspace_dir": str(tmp_path),
            "summary": {"pass": 2, "warn": 0, "fail": 0, "info": 0, "total": 2},
            "checks": [],
        },
    )
    main(["doctor", "--human"])
    captured_ok = capsys.readouterr()
    assert "Overall Status: HEALTHY" in captured_ok.out
