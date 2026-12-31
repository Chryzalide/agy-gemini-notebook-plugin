"""Interactive HTTP & JSON API server for the Antigravity 2 Gemini Notebook Sidecar Panel."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import secrets
import socket
import subprocess
import sys
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

SIDECAR_DIR = Path(__file__).resolve().parent
REPO_ROOT = SIDECAR_DIR.parent.parent


def _strip_sidecar_dir_from_sys_path(sidecar_dir: Path) -> None:
    """Remove `sidecar_dir` from `sys.path` so local CLI shims never shadow packages."""
    resolved_sidecar = sidecar_dir.resolve()
    cleaned: list[str] = []
    for entry in sys.path:
        try:
            cand = (Path.cwd() if entry == "" else Path(entry)).resolve()
        except OSError:
            cleaned.append(entry)
            continue
        if cand != resolved_sidecar:
            cleaned.append(entry)
    sys.path[:] = cleaned


def _find_venv_python(repo_root: Path) -> Path | None:
    """Return the unresolved `.venv` Python launcher path (preserving `pyvenv.cfg` lookup)."""
    for rel in (
        Path(".venv") / "bin" / "python",
        Path(".venv") / "bin" / "python3",
        Path(".venv") / "Scripts" / "python.exe",
    ):
        cand = repo_root / rel
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    return None


def _is_running_in_repo_venv(repo_root: Path) -> bool:
    """Return True when the current interpreter is already running inside `repo_root/.venv`."""
    venv_dir = repo_root / ".venv"
    if not venv_dir.is_dir():
        return False
    return Path(sys.prefix).resolve() == venv_dir.resolve()


def _maybe_reexec_in_venv(repo_root: Path, *, argv: list[str] | None = None) -> bool:
    """Re-exec the sidecar server under `.venv`'s Python to avoid ABI mismatches."""
    if os.environ.get("_AGY_SIDECAR_VENV_REEXEC") == "1" or _is_running_in_repo_venv(repo_root):
        return False
    venv_py = _find_venv_python(repo_root)
    if venv_py is None:
        return False
    os.environ["_AGY_SIDECAR_VENV_REEXEC"] = "1"
    target_args = [
        str(venv_py),
        str(Path(__file__).resolve()),
        *(argv if argv is not None else sys.argv[1:]),
    ]
    if os.name != "nt":
        os.execv(str(venv_py), target_args)
        return True
    raise SystemExit(subprocess.call(target_args))


def _matching_venv_site_packages(
    repo_root: Path,
    version_info: tuple[int, int] | None = None,
) -> list[Path]:
    """Return only `.venv` `site-packages` matching the running Python major.minor version."""
    major, minor = (
        version_info
        if version_info is not None
        else (sys.version_info.major, sys.version_info.minor)
    )
    matches: list[Path] = []
    for lib_name in ("lib", "lib64"):
        cand = repo_root / ".venv" / lib_name / f"python{major}.{minor}" / "site-packages"
        if cand.is_dir() and cand not in matches:
            matches.append(cand)
    win_cand = repo_root / ".venv" / "Lib" / "site-packages"
    cfg_path = repo_root / ".venv" / "pyvenv.cfg"
    if win_cand.is_dir() and cfg_path.is_file():
        try:
            cfg_text = cfg_path.read_text(encoding="utf-8")
        except OSError:
            cfg_text = ""
        for line in cfg_text.splitlines():
            key, _, val = line.partition("=")
            if key.strip().lower() in ("version", "version_info"):
                if val.strip().startswith(f"{major}.{minor}."):
                    matches.append(win_cand)
                break
    return matches


# Prevent `sidecars/notebook_context_panel/notebooklm.py` from shadowing `notebooklm`.
_strip_sidecar_dir_from_sys_path(SIDECAR_DIR)
if __name__ == "__main__":
    _maybe_reexec_in_venv(REPO_ROOT)

if (REPO_ROOT / "src").is_dir() and str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
for _venv_site in _matching_venv_site_packages(REPO_ROOT):
    if str(_venv_site) not in sys.path:
        sys.path.insert(0, str(_venv_site))

from agy_gemini_notebook.auth_store import (
    KEYRING_SERVICE_NAME,
    check_storage_permissions,
    is_keyring_installed,
    keyring_username,
)
from agy_gemini_notebook.config import (
    OutputFileExistsError,
    PluginConfig,
    _require_project_root,
    clear_workspace_binding,
    describe_environment,
    extract_and_validate_resource_id,
    get_binding_path,
    load_workspace_binding,
    load_workspace_binding_safe,
    resolve_effective_binding_path,
    resolve_workspace_dir,
    save_workspace_binding,
    updated_binding,
    validate_gcp_project_id,
    validate_workspace_file_path,
    validate_workspace_output_path,
)
from agy_gemini_notebook.engines.gcp_enterprise_rest import GcpNotebookEnterpriseClient
from agy_gemini_notebook.engines.google_notebook_v1 import (
    GoogleNotebookV1Client,
    _derive_kind_from_mime,
)
from agy_gemini_notebook.engines.router import (
    EngineBundle,
    OperationCapability,
    describe_routing_mode,
    resolve_engine_for_capability,
)
from agy_gemini_notebook.engines.rpc_bridge import (
    COMPLIANCE_NOTICE,
    NotebookRpcBridge,
    _normalize_artifact_kind,
)
from agy_gemini_notebook.mcp_server import (
    _extract_notebook_id,
    notebook_artifacts,
    notebook_attach,
    notebook_create,
    notebook_get,
    notebook_list,
    notebook_login,
    notebook_sync_files,
)

DEFAULT_DOC_CANDIDATES: tuple[str, ...] = (
    "README.md",
    "AGENTS.md",
    "next-steps.md",
    "CONTRIBUTING.md",
    "ARCHITECTURE.md",
)

DOWNLOADABLE_ARTIFACT_KINDS: frozenset[str] = frozenset(
    {
        "audio",
        "video",
        "report",
        "slide_deck",
        "data_table",
        "infographic",
        "mind_map",
        "quiz",
        "flashcards",
    }
)

ARTIFACT_DEFAULT_EXTENSIONS: dict[str, str] = {
    "audio": ".mp3",
    "video": ".mp4",
    "report": ".md",
    "slide_deck": ".pdf",
    "data_table": ".csv",
    "infographic": ".png",
    "mind_map": ".json",
    "quiz": ".json",
    "flashcards": ".json",
}

ARTIFACT_DOWNLOAD_FORMATS: dict[str, tuple[str, ...]] = {
    "slide_deck": ("pdf", "pptx"),
    "quiz": ("json", "markdown", "html"),
    "flashcards": ("json", "markdown", "html"),
}

FORMAT_EXTENSIONS: dict[str, str] = {
    "pdf": ".pdf",
    "pptx": ".pptx",
    "json": ".json",
    "markdown": ".md",
    "html": ".html",
}


def discover_workspace_docs(workspace_dir: str | Path | None = None) -> list[str]:
    """Return relative paths of common markdown/documentation files in the workspace."""
    root = resolve_workspace_dir(workspace_dir)
    found: list[str] = []
    for name in DEFAULT_DOC_CANDIDATES:
        candidate = root / name
        if candidate.is_file():
            found.append(name)

    docs_dir = root / "docs"
    if docs_dir.is_dir():
        for doc_path in sorted(docs_dir.rglob("*.md"))[:15]:
            if doc_path.is_file():
                rel = doc_path.relative_to(root).as_posix()
                if rel not in found:
                    found.append(rel)
    return found


def normalize_notebook_summary(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a notebook entry from either GCP REST v1alpha or RPC bridge."""
    raw_id = raw.get("notebookId") or raw.get("id") or ""
    if not raw_id and raw.get("name"):
        raw_id = _extract_notebook_id(str(raw["name"]))
    notebook_id = _extract_notebook_id(str(raw_id)) if raw_id else ""
    title = raw.get("title") or raw.get("displayName") or notebook_id or "Untitled Notebook"
    sources = raw.get("sources")
    sources_count = raw.get("sourcesCount")
    if sources_count is None and isinstance(sources, list):
        sources_count = len(sources)
    return {
        **raw,
        "notebookId": notebook_id,
        "title": title,
        "emoji": raw.get("emoji"),
        "sourcesCount": sources_count,
    }


def normalize_source_item(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a source object from either GCP REST v1alpha or RPC bridge for the UI."""
    raw_id: Any = raw.get("sourceId") or raw.get("id") or ""
    if isinstance(raw_id, dict):
        raw_id = raw_id.get("id") or ""
    if not raw_id and raw.get("name"):
        raw_id = str(raw["name"]).split("/")[-1]
    source_id = str(raw_id).strip()

    title = (
        raw.get("title")
        or raw.get("displayName")
        or raw.get("sourceName")
        or source_id
        or "Untitled Source"
    )
    raw_meta = raw.get("metadata")
    metadata: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    word_count = raw.get("wordCount")
    if word_count is None:
        word_count = metadata.get("wordCount")

    raw_status = raw.get("status")
    if not raw_status and raw.get("state"):
        state_val = str(raw["state"]).upper()
        raw_status = {
            "ACTIVE": "ready",
            "PROCESSING": "processing",
            "FAILED": "failed",
            "DELETING": "deleting",
        }.get(state_val, state_val.lower())

    status = str(raw_status or "ready").lower()
    if status.startswith("source_status_"):
        status = status.replace("source_status_", "")

    raw_kind = raw.get("kind") or raw.get("sourceType")
    if not raw_kind and (raw.get("mimeType") or raw.get("mime_type")):
        raw_kind = _derive_kind_from_mime(str(raw.get("mimeType") or raw.get("mime_type")))
    kind = str(raw_kind or "document").lower()
    return {
        **raw,
        "sourceId": source_id,
        "title": str(title),
        "kind": kind,
        "status": status,
        "wordCount": word_count,
    }


def _build_artifact_filename(
    title: str,
    kind: str,
    artifact_id: str,
    output_format: str | None = None,
) -> str:
    """Build a safe, workspace-friendly filename (no dots or path separators) for an artifact."""
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", (title or "").strip().lower()).strip("-_")[:60]
    if not slug:
        slug = (
            re.sub(r"[^A-Za-z0-9_-]+", "-", (artifact_id or kind or "artifact").lower()).strip(
                "-_"
            )[:40]
            or "artifact"
        )
    ext = (
        FORMAT_EXTENSIONS.get(output_format.strip().lower())
        if output_format and output_format.strip()
        else None
    ) or ARTIFACT_DEFAULT_EXTENSIONS.get(kind, ".bin")
    return f"{slug}{ext}"


def normalize_artifact_item(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a Studio artifact record from `notebook_artifacts` for the Sidecar UI."""
    artifact_id = str(raw.get("artifactId") or raw.get("id") or "").strip()
    title = str(
        raw.get("title") or raw.get("displayName") or artifact_id or "Untitled Artifact"
    ).strip()
    kind = _normalize_artifact_kind(str(raw.get("kind") or raw.get("artifactType") or "unknown"))
    status = str(raw.get("status") or "completed").strip().lower()
    available_formats = list(ARTIFACT_DOWNLOAD_FORMATS.get(kind, ()))
    default_filename = _build_artifact_filename(title, kind, artifact_id)
    suggested_path = f"docs/artifacts/{default_filename}"
    downloadable = bool(
        kind in DOWNLOADABLE_ARTIFACT_KINDS and status in ("completed", "complete", "ready")
    )
    return {
        **raw,
        "artifactId": artifact_id,
        "title": title,
        "kind": kind,
        "status": status,
        "downloadable": downloadable,
        "availableFormats": available_formats,
        "defaultFilename": default_filename,
        "suggestedPath": suggested_path,
    }


def _refusal(res: dict[str, Any], **empty: Any) -> dict[str, Any]:
    """Forward a refusal with its own status and reason, so the panel cannot take it for a success."""
    return {
        "status": "error",
        "error": res.get("message") or "The notebook engine returned no usable answer.",
        **empty,
        **res,
    }


def _free_output_path(requested: str, root: Path) -> Path:
    """Return an output path that does not exist yet: a click in the panel never replaces a file."""
    try:
        return validate_workspace_output_path(requested, workspace_dir=root, create_parents=False)
    except OutputFileExistsError as exc:
        taken = exc.path
    numbered = (taken.with_stem(f"{taken.stem}-{index}") for index in count(2))
    return next(path for path in numbered if not path.exists())


def _is_unscoped_sidecar_cwd(bound_ws: str | None = None) -> bool:
    """Return True when launched inside `SIDECAR_DIR` or a non-project dir with no workspace configured."""
    if (
        bound_ws is not None
        or os.environ.get("AGY_WORKSPACE_DIR", "").strip()
        or os.environ.get("VSCODE_WORKSPACE_FOLDER", "").strip()
    ):
        return False
    cwd = Path.cwd().resolve()
    if cwd == SIDECAR_DIR:
        return True
    try:
        _require_project_root(cwd)
    except ValueError:
        return True
    return False


async def api_get_status(
    workspace_dir: str | None = None,
    engine: str = "auto",
) -> dict[str, Any]:
    """Handle `GET /api/status`."""
    if workspace_dir is None and _is_unscoped_sidecar_cwd(None):
        cfg = PluginConfig()
        project_id = validate_gcp_project_id(cfg.gcp_project_id)
        has_adc_token = (
            cfg.has_notebook_v1_token()
            if (project_id or cfg.notebook_api_access_token)
            else False
        )
        has_gcloud_token = False
        try:
            has_gcloud_token = bool(cfg.get_gcloud_token())
        except RuntimeError:
            has_gcloud_token = False

        consumer_v1 = GoogleNotebookV1Client(config=cfg)
        enterprise = GcpNotebookEnterpriseClient(config=cfg)
        rpc = NotebookRpcBridge(config=cfg)
        bundle = EngineBundle(
            consumer_v1=consumer_v1,
            enterprise=enterprise,
            rpc=rpc,
            binding=None,
            config=cfg,
            strict_official_only=bool(cfg.strict_official_only),
            binding_error=None,
        )
        selected_engine = (
            "gcp_enterprise_rest"
            if enterprise.project_number
            else ("google_notebook_v1" if consumer_v1.is_ready() else "rpc_bridge")
        )
        if bundle.strict_official_only and selected_engine == "rpc_bridge":
            selected_engine = "strict_official_blocked"
        info: dict[str, Any] = {
            "workspace_dir": None,
            "workspace_name": None,
            "binding_file": None,
            "attached_notebook": None,
            "binding_error": None,
            "google_notebook_v1": {
                "configured": bool(project_id),
                "project_id": project_id,
                "adc_authenticated": has_adc_token,
                "strict_official_only": bool(cfg.strict_official_only),
                "api_endpoint": "https://notebook.googleapis.com/v1",
                "compliance_status": "official_google_api_preview",
            },
            "gcp_enterprise_rest": {
                "configured": bool(cfg.gcp_project_number),
                "project_number": cfg.gcp_project_number,
                "location": cfg.gcp_location,
                "endpoint_location": cfg.gcp_endpoint_location,
                "engine_id": cfg.gcp_engine_id,
                "gcloud_authenticated": has_gcloud_token,
                "compliance_status": "official_google_cloud_api",
            },
        }
        workspace_docs: list[str] = []
    else:
        info = describe_environment(workspace_dir)
        selected_engine, bundle = resolve_engine_for_capability(
            OperationCapability.LIST_NOTEBOOKS,
            engine=engine,
            workspace_dir=workspace_dir,
        )
        workspace_docs = discover_workspace_docs(workspace_dir)

    info["selected_engine"] = selected_engine
    info["routing_mode"] = describe_routing_mode(bundle)
    info["strict_official_only"] = bundle.strict_official_only
    try:
        storage_backend = bundle.rpc.effective_storage_backend
    except ValueError:
        storage_backend = "invalid"
    resolved_storage = bundle.rpc.resolve_storage_path()
    perm_audit = (
        check_storage_permissions(resolved_storage) if resolved_storage is not None else None
    )
    session_info = bundle.rpc.inspect_session(
        allow_keyring_read=(storage_backend == "keyring")
    )
    has_session = bool(
        session_info["present"] and session_info["valid"] and not session_info["expired"]
    )
    info["rpc_bridge"] = {
        "notebooklm_py_installed": bundle.rpc.is_available(),
        "has_saved_session": has_session,
        "session_present": session_info["present"],
        "session_expired": session_info["expired"],
        "expired_cookies": session_info["expired_cookies"],
        "session_expires_at": session_info["expires_at"],
        "profile": bundle.rpc.profile or "default",
        "storage_backend": storage_backend,
        "storage_permissions_ok": bool(perm_audit["ok"]) if perm_audit is not None else None,
        "storage_file_mode": perm_audit["file_mode"] if perm_audit is not None else None,
        "env_auth_json_set": bool(os.environ.get("NOTEBOOKLM_AUTH_JSON")),
        "keyring_installed": is_keyring_installed(),
        "keyring_service": KEYRING_SERVICE_NAME,
        "keyring_username": keyring_username(bundle.rpc.profile),
        "compliance_status": "unofficial_rpc_grey_area",
    }
    info["compliance_notice"] = COMPLIANCE_NOTICE
    info["workspace_docs"] = workspace_docs
    return {"status": "ok", **info}


async def api_list_notebooks(
    engine: str = "auto",
    query: str | None = None,
    page_size: int = 50,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Handle `GET /api/notebooks`."""
    try:
        res = await notebook_list(
            page_size=page_size,
            query=query,
            engine=engine,
            workspace_dir=workspace_dir,
        )
        if "notebooks" not in res:
            return _refusal(res, engine=engine, count=0, notebooks=[])
        notebooks = [normalize_notebook_summary(nb) for nb in res["notebooks"]]
        return {
            "status": "ok",
            "engine": res.get("engine", engine),
            "count": len(notebooks),
            "notebooks": notebooks,
        }
    except Exception as exc:  # noqa: BLE001
        selected_engine, _ = resolve_engine_for_capability(
            OperationCapability.LIST_NOTEBOOKS,
            engine=engine,
            workspace_dir=workspace_dir,
        )
        return {
            "status": "error",
            "engine": selected_engine,
            "count": 0,
            "notebooks": [],
            "error": str(exc),
        }


async def api_get_notebook(
    notebook_id: str | None = None,
    engine: str = "auto",
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Handle `GET /api/notebook?id=<notebook_id>`."""
    if workspace_dir is None and _is_unscoped_sidecar_cwd(None):
        binding = None
        binding_error = None
    else:
        binding, binding_error = load_workspace_binding_safe(workspace_dir)

    if not notebook_id and binding_error:
        return {
            "status": "corrupt_binding",
            "error": binding_error,
            "notebook": None,
            "sources": [],
            "active_source_ids": [],
            "no_active_sources": False,
        }

    target_id = _extract_notebook_id(notebook_id) if notebook_id else (
        binding.notebook_id if binding else None
    )
    if not target_id:
        return {
            "status": "unattached",
            "notebook": None,
            "sources": [],
            "active_source_ids": [],
            "no_active_sources": False,
        }

    matches_binding = bool(binding and _extract_notebook_id(binding.notebook_id) == target_id)
    try:
        raw_nb = await notebook_get(
            notebook_id=target_id,
            engine=engine,
            workspace_dir=workspace_dir,
        )
        normalized_nb = normalize_notebook_summary(raw_nb)
        if not normalized_nb["notebookId"]:
            return _refusal(
                raw_nb,
                notebook_id=target_id,
                notebook=None,
                sources=[],
                active_source_ids=[],
                no_active_sources=False,
            )
        raw_sources = raw_nb.get("sources") or []
        sources = [normalize_source_item(s) for s in raw_sources if isinstance(s, dict)]
        normalized_nb["sources"] = sources

        active_ids: list[str] = list(binding.active_source_ids) if matches_binding and binding else []
        no_active = bool(binding.no_active_sources) if matches_binding and binding else False

        return {
            "status": "ok",
            "engine": raw_nb.get("engine", engine),
            "notebook": normalized_nb,
            "sources": sources,
            "active_source_ids": active_ids,
            "no_active_sources": no_active,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "error",
            "notebook_id": target_id,
            "notebook": None,
            "sources": [],
            "active_source_ids": list(binding.active_source_ids) if matches_binding and binding else [],
            "no_active_sources": bool(binding.no_active_sources) if matches_binding and binding else False,
            "error": str(exc),
        }


def _resolve_sidecar_token() -> str | None:
    """Return the active sidecar authentication token from environment variables, if set."""
    for env_key in (
        "ANTIGRAVITY_SIDECAR_UI_TOKEN",
        "ANTIGRAVITY_SIDECAR_AUTH_TOKEN",
        "ANTIGRAVITY_SIDECAR_WEB_TOKEN",
    ):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            return raw
    return None


def _resolve_allowed_workspace(
    requested_ws: str | None,
    bound_ws: str | None,
    *,
    require_workspace: bool = False,
) -> str | None:
    """Ensure requested `workspace_dir` is a valid project root and cannot escape a bound workspace."""
    if requested_ws and str(requested_ws).strip():
        resolved_req = resolve_workspace_dir(requested_ws)
        _require_project_root(resolved_req)
        if bound_ws:
            resolved_bound = resolve_workspace_dir(bound_ws)
            if not resolved_req.is_relative_to(resolved_bound):
                raise ValueError(
                    "Requested workspace_dir is outside the configured server workspace directory."
                )
        return str(resolved_req)
    if bound_ws:
        return str(resolve_workspace_dir(bound_ws))
    if _is_unscoped_sidecar_cwd(bound_ws):
        if require_workspace:
            raise ValueError(
                "No active workspace folder is open in Antigravity. Open a project folder first."
            )
        return None
    return None


async def api_attach_notebook(
    payload: dict[str, Any],
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Handle `POST /api/attach`."""
    ws = _resolve_allowed_workspace(
        payload.get("workspace_dir"),
        workspace_dir,
        require_workspace=True,
    )
    notebook_id = str(payload.get("notebook_id") or "").strip()
    if not notebook_id:
        raise ValueError("`notebook_id` is required to attach a notebook.")

    title = payload.get("title")
    raw_active = payload.get("active_source_ids")
    active_source_ids = (
        [str(s).strip() for s in raw_active if str(s).strip()]
        if isinstance(raw_active, list)
        else []
    )
    alias = payload.get("alias")
    engine = str(payload.get("engine") or "auto")
    gcp_project_id = validate_gcp_project_id(payload.get("gcp_project_id"))
    gcp_project_number = payload.get("gcp_project_number")
    strict_official_only = payload.get("strict_official_only")

    res = await notebook_attach(
        notebook_id=notebook_id,
        title=title,
        active_source_ids=active_source_ids,
        alias=alias,
        engine=engine,
        gcp_project_id=gcp_project_id,
        gcp_project_number=gcp_project_number,
        strict_official_only=bool(strict_official_only) if strict_official_only is not None else None,
        workspace_dir=ws,
    )
    if (
        res.get("status") == "attached"
        and payload.get("no_active_sources") is True
        and not active_source_ids
    ):
        binding = load_workspace_binding(ws)
        if binding is not None:
            binding.no_active_sources = True
            save_workspace_binding(binding, ws)
            res["binding"] = binding.model_dump(exclude_none=True)
    return res


async def api_detach_notebook(
    payload: dict[str, Any],
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Handle `POST /api/detach` to remove `.agents/notebook.json` from the active workspace."""
    ws = _resolve_allowed_workspace(
        payload.get("workspace_dir"),
        workspace_dir,
        require_workspace=True,
    )
    _, inherited_before, main_wt = resolve_effective_binding_path(ws)
    removed = clear_workspace_binding(ws)
    return {
        "status": "detached",
        "removed": removed,
        "binding_file": str(get_binding_path(ws)),
        "inherited_from_main_worktree": bool(not removed and inherited_before),
        "git_main_worktree": str(main_wt) if main_wt else None,
    }


async def api_toggle_sources(
    payload: dict[str, Any],
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Handle `POST /api/sources/toggle`.

    Supports either:
    - Explicit list replacement: `{"active_source_ids": ["s1", "s2"], "no_active_sources": false}`
    - Single source check/uncheck: `{"source_id": "s1", "enabled": false, "all_source_ids": ["s1", "s2"]}`
    """
    ws = _resolve_allowed_workspace(
        payload.get("workspace_dir"),
        workspace_dir,
        require_workspace=True,
    )
    if payload.get("notebook_id"):
        binding, _ = load_workspace_binding_safe(ws)
    else:
        binding = load_workspace_binding(ws)
    notebook_id = str(payload.get("notebook_id") or (binding.notebook_id if binding else "")).strip()
    if not notebook_id:
        raise ValueError("No active notebook is attached to `.agents/notebook.json`.")

    clean_nb_id = _extract_notebook_id(notebook_id)
    if binding is None or _extract_notebook_id(binding.notebook_id) != clean_nb_id:
        binding = updated_binding(
            binding,
            notebook_id=clean_nb_id,
            title=payload.get("title") or (binding.title if binding else None),
            active_source_ids=[],
            no_active_sources=None,
        )

    no_active_sources: bool | None = None
    if "active_source_ids" in payload and isinstance(payload["active_source_ids"], list):
        updated_ids = [
            str(sid).strip() for sid in payload["active_source_ids"] if str(sid).strip()
        ]
        if not updated_ids and bool(payload.get("no_active_sources", False)):
            no_active_sources = True
    elif "source_id" in payload:
        target_sid = str(payload["source_id"]).strip()
        enabled = payload.get("enabled")
        all_ids = [
            str(sid).strip()
            for sid in (payload.get("all_source_ids") or [])
            if str(sid).strip()
        ]
        if binding.no_active_sources:
            current: list[str] = []
        else:
            current = list(binding.active_source_ids)
            # In `.agents/notebook.json`, `active_source_ids=[]` with `no_active_sources` unset
            # means "all sources active". Expand against `all_source_ids` when unchecking one.
            if not current and all_ids and enabled is False:
                current = list(all_ids)

        if enabled is True:
            if target_sid and target_sid not in current:
                current.append(target_sid)
        elif enabled is False:
            current = [sid for sid in current if sid != target_sid]
        else:
            if target_sid in current:
                current = [sid for sid in current if sid != target_sid]
            elif target_sid:
                current.append(target_sid)

        if all_ids and not current:
            updated_ids = []
            no_active_sources = True
        elif all_ids and set(current) >= set(all_ids):
            updated_ids = []
            no_active_sources = None
        else:
            updated_ids = current
            no_active_sources = True if not current else None
    else:
        raise ValueError("Provide either `active_source_ids` or `source_id` in request body.")

    binding.active_source_ids = updated_ids
    binding.no_active_sources = no_active_sources
    saved_path = save_workspace_binding(binding, ws)
    return {
        "status": "updated",
        "binding_file": str(saved_path),
        "active_source_ids": binding.active_source_ids,
        "no_active_sources": bool(binding.no_active_sources),
        "binding": binding.model_dump(exclude_none=True),
    }


async def api_sync_workspace_docs(
    payload: dict[str, Any],
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Handle `POST /api/sync` to upload workspace documentation files to the active notebook."""
    ws = _resolve_allowed_workspace(
        payload.get("workspace_dir"),
        workspace_dir,
        require_workspace=True,
    )
    root = resolve_workspace_dir(ws)
    raw_files = payload.get("file_paths")
    if raw_files is None:
        rel_or_abs = discover_workspace_docs(root)
    else:
        # An explicit empty selection means "nothing", not "every document found".
        rel_or_abs = [str(f).strip() for f in raw_files if str(f).strip()]

    if not rel_or_abs:
        raise ValueError("No workspace documentation files selected to synchronize.")

    resolved_paths: list[str] = []
    for fpath in rel_or_abs:
        validated = validate_workspace_file_path(fpath, workspace_dir=root)
        resolved_paths.append(str(validated))

    sync_kwargs: dict[str, Any] = {
        "file_paths": resolved_paths,
        "notebook_id": payload.get("notebook_id"),
        "wait": bool(payload.get("wait", False)),
        "engine": str(payload.get("engine") or "auto"),
        "workspace_dir": str(root),
    }
    if bool(payload.get("force", False)):
        sync_kwargs["force"] = True
    res = await notebook_sync_files(**sync_kwargs)
    if "uploaded" not in res:
        return _refusal(res)
    return {
        "status": "synced",
        **res,
    }


async def api_create_notebook(
    payload: dict[str, Any],
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Handle `POST /api/create` to create and attach a new notebook from the Sidecar UI."""
    attach_to_ws = bool(payload.get("attach_to_workspace", True))
    ws = _resolve_allowed_workspace(
        payload.get("workspace_dir"),
        workspace_dir,
        require_workspace=attach_to_ws,
    )
    title = str(payload.get("title") or "").strip()
    if not title:
        raise ValueError("`title` is required to create a notebook.")

    created = await notebook_create(
        title=title,
        attach_to_workspace=attach_to_ws,
        alias=payload.get("alias"),
        emoji=payload.get("emoji"),
        engine=str(payload.get("engine") or "auto"),
        workspace_dir=ws,
    )
    notebook = normalize_notebook_summary(created)
    if not notebook["notebookId"]:
        return _refusal(created)
    return {
        "status": "created",
        "notebook": notebook,
    }


async def api_login_notebook(payload: dict[str, Any]) -> dict[str, Any]:
    """Handle `POST /api/login` to connect Official API v1 (ADC), `gcloud`, or browser session."""
    raw_cookies = payload.get("browser_cookies")
    browser_cookies = str(raw_cookies).strip() if raw_cookies is not None else "auto"
    raw_proj = payload.get("project_id")
    project_id = validate_gcp_project_id(str(raw_proj)) if raw_proj is not None else None
    return await notebook_login(
        browser_cookies=browser_cookies,
        account=payload.get("account"),
        gcloud=bool(payload.get("gcloud", False)),
        official_api=bool(payload.get("official_api", False)),
        project_id=project_id,
        no_launch_browser=bool(payload.get("no_launch_browser", False)),
        open_system_browser=bool(payload.get("open_system_browser", False)),
        browser=str(payload.get("browser") or browser_cookies or "auto"),
        timeout=int(payload.get("timeout") or 300),
        fresh=bool(payload.get("fresh", False)),
    )


async def api_list_artifacts(
    notebook_id: str | None = None,
    artifact_type: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Handle `GET /api/artifacts`."""
    if workspace_dir is None and _is_unscoped_sidecar_cwd(None):
        binding = None
        binding_error = None
    else:
        binding, binding_error = load_workspace_binding_safe(workspace_dir)

    if not notebook_id and binding_error:
        return {
            "status": "corrupt_binding",
            "error": binding_error,
            "notebook_id": None,
            "count": 0,
            "artifacts": [],
        }

    target_id = (
        _extract_notebook_id(notebook_id)
        if notebook_id and str(notebook_id).strip()
        else (binding.notebook_id if binding else None)
    )

    normalized_type: str | None = None
    if artifact_type is not None and str(artifact_type).strip():
        normalized_type = _normalize_artifact_kind(str(artifact_type))
        if normalized_type not in DOWNLOADABLE_ARTIFACT_KINDS:
            raise ValueError(
                f"Unsupported artifact_type '{artifact_type}'. Expected one of: "
                f"{sorted(DOWNLOADABLE_ARTIFACT_KINDS)}."
            )

    if not target_id:
        return {
            "status": "unattached",
            "notebook_id": None,
            "count": 0,
            "artifacts": [],
        }

    try:
        res = await notebook_artifacts(
            action="list",
            artifact_type=normalized_type,
            notebook_id=target_id,
            workspace_dir=workspace_dir,
        )
        if "artifacts" not in res:
            return _refusal(res, notebook_id=target_id, count=0, artifacts=[])
        raw_items = res["artifacts"] or []
        items = [normalize_artifact_item(item) for item in raw_items if isinstance(item, dict)]
        return {
            "status": "ok",
            "engine": res.get("engine", "rpc_bridge"),
            "notebook_id": target_id,
            "count": len(items),
            "artifacts": items,
        }
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "error",
            "notebook_id": target_id,
            "count": 0,
            "artifacts": [],
            "error": str(exc),
        }


async def api_download_artifact(
    payload: dict[str, Any],
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Handle `POST /api/artifacts/download` inside the workspace, without replacing any file."""
    ws = _resolve_allowed_workspace(
        payload.get("workspace_dir"),
        workspace_dir,
        require_workspace=True,
    )
    root = resolve_workspace_dir(ws)

    raw_type = payload.get("artifact_type")
    if not raw_type or not str(raw_type).strip():
        raise ValueError("`artifact_type` is required to download an artifact.")
    kind = _normalize_artifact_kind(str(raw_type))
    if kind not in DOWNLOADABLE_ARTIFACT_KINDS:
        raise ValueError(
            f"Unsupported artifact_type '{raw_type}'. Expected one of: "
            f"{sorted(DOWNLOADABLE_ARTIFACT_KINDS)}."
        )

    raw_output_path = payload.get("output_path")
    if not raw_output_path or not str(raw_output_path).strip():
        raise ValueError("`output_path` is required to download an artifact.")
    validated_output = _free_output_path(str(raw_output_path), root)

    raw_aid = payload.get("artifact_id")
    clean_aid = (
        extract_and_validate_resource_id(str(raw_aid), "artifact_id")
        if raw_aid is not None and str(raw_aid).strip()
        else None
    )

    raw_nb_id = payload.get("notebook_id")
    clean_nb_id = (
        _extract_notebook_id(str(raw_nb_id))
        if raw_nb_id is not None and str(raw_nb_id).strip()
        else None
    )

    raw_fmt = payload.get("output_format")
    clean_fmt: str | None = None
    if raw_fmt is not None and str(raw_fmt).strip():
        clean_fmt = str(raw_fmt).strip().lower()
        allowed_formats = ARTIFACT_DOWNLOAD_FORMATS.get(kind)
        if allowed_formats is not None and clean_fmt not in allowed_formats:
            raise ValueError(
                f"Unsupported output_format '{raw_fmt}' for '{kind}'. "
                f"Expected one of: {list(allowed_formats)}."
            )

    res = await notebook_artifacts(
        action="download",
        artifact_type=kind,
        artifact_id=clean_aid,
        output_path=str(validated_output),
        output_format=clean_fmt,
        notebook_id=clean_nb_id,
        workspace_dir=str(root),
    )
    if res.get("status") != "downloaded":
        return _refusal(res)

    output_path_str = str(res.get("outputPath") or validated_output)
    try:
        rel_output = Path(output_path_str).resolve(strict=False).relative_to(root).as_posix()
    except ValueError:
        rel_output = validated_output.relative_to(root).as_posix()

    return {
        **res,
        "relativeOutputPath": rel_output,
    }


def _inject_sidecar_query_params(html: str, token: str | None, conversation_id: str | None) -> str:
    """Append `token` and `conversationId` query parameters to local `/...` links in HTML."""
    if not token:
        return html

    extra = f"token={quote(token)}"
    if conversation_id:
        extra += f"&conversationId={quote(conversation_id)}"

    def _repl(match: re.Match[str]) -> str:
        attr, quote_char, url = match.group(1), match.group(2), match.group(3)
        if url.startswith("//"):
            return match.group(0)
        parts = url.split("#", 1)
        base = parts[0]
        frag = f"#{parts[1]}" if len(parts) > 1 else ""
        sep = "&" if "?" in base else "?"
        return f"{attr}={quote_char}{base}{sep}{extra}{frag}{quote_char}"

    return re.sub(r"\b(href|src)=([\"'])(/[^\"'\s>]*)\2", _repl, html)


def _load_preload_js() -> str:
    """Return the Antigravity sidecar `preload.js` bridge script or a compatible stub."""
    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    candidates: list[Path] = []
    if app_data:
        candidates.append(Path(app_data) / "lib" / "node_modules" / "sidecar_sdk" / "preload.js")
    node_path = os.environ.get("NODE_PATH", "").strip()
    if node_path:
        for entry in node_path.split(os.pathsep):
            if entry.strip():
                candidates.append(Path(entry.strip()) / "sidecar_sdk" / "preload.js")
    candidates.append(
        Path.home() / ".gemini" / "antigravity" / "lib" / "node_modules" / "sidecar_sdk" / "preload.js"
    )
    for candidate in candidates:
        if candidate.is_file():
            try:
                return candidate.read_text(encoding="utf-8")
            except OSError:
                pass
    return "// Preload bridge\nwindow.__sidecarReady = true;\n"


def _first_param(params: dict[str, list[str]], *keys: str) -> str | None:
    """Return the first query parameter value for the given keys, or None."""
    for key in keys:
        values = params.get(key)
        if values:
            return values[0]
    return None


class SidecarRequestHandler(SimpleHTTPRequestHandler):
    """Serves `ui.html`, static assets, and `/api/*` JSON endpoints for the Aux Pane sidecar."""

    workspace_dir: str | None = None
    auth_token: str | None = None
    timeout = 30
    MAX_BODY_BYTES: int = 1_048_576

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, directory=str(SIDECAR_DIR), **kwargs)

    def log_message(self, format: str, *args: Any) -> None:
        if os.environ.get("SIDECAR_QUIET") == "1":
            return
        super().log_message(format, *args)

    def _is_allowed_origin(self) -> tuple[bool, str | None]:
        """Validate `Origin` header to block cross-origin CSRF/CORS requests from external sites."""
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True, None
        try:
            parsed = urlparse(origin)
        except ValueError:
            return False, None
        if parsed.scheme in ("http", "https") and parsed.hostname in (
            "127.0.0.1",
            "localhost",
            "::1",
        ):
            return True, origin
        if origin.startswith(("vscode-webview://", "sidecar://")):
            return True, origin
        return False, None

    def _check_api_security(self, params: dict[str, list[str]]) -> bool:
        """Enforce loopback Origin validation and constant-time `X-Sidecar-Token` verification."""
        allowed, _ = self._is_allowed_origin()
        if not allowed:
            self._send_json(
                {"status": "error", "error": "Forbidden cross-origin request."},
                status=HTTPStatus.FORBIDDEN,
            )
            return False

        expected_token = self.auth_token or _resolve_sidecar_token()
        if expected_token:
            provided_token = (
                (self.headers.get("X-Sidecar-Token") or "").strip()
                or (params.get("token") or [""])[0].strip()
            )
            if not provided_token or not hmac.compare_digest(provided_token, expected_token):
                self._send_json(
                    {
                        "status": "error",
                        "error": "Unauthorized: missing or invalid sidecar token.",
                    },
                    status=HTTPStatus.UNAUTHORIZED,
                )
                return False
        return True

    def end_headers(self) -> None:
        allowed, origin = self._is_allowed_origin()
        if allowed and origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Sidecar-Token")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'",
        )
        super().end_headers()

    def do_OPTIONS(self) -> None:
        allowed, _ = self._is_allowed_origin()
        if not allowed:
            self._send_json(
                {"status": "error", "error": "Forbidden cross-origin request."},
                status=HTTPStatus.FORBIDDEN,
            )
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self.end_headers()

    def _send_bytes(
        self,
        body: bytes,
        content_type: str = "text/html; charset=utf-8",
        status: int = HTTPStatus.OK,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, payload: dict[str, Any], status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(body, content_type="application/json; charset=utf-8", status=status)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0") or "0"
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header.") from exc
        if length <= 0:
            return {}
        if length > self.MAX_BODY_BYTES:
            raise ValueError(
                f"Request body too large ({length} bytes; maximum is {self.MAX_BODY_BYTES} bytes)."
            )
        raw = self.rfile.read(length).decode("utf-8")
        if not raw.strip():
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise TypeError("Expected a JSON object in request body.")
        return data

    def _effective_workspace_dir(self, query_params: dict[str, list[str]]) -> str | None:
        req_ws = _first_param(query_params, "workspace_dir")
        return _resolve_allowed_workspace(req_ws, self.workspace_dir)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path
        params = parse_qs(parsed.query)
        engine = (params.get("engine") or ["auto"])[0]

        if route == "/preload.js":
            self._send_bytes(
                _load_preload_js().encode("utf-8"),
                content_type="application/javascript; charset=utf-8",
            )
            return

        if route == "/shell.css":
            self._send_bytes(
                b"/* Sidecar shell styles */\n",
                content_type="text/css; charset=utf-8",
            )
            return

        if route in ("/", "", "/ui.html"):
            ui_path = SIDECAR_DIR / "ui.html"
            html = ui_path.read_text(encoding="utf-8")
            token = (
                _first_param(params, "token")
                or (self.headers.get("X-Sidecar-Token") or "").strip()
                or None
            )
            conv_id = (
                _first_param(params, "conversationId", "conversation_id")
                or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
            )
            html = _inject_sidecar_query_params(html, token, conv_id)
            self._send_bytes(html.encode("utf-8"), content_type="text/html; charset=utf-8")
            return

        if route.startswith("/api/"):
            if not self._check_api_security(params):
                return
            try:
                ws = self._effective_workspace_dir(params)
            except ValueError as exc:
                self._send_json(
                    {"status": "error", "error": str(exc)},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return

            if route == "/api/status":
                data = asyncio.run(api_get_status(workspace_dir=ws, engine=engine))
                self._send_json(data)
                return

            if route == "/api/notebooks":
                query = _first_param(params, "query")
                raw_page_size = _first_param(params, "page_size") or "50"
                try:
                    page_size = int(raw_page_size)
                except ValueError:
                    self._send_json(
                        {"status": "error", "error": f"Invalid page_size: {raw_page_size!r}"},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                if page_size < 1 or page_size > 200:
                    self._send_json(
                        {"status": "error", "error": "page_size must be between 1 and 200."},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                data = asyncio.run(
                    api_list_notebooks(
                        engine=engine,
                        query=query,
                        page_size=page_size,
                        workspace_dir=ws,
                    )
                )
                self._send_json(data)
                return

            if route == "/api/notebook":
                notebook_id = _first_param(params, "id", "notebook_id")
                data = asyncio.run(
                    api_get_notebook(
                        notebook_id=notebook_id,
                        engine=engine,
                        workspace_dir=ws,
                    )
                )
                self._send_json(data)
                return

            if route == "/api/artifacts":
                notebook_id = _first_param(params, "id", "notebook_id")
                artifact_type = _first_param(params, "artifact_type", "type")
                try:
                    data = asyncio.run(
                        api_list_artifacts(
                            notebook_id=notebook_id,
                            artifact_type=artifact_type,
                            workspace_dir=ws,
                        )
                    )
                except ValueError as exc:
                    self._send_json(
                        {"status": "error", "error": str(exc)},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                self._send_json(data)
                return

            self._send_json(
                {"status": "error", "error": f"Unknown API endpoint: {route}"},
                status=HTTPStatus.NOT_FOUND,
            )
            return

        self._send_json(
            {"status": "error", "error": f"Not found: {route}"},
            status=HTTPStatus.NOT_FOUND,
        )

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path
        params = parse_qs(parsed.query)

        if not self._check_api_security(params):
            return

        try:
            ws = self._effective_workspace_dir(params)
            payload = self._read_json_body()
        except Exception as exc:  # noqa: BLE001
            self._send_json(
                {"status": "error", "error": f"Invalid request: {exc}"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        try:
            if route == "/api/attach":
                data = asyncio.run(api_attach_notebook(payload, workspace_dir=ws))
                self._send_json(data)
                return

            if route == "/api/detach":
                data = asyncio.run(api_detach_notebook(payload, workspace_dir=ws))
                self._send_json(data)
                return

            if route == "/api/sources/toggle":
                data = asyncio.run(api_toggle_sources(payload, workspace_dir=ws))
                self._send_json(data)
                return

            if route == "/api/sync":
                data = asyncio.run(api_sync_workspace_docs(payload, workspace_dir=ws))
                self._send_json(data)
                return

            if route == "/api/create":
                data = asyncio.run(api_create_notebook(payload, workspace_dir=ws))
                self._send_json(data)
                return

            if route == "/api/login":
                data = asyncio.run(api_login_notebook(payload))
                self._send_json(data)
                return

            if route == "/api/artifacts/download":
                data = asyncio.run(api_download_artifact(payload, workspace_dir=ws))
                self._send_json(data)
                return

            self._send_json(
                {"status": "error", "error": f"Unknown API endpoint: {route}"},
                status=HTTPStatus.NOT_FOUND,
            )
        except (ValueError, FileNotFoundError) as exc:
            self._send_json(
                {"status": "error", "error": str(exc)},
                status=HTTPStatus.BAD_REQUEST,
            )
        except Exception as exc:  # noqa: BLE001
            self._send_json(
                {"status": "error", "error": str(exc)},
                status=HTTPStatus.INTERNAL_SERVER_ERROR,
            )


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    workspace_dir: str | None = None,
    auth_token: str | None = None,
) -> ThreadingHTTPServer:
    """Create a configured `ThreadingHTTPServer` instance (useful for testing and embedding)."""

    class BoundSidecarServer(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in host else socket.AF_INET

    class BoundSidecarHandler(SidecarRequestHandler):
        pass

    BoundSidecarHandler.workspace_dir = workspace_dir
    BoundSidecarHandler.auth_token = auth_token
    return BoundSidecarServer((host, port), BoundSidecarHandler)


def resolve_sidecar_port(default: int = 8000) -> int:
    """Resolve the HTTP port assigned by Antigravity 2 (`ANTIGRAVITY_SIDECAR_WEB_PORT`) or `PORT`."""
    for env_key in ("ANTIGRAVITY_SIDECAR_WEB_PORT", "PORT"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            try:
                return int(raw)
            except ValueError:
                continue
    return default


def _sidecar_data_dirs() -> list[Path]:
    """Return candidate Antigravity 2 sidecar data directories for `server_info.json`."""
    dirs: list[Path] = []
    exec_dir = os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "").strip()
    if exec_dir:
        dirs.append(Path(exec_dir))
    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    base = Path(app_data) if app_data else (Path.home() / ".gemini" / "antigravity")
    dirs.append(base / "sidecar_data" / "gemini-notebook" / "notebook_context_panel" / "data")
    dirs.append(base / "sidecar_data" / "notebook_context_panel" / "data")
    return dirs


def _write_server_info(
    host: str,
    port: int,
    token: str | None = None,
) -> list[Path]:
    """Write `server_info.json` so Antigravity 2 can discover the active sidecar port and token."""
    effective_token = token or _resolve_sidecar_token()
    payload = json.dumps(
        {
            "host": host,
            "port": port,
            "token": effective_token,
            "pid": os.getpid(),
        },
        indent=2,
    )
    written: list[Path] = []
    for d in _sidecar_data_dirs():
        try:
            d.mkdir(parents=True, exist_ok=True)
            info_path = d / "server_info.json"
            info_path.write_text(payload + "\n", encoding="utf-8")
            os.chmod(info_path, 0o600)
            written.append(info_path)
        except OSError:
            continue
    return written


def main() -> None:
    import signal

    token = _resolve_sidecar_token()
    if not token:
        token = secrets.token_urlsafe(32)
        os.environ["ANTIGRAVITY_SIDECAR_UI_TOKEN"] = token

    port = resolve_sidecar_port(default=8000)
    server = create_server("127.0.0.1", port, auth_token=token)
    actual_port = int(server.server_address[1])
    info_files = _write_server_info("127.0.0.1", actual_port, token=token)

    def _cleanup(*_args: Any) -> None:
        for p in info_files:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        sys.exit(0)

    signal.signal(signal.SIGINT, _cleanup)
    signal.signal(signal.SIGTERM, _cleanup)

    print(
        f"Gemini Notebook by Chryzalide Sidecar UI listening on http://127.0.0.1:{actual_port}/ui.html",
        flush=True,
    )
    try:
        server.serve_forever()
    finally:
        for p in info_files:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


if __name__ == "__main__":
    main()
