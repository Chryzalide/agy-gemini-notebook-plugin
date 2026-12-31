"""Comprehensive Environment, Authentication, Security & Integration Diagnostics (`doctor`).

Audits:
1. Python runtime, plugin `.venv`, and core/optional package dependencies
2. Engine 1a — Official Consumer Gemini Notebook API v1 (ADC + `GCP_PROJECT_ID` + `notebook.googleapis.com`)
3. Engine 1b — Official Google Cloud NotebookLM Enterprise (`GCP_PROJECT_NUMBER` + `gcloud`)
4. Engine 2 — Complementary RPC Bridge (session, storage backend, `0600`/`0700` permissions, `strict_official_only`)
5. Overall routing mode and readiness
6. Workspace binding (`.agents/notebook.json`)
7. Antigravity 2 plugin symlink & `plugin.json` manifest
8. Sidecar UI files, `server_info.json` permissions, and loopback process liveness
"""

from __future__ import annotations

import ctypes
import importlib.metadata
import importlib.util
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

from agy_gemini_notebook import __version__
from agy_gemini_notebook.auth_store import (
    PLUGIN_ROOT,
    get_auth_storage_status,
    resolve_fallback_auth_dir,
    resolve_storage_backend,
)
from agy_gemini_notebook.config import (
    PluginConfig,
    WorkspaceNotebookBinding,
    load_workspace_binding,
    resolve_effective_binding_path,
    resolve_workspace_dir,
    validate_gcp_project_id,
)
from agy_gemini_notebook.engines.router import (
    OperationCapability,
    describe_routing_mode,
    resolve_engine_for_capability,
)

CORE_PACKAGES: tuple[tuple[str, str], ...] = (
    ("mcp", "mcp"),
    ("httpx", "httpx"),
    ("pydantic", "pydantic"),
)
OPTIONAL_PACKAGES: tuple[tuple[str, str], ...] = (
    ("notebooklm", "notebooklm-py"),
    ("rookie_cookies", "rookie-cookies"),
    ("keyring", "keyring"),
)
LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


def _make_check(
    check_id: str,
    category: str,
    status: str,
    summary: str,
    *,
    details: dict[str, Any] | None = None,
    remediation: str | None = None,
) -> dict[str, Any]:
    return {
        "id": check_id,
        "category": category,
        "status": status,
        "summary": summary,
        "details": details or {},
        "remediation": remediation,
    }


def _package_info(module_name: str, dist_name: str) -> dict[str, Any]:
    if module_name in sys.modules:
        installed = True
    else:
        try:
            installed = importlib.util.find_spec(module_name) is not None
        except ValueError:
            installed = False
    version: str | None = None
    if installed:
        with suppress(importlib.metadata.PackageNotFoundError):
            version = importlib.metadata.version(dist_name)
    return {"module": module_name, "package": dist_name, "installed": installed, "version": version}


def _check_python_and_venv(
    plugin_root: Path,
    *,
    storage_backend: str,
    strict_official_only: bool,
    is_checkout: bool = True,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    ver_info = sys.version_info
    py_version = f"{ver_info.major}.{ver_info.minor}.{ver_info.micro}"
    py_ok = (ver_info.major, ver_info.minor) >= (3, 11)

    venv_py_candidates = [
        plugin_root / ".venv" / "bin" / "python",
        plugin_root / ".venv" / "bin" / "python3",
        plugin_root / ".venv" / "Scripts" / "python.exe",
    ]
    venv_python = next((p for p in venv_py_candidates if p.is_file()), None)
    in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)

    if not py_ok:
        py_status = "fail"
        py_summary = f"Python {py_version} detected (requires Python >= 3.11)."
        py_remediation = "Install Python 3.11+ and recreate `.venv` via `./scripts/setup.sh`."
    elif venv_python is None and not is_checkout:
        py_status = "pass"
        py_summary = f"Python {py_version} ready (installed package environment)."
        py_remediation = None
    elif venv_python is None:
        py_status = "warn"
        py_summary = f"Python {py_version} active, but plugin `.venv` was not found."
        py_remediation = "Run `uv sync --all-extras` or `./scripts/setup.sh --check` in the plugin directory."
    else:
        py_status = "pass"
        py_summary = f"Python {py_version} ready (plugin `.venv` present)."
        py_remediation = None

    checks.append(
        _make_check(
            "environment.python_runtime",
            "environment",
            py_status,
            py_summary,
            details={
                "python_version": py_version,
                "executable": sys.executable,
                "in_virtualenv": in_venv,
                "plugin_venv_python": str(venv_python) if venv_python else None,
            },
            remediation=py_remediation,
        )
    )

    core_map = {dist: _package_info(mod, dist) for mod, dist in CORE_PACKAGES}
    opt_map = {dist: _package_info(mod, dist) for mod, dist in OPTIONAL_PACKAGES}
    missing_core = [dist for dist, info in core_map.items() if not info["installed"]]

    if missing_core:
        pkg_status = "fail"
        pkg_summary = f"Missing required core package(s): {', '.join(missing_core)}."
        pkg_remediation = "Run `uv sync --all-extras` or `pip install -e '.[rpc,keyring,dev]'`."
    elif storage_backend == "keyring" and not opt_map["keyring"]["installed"]:
        pkg_status = "fail"
        pkg_summary = (
            "Core packages installed, but `keyring` is missing while "
            "`NOTEBOOKLM_STORAGE_BACKEND=keyring` is enabled."
        )
        pkg_remediation = "Install optional keyring support with `pip install -e '.[keyring]'` (or `uv sync --extra keyring`)."
    elif not strict_official_only and not opt_map["notebooklm-py"]["installed"]:
        pkg_status = "warn"
        pkg_summary = "Core packages installed; optional `notebooklm-py` is not installed (Engine 2 unavailable)."
        pkg_remediation = "Install Engine 2 support with `pip install -e '.[rpc]'` (or enable `NOTEBOOK_STRICT_OFFICIAL_ONLY=1`)."
    else:
        installed_opt = [dist for dist, info in opt_map.items() if info["installed"]]
        opt_note = ", ".join(installed_opt) if installed_opt else "none"
        pkg_status = "pass"
        pkg_summary = f"Core packages installed (mcp, httpx, pydantic); optional installed: {opt_note}."
        pkg_remediation = None

    checks.append(
        _make_check(
            "environment.packages",
            "environment",
            pkg_status,
            pkg_summary,
            details={"core": core_map, "optional": opt_map},
            remediation=pkg_remediation,
        )
    )
    return checks


def _probe_notebook_api_enabled(project_id: str, timeout: float = 6.0) -> tuple[bool | None, str | None]:
    """Check whether `notebook.googleapis.com` is enabled on `project_id` via `gcloud`."""
    try:
        res = subprocess.run(
            [
                "gcloud",
                "services",
                "list",
                "--enabled",
                "--filter=config.name:notebook.googleapis.com",
                "--format=value(config.name)",
                "--project",
                project_id,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            return None, err or f"`gcloud services list` exited with code {res.returncode}."
        enabled = any(
            line.strip() == "notebook.googleapis.com" for line in res.stdout.splitlines()
        )
        return enabled, None
    except subprocess.TimeoutExpired:
        return None, "Timed out checking `notebook.googleapis.com` via `gcloud services list`."
    except OSError as exc:
        return None, str(exc)


def _check_engine_1a(
    cfg: PluginConfig,
    binding: WorkspaceNotebookBinding | None,
    *,
    gcloud_bin: str | None,
    check_gcloud_services: bool = True,
) -> tuple[dict[str, Any], bool]:
    """Audit Engine 1a (Official Consumer Gemini Notebook API v1)."""
    raw_project_id = cfg.gcp_project_id or (binding.gcp_project_id if binding else None)
    try:
        project_id = validate_gcp_project_id(raw_project_id)
    except ValueError as exc:
        return (
            _make_check(
                "engine_1a.official_v1",
                "engine_1a",
                "fail",
                f"Invalid `GCP_PROJECT_ID` configuration: {exc}",
                details={"raw_project_id": raw_project_id},
                remediation="Set `GCP_PROJECT_ID` to a valid Google Cloud Project ID.",
            ),
            False,
        )

    adc_authenticated = False
    if cfg.notebook_api_access_token or (project_id and gcloud_bin):
        adc_authenticated = cfg.has_notebook_v1_token()

    service_enabled: bool | None = None
    service_probe_error: str | None = None
    if project_id and gcloud_bin and check_gcloud_services:
        service_enabled, service_probe_error = _probe_notebook_api_enabled(project_id)

    v1_ready = bool(project_id and adc_authenticated)
    details = {
        "configured": bool(project_id),
        "project_id": project_id,
        "gcloud_installed": bool(gcloud_bin),
        "adc_authenticated": adc_authenticated,
        "notebook_api_enabled": service_enabled,
        "service_probe_error": service_probe_error,
        "api_endpoint": "https://notebook.googleapis.com/v1",
    }

    if not project_id:
        return (
            _make_check(
                "engine_1a.official_v1",
                "engine_1a",
                "info",
                "Engine 1a (Official Consumer API v1) is not configured (`GCP_PROJECT_ID` unset).",
                details=details,
                remediation=(
                    "For official personal-account API v1 access, set `GCP_PROJECT_ID` and run "
                    "`agy-gemini-notebook login --official-api --project <PROJECT_ID>`."
                ),
            ),
            False,
        )

    if not adc_authenticated:
        return (
            _make_check(
                "engine_1a.official_v1",
                "engine_1a",
                "warn",
                f"Engine 1a configured for project `{project_id}`, but ADC credentials are missing or expired.",
                details=details,
                remediation=f"Run `agy-gemini-notebook login --official-api --project {project_id}`.",
            ),
            False,
        )

    if service_enabled is False:
        return (
            _make_check(
                "engine_1a.official_v1",
                "engine_1a",
                "warn",
                f"Engine 1a ADC authenticated, but `notebook.googleapis.com` is not enabled on `{project_id}`.",
                details=details,
                remediation=f"Run `gcloud services enable notebook.googleapis.com --project {project_id}`.",
            ),
            v1_ready,
        )

    api_note = (
        "`notebook.googleapis.com` enabled"
        if service_enabled is True
        else "API enablement not verified"
    )
    return (
        _make_check(
            "engine_1a.official_v1",
            "engine_1a",
            "pass",
            f"Engine 1a ready for project `{project_id}` (ADC authenticated; {api_note}).",
            details=details,
        ),
        v1_ready,
    )


def _check_engine_1b(
    cfg: PluginConfig,
    binding: WorkspaceNotebookBinding | None,
    *,
    gcloud_bin: str | None,
) -> tuple[dict[str, Any], bool]:
    """Audit Engine 1b (Official Google Cloud Enterprise v1alpha Discovery Engine)."""
    project_num = cfg.gcp_project_number or (binding.gcp_project_number if binding else None)
    location = binding.gcp_location if (binding and binding.gcp_location) else cfg.gcp_location
    endpoint_loc = (
        binding.gcp_endpoint_location
        if (binding and binding.gcp_endpoint_location)
        else cfg.gcp_endpoint_location
    )
    engine_id = cfg.gcp_engine_id or (binding.gcp_engine_id if binding else None)

    gcloud_authenticated = False
    if cfg.gcp_access_token or (project_num and gcloud_bin):
        try:
            gcloud_authenticated = bool(cfg.get_gcloud_token())
        except RuntimeError:
            gcloud_authenticated = False

    gcp_ready = bool(project_num and gcloud_authenticated)
    details = {
        "configured": bool(project_num),
        "project_number": project_num,
        "location": location,
        "endpoint_location": endpoint_loc,
        "engine_id": engine_id,
        "gcloud_installed": bool(gcloud_bin),
        "gcloud_authenticated": gcloud_authenticated,
    }

    if not project_num:
        return (
            _make_check(
                "engine_1b.gcp_enterprise",
                "engine_1b",
                "info",
                "Engine 1b (GCP Enterprise v1alpha) is not configured (`GCP_PROJECT_NUMBER` unset).",
                details=details,
                remediation=(
                    "For Google Workspace / Enterprise accounts, set `GCP_PROJECT_NUMBER` "
                    "and authenticate with `agy-gemini-notebook login --gcloud`."
                ),
            ),
            False,
        )

    if not gcloud_authenticated:
        rem = (
            "Install the Google Cloud CLI (`gcloud`) and run `agy-gemini-notebook login --gcloud`."
            if not gcloud_bin and not cfg.gcp_access_token
            else "Run `agy-gemini-notebook login --gcloud` (or set `GCP_ACCESS_TOKEN`)."
        )
        return (
            _make_check(
                "engine_1b.gcp_enterprise",
                "engine_1b",
                "warn",
                f"Engine 1b configured for project `{project_num}`, but `gcloud` OAuth token is unavailable.",
                details=details,
                remediation=rem,
            ),
            False,
        )

    return (
        _make_check(
            "engine_1b.gcp_enterprise",
            "engine_1b",
            "pass",
            f"Engine 1b ready for project `{project_num}` (`{endpoint_loc}/{location}`, `gcloud` authenticated).",
            details=details,
        ),
        gcp_ready,
    )


def _check_engine_2(
    bridge: Any,
    *,
    strict_official_only: bool,
    official_ready: bool,
    fallback_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Audit Engine 2 session, storage backend, `0600`/`0700` permissions, and `strict_official_only`."""
    checks: list[dict[str, Any]] = []

    try:
        storage_backend = resolve_storage_backend(bridge._storage_backend)
    except ValueError as exc:
        checks.append(
            _make_check(
                "engine_2.session",
                "engine_2",
                "fail",
                f"Invalid Engine 2 storage backend configuration: {exc}",
                remediation="Set `NOTEBOOKLM_STORAGE_BACKEND` to `file` or `keyring`.",
            )
        )
        return checks, False

    storage_info = get_auth_storage_status(
        profile=bridge.profile,
        storage_path=bridge.storage_path,
        backend=storage_backend,
        fallback_dir=fallback_dir,
    )
    session_present = storage_info["effective_source"] != "none"
    session_expired = bool(storage_info.get("session_expired"))
    expiry_info = storage_info.get("session_expiry")
    session_valid = bool(
        storage_info.get("session_valid")
        if "session_valid" in storage_info
        else session_present
    )
    expired_cookies = list((expiry_info or {}).get("expired_cookies") or [])
    kr_info = storage_info["keyring"]
    file_info = storage_info["file"]

    session_details = {
        "strict_official_only": strict_official_only,
        "notebooklm_py_installed": bridge.is_available(),
        "storage_backend": storage_backend,
        "effective_source": storage_info["effective_source"],
        "has_saved_session": session_valid,
        "session_present": session_present,
        "session_expired": session_expired,
        "expired_cookies": expired_cookies,
        "session_expires_at": (expiry_info or {}).get("expires_at"),
        "profile": storage_info["profile"],
        "keyring": kr_info,
        "primary_storage_path": file_info["primary_path"],
    }

    if strict_official_only:
        checks.append(
            _make_check(
                "engine_2.session",
                "engine_2",
                "info",
                "Engine 2 RPC bridge is hard-blocked (`strict_official_only=True`).",
                details=session_details,
            )
        )
    elif storage_backend == "keyring" and not kr_info.get("available"):
        checks.append(
            _make_check(
                "engine_2.session",
                "engine_2",
                "fail",
                f"Engine 2 configured for `keyring`, but OS keyring is unavailable: {kr_info.get('error')}",
                details=session_details,
                remediation=(
                    "Install `pip install -e '.[keyring]'` with a working OS secret service, "
                    "or switch to `NOTEBOOKLM_STORAGE_BACKEND=file`."
                ),
            )
        )
    elif session_present and session_expired:
        expired_note = ", ".join(expired_cookies) if expired_cookies else "cookies expired"
        checks.append(
            _make_check(
                "engine_2.session",
                "engine_2",
                "warn",
                (
                    f"Engine 2 session in `{storage_info['effective_source']}` "
                    f"(profile `{storage_info['profile']}`) has expired ({expired_note})."
                ),
                details=session_details,
                remediation="Refresh your Engine 2 session with `agy-gemini-notebook login --browser-cookies auto`.",
            )
        )
    elif session_present and not session_valid:
        checks.append(
            _make_check(
                "engine_2.session",
                "engine_2",
                "warn",
                (
                    f"Engine 2 session in `{storage_info['effective_source']}` "
                    f"(profile `{storage_info['profile']}`) is unreadable or invalid JSON."
                ),
                details=session_details,
                remediation="Re-import your Engine 2 session with `agy-gemini-notebook login --browser-cookies auto`.",
            )
        )
    elif session_valid:
        checks.append(
            _make_check(
                "engine_2.session",
                "engine_2",
                "pass",
                f"Engine 2 session ready via `{storage_info['effective_source']}` (profile `{storage_info['profile']}`).",
                details=session_details,
            )
        )
    else:
        status_lvl = "info" if official_ready else "warn"
        rem = (
            "Run `agy-gemini-notebook auth-storage migrate-to-keyring` or `agy-gemini-notebook login`."
            if storage_backend == "keyring"
            else "Run `agy-gemini-notebook login --browser-cookies auto` to enable Q&A, Deep Research, and Studio."
        )
        checks.append(
            _make_check(
                "engine_2.session",
                "engine_2",
                status_lvl,
                f"No Engine 2 session found for backend `{storage_backend}` (profile `{storage_info['profile']}`).",
                details=session_details,
                remediation=rem,
            )
        )

    # Permissions audit across all discovered storage files (`0600`/`0700`)
    file_audits: list[dict[str, Any]] = list(file_info.get("all_permissions") or [])
    insecure_issues: list[str] = []
    for audit in file_audits:
        if not audit.get("ok"):
            insecure_issues.extend(audit.get("issues") or [])

    if insecure_issues:
        checks.append(
            _make_check(
                "engine_2.permissions",
                "engine_2",
                "fail",
                f"Insecure permissions detected on Engine 2 session storage ({len(insecure_issues)} issue(s)).",
                details={"files": file_audits, "issues": insecure_issues},
                remediation=(
                    "Tighten permissions to `chmod 600` (files) and `chmod 700` (parent dirs), "
                    "or migrate to OS keyring via `agy-gemini-notebook auth-storage migrate-to-keyring`."
                ),
            )
        )
    elif storage_backend == "keyring" and file_audits:
        checks.append(
            _make_check(
                "engine_2.permissions",
                "engine_2",
                "warn",
                f"{len(file_audits)} plaintext `storage_state.json` file(s) remain on disk while `keyring` mode is active.",
                details={"files": file_audits},
                remediation=(
                    "Run `agy-gemini-notebook auth-storage migrate-to-keyring` (without `--keep-files`) "
                    "or remove old plaintext session files after verifying keyring auth."
                ),
            )
        )
    elif file_audits:
        checks.append(
            _make_check(
                "engine_2.permissions",
                "engine_2",
                "pass",
                f"All {len(file_audits)} local session file(s) enforce strict `0600`/`0700` permissions.",
                details={"files": file_audits},
            )
        )
    elif storage_backend == "keyring":
        checks.append(
            _make_check(
                "engine_2.permissions",
                "engine_2",
                "pass",
                "No plaintext session files on disk; credentials managed by OS keyring.",
                details={"files": []},
            )
        )
    else:
        checks.append(
            _make_check(
                "engine_2.permissions",
                "engine_2",
                "info",
                "No local `storage_state.json` files found on disk to audit.",
                details={"files": []},
            )
        )

    return checks, bool(session_valid and not strict_official_only)


def _check_workspace_binding(
    workspace_dir: str | Path | None,
) -> tuple[dict[str, Any], WorkspaceNotebookBinding | None]:
    """Audit `.agents/notebook.json` workspace binding validity."""
    binding_path, inherited, main_wt = resolve_effective_binding_path(workspace_dir)
    if not binding_path.is_file():
        return (
            _make_check(
                "workspace.binding",
                "workspace",
                "info",
                f"No workspace notebook binding found at `{binding_path}`.",
                details={
                    "binding_file": str(binding_path),
                    "exists": False,
                    "inherited_from_main_worktree": inherited,
                    "git_main_worktree": str(main_wt) if main_wt else None,
                },
                remediation="Run `agy-gemini-notebook attach <notebook_id>` or `agy-gemini-notebook create \"Title\"`.",
            ),
            None,
        )

    try:
        binding = load_workspace_binding(workspace_dir)
    except Exception as exc:  # noqa: BLE001
        return (
            _make_check(
                "workspace.binding",
                "workspace",
                "fail",
                f"Invalid workspace binding in `{binding_path}`: {exc}",
                details={
                    "binding_file": str(binding_path),
                    "exists": True,
                    "error": str(exc),
                    "inherited_from_main_worktree": inherited,
                    "git_main_worktree": str(main_wt) if main_wt else None,
                },
                remediation="Fix `.agents/notebook.json` or re-run `agy-gemini-notebook attach <notebook_id>`.",
            ),
            None,
        )

    assert binding is not None
    return (
        _make_check(
            "workspace.binding",
            "workspace",
            "pass",
            f"Workspace bound to notebook `{binding.notebook_id}`"
            + (f" ({binding.title})" if binding.title else "")
            + (" (inherited from main Git worktree)" if inherited else "")
            + ".",
            details={
                "binding_file": str(binding_path),
                "exists": True,
                "notebook_id": binding.notebook_id,
                "title": binding.title,
                "engine": binding.engine,
                "aliases_count": len(binding.aliases),
                "active_source_ids_count": len(binding.active_source_ids),
                "strict_official_only": binding.strict_official_only,
                "inherited_from_main_worktree": inherited,
                "git_main_worktree": str(main_wt) if main_wt else None,
            },
        ),
        binding,
    )


def _check_antigravity_symlink(
    plugin_root: Path,
    *,
    plugins_dir: Path | None = None,
    is_checkout: bool = True,
) -> dict[str, Any]:
    """Audit the Antigravity 2 plugin symlink and `plugin.json` manifest."""
    eff_plugins_dir = plugins_dir or (Path.home() / ".gemini" / "config" / "plugins")
    link_path = eff_plugins_dir / "gemini-notebook"
    is_symlink = link_path.is_symlink()
    exists = link_path.exists()

    if is_symlink and not exists:
        target = None
        with suppress(OSError):
            target = str(os.readlink(link_path))
        return _make_check(
            "antigravity.plugin_symlink",
            "antigravity",
            "fail",
            f"Broken Antigravity 2 plugin symlink at `{link_path}` -> `{target}`.",
            details={"link_path": str(link_path), "is_symlink": True, "target": target},
            remediation=f"Remove the broken link and run `ln -s {plugin_root} {link_path}` (or `./scripts/setup.sh --check`).",
        )

    if not exists:
        if not is_checkout:
            return _make_check(
                "antigravity.plugin_symlink",
                "antigravity",
                "info",
                (
                    f"Installed from Python package/wheel (no local checkout symlink at `{link_path}`; "
                    "run `agy-gemini-notebook setup --target ...` for MCP & SKILL.md registration)."
                ),
                details={
                    "link_path": str(link_path),
                    "exists": False,
                    "install_mode": "wheel",
                },
            )
        return _make_check(
            "antigravity.plugin_symlink",
            "antigravity",
            "warn",
            f"Antigravity 2 plugin link not found at `{link_path}`.",
            details={"link_path": str(link_path), "exists": False},
            remediation="Run `agy-gemini-notebook setup` or `./scripts/setup.sh --check` to register the plugin in Antigravity 2.",
        )

    resolved_target = link_path.resolve()
    manifest_path = resolved_target / "plugin.json"
    if not manifest_path.is_file():
        return _make_check(
            "antigravity.plugin_symlink",
            "antigravity",
            "fail",
            f"Plugin link `{link_path}` exists, but `plugin.json` is missing at `{resolved_target}`.",
            details={
                "link_path": str(link_path),
                "is_symlink": is_symlink,
                "resolved_target": str(resolved_target),
            },
            remediation="Point the symlink to a valid `agy-gemini-notebook-plugin` checkout.",
        )

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return _make_check(
            "antigravity.plugin_symlink",
            "antigravity",
            "fail",
            f"Failed to parse `{manifest_path}`: {exc}",
            details={"manifest_path": str(manifest_path), "error": str(exc)},
            remediation="Restore a valid `plugin.json` manifest.",
        )

    manifest_version = str(manifest.get("version") or "")
    matches_root = resolved_target == plugin_root.resolve()
    details = {
        "link_path": str(link_path),
        "is_symlink": is_symlink,
        "resolved_target": str(resolved_target),
        "matches_current_repo": matches_root,
        "manifest_name": manifest.get("name"),
        "manifest_version": manifest_version,
        "package_version": __version__,
    }

    if manifest_version and manifest_version != __version__:
        return _make_check(
            "antigravity.plugin_symlink",
            "antigravity",
            "warn",
            f"Plugin manifest version (`{manifest_version}`) differs from installed package (`{__version__}`).",
            details=details,
            remediation="Re-sync the `.venv` (`uv sync --all-extras`) or verify the symlink target.",
        )

    return _make_check(
        "antigravity.plugin_symlink",
        "antigravity",
        "pass",
        f"Antigravity 2 plugin linked at `{link_path}` (v{manifest_version or __version__}).",
        details=details,
    )


def _default_sidecar_data_dirs() -> list[Path]:
    dirs: list[Path] = []
    exec_dir = os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "").strip()
    if exec_dir:
        dirs.append(Path(exec_dir))
    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    base = Path(app_data) if app_data else (Path.home() / ".gemini" / "antigravity")
    dirs.append(base / "sidecar_data" / "gemini-notebook" / "notebook_context_panel" / "data")
    dirs.append(base / "sidecar_data" / "notebook_context_panel" / "data")
    return dirs


def _is_pid_alive(pid: Any) -> bool | None:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    if pid == os.getpid():
        return True
    if os.name == "nt":
        # Never call os.kill(pid, 0) on Windows: signal 0 maps to CTRL_C_EVENT.
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return None
        kernel32 = windll.kernel32
        process_query_limited_information = 0x1000
        error_access_denied = 5
        still_active = 259
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            get_last_error = getattr(ctypes, "get_last_error", None)
            if callable(get_last_error) and get_last_error() == error_access_denied:
                return True
            return bool(kernel32.GetLastError() == error_access_denied)
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return None
            return bool(exit_code.value == still_active)
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None


def _is_loopback_port_open(host: str, port: Any, timeout: float = 0.5) -> bool | None:
    if host not in LOOPBACK_HOSTS or not isinstance(port, int) or not (1 <= port <= 65535):
        return None
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _check_sidecar_status(
    plugin_root: Path,
    *,
    sidecar_data_dirs: list[Path] | None = None,
    plugins_dir: Path | None = None,
    is_checkout: bool = True,
) -> dict[str, Any]:
    """Audit Sidecar UI assets, `server_info.json` permissions, and loopback liveness."""
    sidecar_dir = plugin_root / "sidecars" / "notebook_context_panel"
    if not is_checkout and not (sidecar_dir / "sidecar.json").is_file():
        eff_plugins_dir = plugins_dir or (Path.home() / ".gemini" / "config" / "plugins")
        linked_sidecar = (
            eff_plugins_dir / "gemini-notebook" / "sidecars" / "notebook_context_panel"
        )
        if (linked_sidecar / "sidecar.json").is_file():
            sidecar_dir = linked_sidecar

    dirs = sidecar_data_dirs if sidecar_data_dirs is not None else _default_sidecar_data_dirs()
    info_path: Path | None = None
    for d in dirs:
        candidate = d / "server_info.json"
        if candidate.is_file():
            info_path = candidate
            break

    required_files = ["sidecar.json", "server.py", "ui.html"]
    missing = [name for name in required_files if not (sidecar_dir / name).is_file()]
    if missing:
        if not is_checkout and info_path is None:
            return _make_check(
                "sidecar.status",
                "sidecar",
                "info",
                "Installed from PyPI wheel (Antigravity Desktop Sidecar uses a git source checkout; run `agy-gemini-notebook panel` for the standalone Web UI).",
                details={
                    "install_mode": "wheel",
                    "running": False,
                    "server_info_path": None,
                },
            )
        if is_checkout:
            return _make_check(
                "sidecar.status",
                "sidecar",
                "fail",
                f"Missing Sidecar UI file(s) in `{sidecar_dir}`: {', '.join(missing)}.",
                details={"sidecar_dir": str(sidecar_dir), "missing_files": missing},
                remediation="Restore the `sidecars/notebook_context_panel/` directory from the repository.",
            )

    if info_path is None:
        return _make_check(
            "sidecar.status",
            "sidecar",
            "info",
            "Sidecar UI files verified; sidecar HTTP server is not currently running.",
            details={"sidecar_dir": str(sidecar_dir), "running": False, "server_info_path": None},
            remediation=(
                "Antigravity 2 launches the Sidecar automatically when the plugin is enabled; "
                "reload Antigravity 2 once after a fresh install."
            ),
        )

    perm_mode = stat.S_IMODE(info_path.stat().st_mode)
    perm_ok = True if os.name == "nt" else (perm_mode & 0o077) == 0
    try:
        data = json.loads(info_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return _make_check(
            "sidecar.status",
            "sidecar",
            "warn",
            f"Found unreadable `server_info.json` at `{info_path}`: {exc}",
            details={"server_info_path": str(info_path), "file_mode": f"{perm_mode:04o}"},
            remediation="Reload Antigravity 2 to regenerate `server_info.json`.",
        )

    host = str(data.get("host") or "")
    port = data.get("port")
    pid = data.get("pid")
    has_token = bool(data.get("token"))
    pid_alive = _is_pid_alive(pid)
    port_open = _is_loopback_port_open(host, port)

    details = {
        "sidecar_dir": str(sidecar_dir),
        "server_info_path": str(info_path),
        "file_mode": f"{perm_mode:04o}",
        "permissions_ok": perm_ok,
        "host": host,
        "port": port,
        "pid": pid,
        "has_token": has_token,
        "pid_alive": pid_alive,
        "port_open": port_open,
        "running": bool(pid_alive and port_open),
    }

    if not perm_ok:
        return _make_check(
            "sidecar.status",
            "sidecar",
            "warn",
            f"Sidecar `server_info.json` has overly permissive mode `{perm_mode:04o}` (expected `0600`).",
            details=details,
            remediation=f"Run `chmod 600 {info_path}` and reload Antigravity 2.",
        )

    if pid_alive is False or port_open is False:
        return _make_check(
            "sidecar.status",
            "sidecar",
            "warn",
            f"Stale `server_info.json` found at `{info_path}` (process not reachable on `{host}:{port}`).",
            details=details,
            remediation="Reload Antigravity 2 to restart the Sidecar UI server.",
        )

    return _make_check(
        "sidecar.status",
        "sidecar",
        "pass",
        f"Sidecar UI server listening on `{host}:{port}` (pid {pid}, token protected).",
        details=details,
    )


def run_doctor(
    workspace_dir: str | Path | None = None,
    *,
    profile: str | None = None,
    check_gcloud_services: bool = True,
    plugin_root: Path | None = None,
    plugins_dir: Path | None = None,
    sidecar_data_dirs: list[Path] | None = None,
    fallback_dir: Path | None = None,
) -> dict[str, Any]:
    """Run all plugin, engine, security, workspace, and Sidecar diagnostics."""
    eff_root = (plugin_root or PLUGIN_ROOT).resolve()
    is_checkout = (eff_root / "plugin.json").is_file()
    eff_ws = str(resolve_workspace_dir(workspace_dir))
    eff_fallback = resolve_fallback_auth_dir(fallback_dir)

    cfg = PluginConfig(notebooklm_profile=profile) if profile else PluginConfig()
    binding_check, binding = _check_workspace_binding(workspace_dir)
    strict_official_only = bool(
        cfg.strict_official_only or (binding.strict_official_only if binding else False)
    )

    try:
        storage_backend = resolve_storage_backend()
    except ValueError:
        storage_backend = "invalid"

    gcloud_bin = shutil.which("gcloud")

    checks: list[dict[str, Any]] = []
    checks.extend(
        _check_python_and_venv(
            eff_root,
            storage_backend=storage_backend,
            strict_official_only=strict_official_only,
            is_checkout=is_checkout,
        )
    )

    e1a_check, v1_ready = _check_engine_1a(
        cfg,
        binding,
        gcloud_bin=gcloud_bin,
        check_gcloud_services=check_gcloud_services,
    )
    checks.append(e1a_check)

    e1b_check, gcp_ready = _check_engine_1b(cfg, binding, gcloud_bin=gcloud_bin)
    checks.append(e1b_check)

    # Resolve engine bundle cleanly even if binding failed validation
    routing_mode = "unconfigured"
    rpc_bridge: Any
    if binding is not None or not resolve_effective_binding_path(workspace_dir)[0].is_file():
        _, bundle = resolve_engine_for_capability(
            OperationCapability.LIST_NOTEBOOKS,
            engine="auto",
            workspace_dir=eff_ws,
        )
        if profile:
            bundle.rpc.profile = profile
        routing_mode = describe_routing_mode(bundle)
        rpc_bridge = bundle.rpc
    else:
        from agy_gemini_notebook.engines.rpc_bridge import NotebookRpcBridge

        rpc_bridge = NotebookRpcBridge(config=cfg, profile=profile)

    e2_checks, rpc_ready = _check_engine_2(
        rpc_bridge,
        strict_official_only=strict_official_only,
        official_ready=bool(v1_ready or gcp_ready),
        fallback_dir=eff_fallback,
    )
    checks.extend(e2_checks)

    setup_ready = bool(v1_ready or gcp_ready or (rpc_ready and not strict_official_only))
    checks.append(
        _make_check(
            "routing.readiness",
            "routing",
            "pass" if setup_ready else "fail",
            (
                f"Setup ready (routing mode: `{routing_mode}`)."
                if setup_ready
                else "No authenticated Gemini Notebook engine is ready."
            ),
            details={
                "setup_ready": setup_ready,
                "routing_mode": routing_mode,
                "strict_official_only": strict_official_only,
                "engine_1a_ready": v1_ready,
                "engine_1b_ready": gcp_ready,
                "engine_2_ready": rpc_ready,
            },
            remediation=(
                None
                if setup_ready
                else (
                    "Authenticate Engine 1a (`agy-gemini-notebook login --official-api --project <ID>`), "
                    "Engine 1b (`GCP_PROJECT_NUMBER` + `agy-gemini-notebook login --gcloud`), "
                    "or Engine 2 (`agy-gemini-notebook login --browser-cookies auto`)."
                )
            ),
        )
    )

    checks.append(binding_check)
    checks.append(
        _check_antigravity_symlink(eff_root, plugins_dir=plugins_dir, is_checkout=is_checkout)
    )
    checks.append(
        _check_sidecar_status(
            eff_root,
            sidecar_data_dirs=sidecar_data_dirs,
            plugins_dir=plugins_dir,
            is_checkout=is_checkout,
        )
    )

    counts = {"pass": 0, "warn": 0, "fail": 0, "info": 0}
    for chk in checks:
        st = chk["status"]
        if st in counts:
            counts[st] += 1

    if counts["fail"] > 0:
        overall_status = "unhealthy"
    elif counts["warn"] > 0:
        overall_status = "degraded"
    else:
        overall_status = "healthy"

    return {
        "status": "ok",
        "version": __version__,
        "overall_status": overall_status,
        "setup_ready": setup_ready,
        "routing_mode": routing_mode,
        "strict_official_only": strict_official_only,
        "workspace_dir": eff_ws,
        "summary": {**counts, "total": len(checks)},
        "checks": checks,
    }


def format_doctor_human(report: dict[str, Any]) -> str:
    """Format a `run_doctor()` report into a concise, human-readable terminal summary."""
    summary = report.get("summary") or {}
    overall = str(report.get("overall_status") or "unknown").upper()
    lines = [
        f"Gemini Notebook by Chryzalide — Doctor Report (v{report.get('version', __version__)})",
        (
            f"Overall Status: {overall} "
            f"({summary.get('pass', 0)} pass, {summary.get('warn', 0)} warn, "
            f"{summary.get('fail', 0)} fail, {summary.get('info', 0)} info)"
        ),
        f"Workspace:      {report.get('workspace_dir')}",
        (
            f"Routing Mode:   {report.get('routing_mode')} "
            f"(strict_official_only={report.get('strict_official_only')})"
        ),
        "",
    ]

    badges = {"pass": "[PASS]", "warn": "[WARN]", "fail": "[FAIL]", "info": "[INFO]"}
    for chk in report.get("checks") or []:
        badge = badges.get(chk.get("status", "info"), "[INFO]")
        lines.append(f"{badge} {chk.get('id')} — {chk.get('summary')}")
        rem = chk.get("remediation")
        if rem and chk.get("status") in ("warn", "fail"):
            lines.append(f"       Fix: {rem}")

    return "\n".join(lines)
