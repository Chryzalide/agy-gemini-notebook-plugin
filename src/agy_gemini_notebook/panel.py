"""Standalone loopback Web UI launcher (`agy-gemini-notebook panel`).

Serves the interactive Gemini Notebook context panel outside Antigravity 2 Desktop
(for T3 Code, VS Code, Cursor, Claude Code, Codex, or browser workflows), reusing
the existing token-authenticated HTTP server from either a git checkout or the
installed PyPI wheel `_assets/` bundle without writing Antigravity `server_info.json`.
"""

from __future__ import annotations

import importlib.resources
import importlib.util
import os
import secrets
import webbrowser
from dataclasses import dataclass
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import quote

from agy_gemini_notebook import __version__
from agy_gemini_notebook.config import _require_project_root, resolve_workspace_dir
from agy_gemini_notebook.harness_setup import detect_plugin_checkout_root

LOOPBACK_PANEL_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_PANEL_PORT: int = 8765


@dataclass(frozen=True)
class PanelServerHandle:
    """Running standalone Web UI panel server handle and connection metadata."""

    server: ThreadingHTTPServer
    host: str
    port: int
    token: str
    url: str
    workspace_dir: str | None
    asset_source: str


def resolve_panel_server_path(repo_root: Path | None = None) -> tuple[Path, str]:
    """Locate the panel HTTP server module from a checkout or bundled wheel assets."""
    checkout = detect_plugin_checkout_root(repo_root)
    if checkout is not None:
        sidecar_dir = checkout / "sidecars" / "notebook_context_panel"
        server_py = sidecar_dir / "server.py"
        ui_html = sidecar_dir / "ui.html"
        if server_py.is_file() and ui_html.is_file():
            return server_py.resolve(), "source_checkout"

    try:
        assets_dir = importlib.resources.files("agy_gemini_notebook").joinpath("_assets")
        server_res = assets_dir.joinpath("panel_server.py")
        ui_res = assets_dir.joinpath("ui.html")
        if (
            isinstance(server_res, Path)
            and isinstance(ui_res, Path)
            and server_res.is_file()
            and ui_res.is_file()
        ):
            return server_res.resolve(), "wheel_asset"
    except (FileNotFoundError, ModuleNotFoundError, OSError):
        pass

    raise FileNotFoundError(
        "Could not locate standalone panel assets (`panel_server.py` and `ui.html`) "
        "in either a source checkout or installed package `_assets/`."
    )


def load_panel_server_module(repo_root: Path | None = None) -> tuple[ModuleType, str]:
    """Dynamically load the panel server module and return `(module, asset_source)`."""
    server_path, asset_source = resolve_panel_server_path(repo_root=repo_root)
    spec = importlib.util.spec_from_file_location("agy_gemini_notebook_panel_server", server_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load panel server module from {server_path}.")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, asset_source


def resolve_panel_workspace(workspace_dir: str | Path | None = None) -> str | None:
    """Resolve the active workspace directory for the standalone panel server."""
    if workspace_dir is not None and str(workspace_dir).strip():
        ws = resolve_workspace_dir(workspace_dir)
        _require_project_root(ws)
        return str(ws)
    ws = resolve_workspace_dir(None)
    try:
        _require_project_root(ws)
        return str(ws)
    except ValueError:
        return None


def create_panel_server(
    *,
    host: str = "127.0.0.1",
    port: int | None = None,
    workspace_dir: str | Path | None = None,
    token: str | None = None,
    repo_root: Path | None = None,
) -> PanelServerHandle:
    """Create a loopback-only, token-authenticated standalone panel HTTP server."""
    cleaned_host = host.strip()
    if cleaned_host not in LOOPBACK_PANEL_HOSTS:
        allowed = ", ".join(sorted(LOOPBACK_PANEL_HOSTS))
        raise ValueError(
            f"Refusing non-loopback host {host!r} for standalone panel. Expected one of: {allowed}."
        )
    if port is not None and (isinstance(port, bool) or not (0 <= port <= 65535)):
        raise ValueError(f"Invalid port {port!r}; expected an integer between 0 and 65535.")

    resolved_ws = resolve_panel_workspace(workspace_dir)
    effective_token = (
        (token or os.environ.get("ANTIGRAVITY_SIDECAR_UI_TOKEN", "")).strip()
        or secrets.token_urlsafe(32)
    )

    server_mod, asset_source = load_panel_server_module(repo_root=repo_root)
    if port is None:
        try:
            server = server_mod.create_server(
                cleaned_host,
                DEFAULT_PANEL_PORT,
                workspace_dir=resolved_ws,
                auth_token=effective_token,
            )
        except OSError:
            server = server_mod.create_server(
                cleaned_host,
                0,
                workspace_dir=resolved_ws,
                auth_token=effective_token,
            )
    else:
        server = server_mod.create_server(
            cleaned_host,
            port,
            workspace_dir=resolved_ws,
            auth_token=effective_token,
        )

    actual_port = int(server.server_address[1])
    url_host = f"[{cleaned_host}]" if ":" in cleaned_host else cleaned_host
    url = f"http://{url_host}:{actual_port}/ui.html?token={quote(effective_token)}"
    return PanelServerHandle(
        server=server,
        host=cleaned_host,
        port=actual_port,
        token=effective_token,
        url=url,
        workspace_dir=resolved_ws,
        asset_source=asset_source,
    )


def run_panel_server(
    *,
    host: str = "127.0.0.1",
    port: int | None = None,
    workspace_dir: str | Path | None = None,
    open_browser: bool = False,
    check_only: bool = False,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Start the standalone panel HTTP server (or probe bind/asset readiness with `check_only`)."""
    handle = create_panel_server(
        host=host,
        port=port,
        workspace_dir=workspace_dir,
        repo_root=repo_root,
    )
    info: dict[str, Any] = {
        "status": "ok",
        "mode": "check" if check_only else "serving",
        "host": handle.host,
        "port": handle.port,
        "url": handle.url,
        "workspace_dir": handle.workspace_dir,
        "asset_source": handle.asset_source,
    }
    if check_only:
        handle.server.server_close()
        return info

    print(f"Gemini Notebook by Chryzalide Web Panel (v{__version__})", flush=True)
    print(f"Workspace : {handle.workspace_dir or 'none'}", flush=True)
    print(f"Open URL  : {handle.url}", flush=True)
    print("Press Ctrl+C to stop.", flush=True)
    if open_browser:
        webbrowser.open(handle.url)
    try:
        handle.server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        handle.server.server_close()
    return info
