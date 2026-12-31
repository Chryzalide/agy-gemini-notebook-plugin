"""Configuration and Workspace Binding Management (.agents/notebook.json)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Iterable
from contextlib import suppress
from fnmatch import fnmatchcase
from itertools import pairwise
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

ALLOWED_GCP_ENDPOINT_LOCATIONS: frozenset[str] = frozenset({"us", "eu", "global"})
_SAFE_LOCATION_RE = re.compile(r"^[a-z0-9-]+$")
_SAFE_RESOURCE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_PROJECT_ID_RE = re.compile(r"^(?:[a-z][a-z0-9-]{4,28}[a-z0-9]|[0-9]{4,24})$")
_GCP_RESOURCE_NAME_RE = re.compile(
    r"^projects/[A-Za-z0-9._-]+/locations/[a-z0-9-]+/notebooks/([A-Za-z0-9._-]+)(?:/sources/([A-Za-z0-9._-]+))?$"
)
_CONSUMER_RESOURCE_NAME_RE = re.compile(
    r"^notebooks/([A-Za-z0-9._-]+)(?:/sources/([A-Za-z0-9._-]+))?$"
)
_ADC_TOKEN_TTL_SECONDS = 3000.0  # 50 minutes (proactively refresh before 1-hour GCP expiry)
_ADC_TOKEN_LOCK = threading.Lock()
_ADC_TOKEN_CACHE: dict[str, Any] = {"token": None, "expires_at": 0.0}
_GCLOUD_TOKEN_TTL_SECONDS = 3000.0  # 50 minutes (proactively refresh before 1-hour GCP expiry)
_GCLOUD_TOKEN_LOCK = threading.Lock()
_GCLOUD_TOKEN_CACHE: dict[str, Any] = {"token": None, "expires_at": 0.0}
_SYNC_LEDGER_VERSION = 1
_SYNC_HASH_CHUNK_BYTES = 1024 * 1024  # 1 MiB streaming SHA-256 read buffer
# Credential stores, refused even when the workspace root itself points inside one of them.
_CREDENTIAL_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".aws",
        ".azure",
        ".gnupg",
        ".kube",
        ".notebooklm",
        ".notebooklm-auth",
        ".password-store",
        ".ssh",
        "notebooklm-auth",
    }
)
_CREDENTIAL_PATH_PAIRS: frozenset[tuple[str, str]] = frozenset(
    {
        (".config", "agy-gemini-notebook"),
        (".config", "gcloud"),
        (".config", "gh"),
        (".docker", "config.json"),
    }
)
_BLOCKED_SYNC_NAMES: frozenset[str] = _CREDENTIAL_DIR_NAMES | {
    ".env",
    ".envrc",
    ".git",
    ".git-credentials",
    ".htpasswd",
    ".my.cnf",
    ".netrc",
    ".npmrc",
    ".pgpass",
    ".pypirc",
    ".vault-token",
    "_netrc",
    "application_default_credentials.json",
    "cookies.json",
    "cookies.txt",
    "credentials.db",
    "credentials.json",
    "secrets.json",
    "secrets.toml",
    "secrets.yaml",
    "secrets.yml",
    "server_info.json",
    "storage_state.json",
    "token.json",
    "token.pickle",
}
_BLOCKED_SYNC_PATTERNS: tuple[str, ...] = (
    "*.cookies.json",
    "*.env",
    "*.jks",
    "*.kdbx",
    "*.key",
    "*.keystore",
    "*.p12",
    "*.pem",
    "*.pfx",
    "*.ppk",
    "*.tfstate",
    "*.tfstate.*",
    "*.tfvars",
    "*.tfvars.json",
    "*_dsa",
    "*_ecdsa",
    "*_ecdsa_sk",
    "*_ed25519",
    "*_ed25519_sk",
    "*_rsa",
    ".env-*",
    ".env.*",
    ".env_*",
    "client_secret*.json",
    "service-account*.json",
    "service_account*.json",
)
_KEY_SCAN_BYTES = 64 * 1024


def extract_and_validate_resource_id(raw_id: str, field_name: str = "resource_id") -> str:
    """Extract a bare resource ID from GCP Enterprise or Consumer v1 paths and validate characters."""
    cleaned = (raw_id or "").strip()
    if "/" in cleaned:
        m = _GCP_RESOURCE_NAME_RE.match(cleaned) or _CONSUMER_RESOURCE_NAME_RE.match(cleaned)
        if not m:
            raise ValueError(
                f"Invalid {field_name} {raw_id!r}: resource paths must match canonical "
                "'projects/<project>/locations/<loc>/notebooks/<id>' or 'notebooks/<id>'."
            )
        cleaned = m.group(2) or m.group(1)

    if (
        not cleaned
        or ".." in cleaned
        or cleaned == "."
        or not _SAFE_RESOURCE_ID_RE.match(cleaned)
    ):
        raise ValueError(
            f"Invalid {field_name} {raw_id!r}: must contain only alphanumeric characters, dots, underscores, or hyphens."
        )
    return cleaned


def validate_gcp_project_id(value: str | None) -> str | None:
    """Ensure `gcp_project_id` (if set) is a safe Google Cloud project ID or number."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if not _SAFE_PROJECT_ID_RE.match(cleaned):
        raise ValueError(
            f"Invalid gcp_project_id {value!r}: expected a lowercase GCP project ID "
            "(6-30 chars, letters/digits/hyphens) or numeric project number."
        )
    return cleaned


def clear_adc_token_cache() -> None:
    """Clear the cached Application Default Credentials OAuth token."""
    with _ADC_TOKEN_LOCK:
        _ADC_TOKEN_CACHE["token"] = None
        _ADC_TOKEN_CACHE["expires_at"] = 0.0


def clear_gcloud_token_cache() -> None:
    """Clear the cached `gcloud auth print-access-token` OAuth token."""
    with _GCLOUD_TOKEN_LOCK:
        _GCLOUD_TOKEN_CACHE["token"] = None
        _GCLOUD_TOKEN_CACHE["expires_at"] = 0.0


def validate_gcp_endpoint_location(value: str) -> str:
    """Ensure `gcp_endpoint_location` is strictly one of the official Google Cloud multi-regions."""
    cleaned = (value or "").strip().lower()
    if cleaned not in ALLOWED_GCP_ENDPOINT_LOCATIONS:
        raise ValueError(
            f"Invalid gcp_endpoint_location {value!r}. Expected one of: {sorted(ALLOWED_GCP_ENDPOINT_LOCATIONS)}."
        )
    return cleaned


def validate_gcp_location(value: str) -> str:
    """Ensure `gcp_location` contains only lowercase alphanumeric characters and hyphens."""
    cleaned = (value or "").strip().lower()
    if not cleaned or not _SAFE_LOCATION_RE.match(cleaned):
        raise ValueError(
            f"Invalid gcp_location {value!r}. Expected a valid region identifier (e.g. 'global', 'us', 'eu')."
        )
    return cleaned


def validate_gcp_project_number(value: str | None) -> str | None:
    """Ensure `gcp_project_number` (if set) is a safe Google Cloud project number or ID."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if cleaned in (".", "..") or not _SAFE_RESOURCE_ID_RE.match(cleaned):
        raise ValueError(f"Invalid gcp_project_number {value!r}.")
    return cleaned


def _is_sensitive_name(name: str) -> bool:
    """Return True when a file or folder name usually holds credentials."""
    lowered = name.lower()
    return lowered in _BLOCKED_SYNC_NAMES or any(
        fnmatchcase(lowered, pattern) for pattern in _BLOCKED_SYNC_PATTERNS
    )


def _is_in_credential_store(path: Path) -> bool:
    """Return True when any segment of an absolute path belongs to a known credential store."""
    parts = [part.lower() for part in path.parts]
    return any(part in _CREDENTIAL_DIR_NAMES for part in parts) or any(
        pair in _CREDENTIAL_PATH_PAIRS for pair in pairwise(parts)
    )


def _holds_private_key(path: Path) -> bool:
    """Spot key files by content, since Google names service account keys `<project>-<hash>.json`.

    Only JSON files and files that start with a PEM block count: documentation may quote a key header.
    """
    with path.open("rb") as handle:
        head = handle.read(_KEY_SCAN_BYTES)
    is_key_container = path.suffix.lower() == ".json" or head.startswith(b"-----BEGIN ")
    return is_key_container and b"PRIVATE KEY-----" in head


def _require_project_root(ws_root: Path) -> None:
    """Refuse `/`, the home directory and its parents, where containment would protect nothing."""
    try:
        home: Path | None = Path.home().resolve()
    except RuntimeError:  # No home directory at all, e.g. a container running with an arbitrary UID.
        home = None
    if ws_root == Path(ws_root.anchor) or (home is not None and home.is_relative_to(ws_root)):
        raise ValueError(
            f"Refusing to use {ws_root} as the workspace for local files: it is not a project folder. "
            "Pass the absolute path of the project root as `workspace_dir` "
            "(CLI: `-w <dir>` before the command)."
        )


def validate_workspace_file_path(
    file_path: str | Path,
    workspace_dir: str | Path | None = None,
) -> Path:
    """Resolve `file_path`, refusing files outside the workspace and known credential files.

    Without `workspace_dir`, the workspace found by `resolve_workspace_dir()` applies. A relative path
    is then looked up from the current directory first, like in a shell, then from the workspace root.
    """
    ws_root = resolve_workspace_dir(workspace_dir)
    _require_project_root(ws_root)

    raw_path = Path(file_path).expanduser()
    candidates = [(ws_root / raw_path).resolve()]
    if workspace_dir is None:
        candidates.insert(0, (Path.cwd() / raw_path).resolve())
    resolved = next(
        (path for path in candidates if path.is_relative_to(ws_root) and path.is_file()),
        candidates[-1],
    )

    if not resolved.is_relative_to(ws_root):
        raise ValueError(
            f"File path {str(file_path)!r} resolves outside the active workspace directory ({ws_root}). "
            "If it belongs to the user's project, pass that project's root as `workspace_dir` "
            "(CLI: `-w <dir>` before the command)."
        )

    sensitive = next((p for p in resolved.relative_to(ws_root).parts if _is_sensitive_name(p)), None)
    if sensitive is None and _is_in_credential_store(resolved):
        sensitive = resolved.name
    if sensitive is not None:
        raise ValueError(
            f"Uploading sensitive credential or configuration file {sensitive!r} is not permitted."
        )

    if not resolved.is_file():
        raise FileNotFoundError(f"File not found: {resolved}")
    if _holds_private_key(resolved):
        raise ValueError(
            f"Uploading {resolved.name!r} is not permitted: it contains a private key."
        )
    return resolved


class OutputFileExistsError(FileExistsError):
    """Raised when an output file already exists and replacing it was not confirmed."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"{path} already exists. Confirm its replacement or choose another output path.")
        self.path = path


class NotebookNotFoundError(RuntimeError):
    """Raised when a target notebook does not exist or has been deleted remotely."""

    def __init__(
        self,
        message: str,
        *,
        notebook_id: str | None = None,
        engine: str = "rpc_bridge",
    ) -> None:
        super().__init__(message)
        self.notebook_id = notebook_id
        self.engine = engine


class CorruptWorkspaceBindingError(ValueError):
    """Raised when `.agents/notebook.json` exists on disk but contains invalid JSON or schema."""

    def __init__(self, path: Path, cause: Exception | str) -> None:
        detail = str(cause).strip() or type(cause).__name__
        super().__init__(
            f"Corrupt workspace binding file at {path}: {detail}. "
            "Re-run `notebook_attach` (CLI: `agy-gemini-notebook attach <notebook_id>` "
            "or select a notebook in the Sidecar panel) to repair it, or fix/remove the file."
        )
        self.path = path
        self.cause = cause


_WORKSPACE_URI_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://")
_WINDOWS_DRIVE_PREFIX_RE = re.compile(r"^/[A-Za-z]:(?:/|$)")


def workspace_path_from_uri(raw: str | Path) -> Path:
    """Resolve a workspace directory from a local path, `file://` URI, or `vscode-remote://` URI."""
    if isinstance(raw, Path):
        return raw.expanduser().resolve()

    raw_str = str(raw).strip()
    if not raw_str:
        raise ValueError("Workspace directory must not be empty.")

    scheme_match = _WORKSPACE_URI_SCHEME_RE.match(raw_str)
    if scheme_match and len(scheme_match.group(1)) >= 2:
        scheme = scheme_match.group(1).lower()
        parsed = urlparse(raw_str)
        if scheme == "file":
            if parsed.netloc not in ("", "localhost"):
                raise ValueError(
                    f"Unsupported non-local file URI host {parsed.netloc!r} in workspace_dir."
                )
            decoded = unquote(parsed.path)
            if not decoded:
                raise ValueError(f"Invalid empty path in file URI {raw_str!r}.")
            if _WINDOWS_DRIVE_PREFIX_RE.match(decoded):
                decoded = decoded[1:]
            return Path(decoded).expanduser().resolve()
        if scheme == "vscode-remote":
            decoded = unquote(parsed.path)
            if not decoded:
                raise ValueError(f"Invalid empty path in vscode-remote URI {raw_str!r}.")
            if _WINDOWS_DRIVE_PREFIX_RE.match(decoded):
                decoded = decoded[1:]
            return Path(decoded).expanduser().resolve()
        raise ValueError(
            f"Unsupported workspace URI scheme {scheme!r}; expected a local path or 'file://' URI."
        )

    return Path(raw_str).expanduser().resolve()


def validate_workspace_output_path(
    output_path: str | Path,
    workspace_dir: str | Path | None = None,
    *,
    create_parents: bool = True,
    overwrite: bool = False,
) -> Path:
    """Resolve `output_path` inside the workspace, refusing hidden, sensitive and existing files.

    Hidden files and folders are always refused: they hold settings that tools run or trust on their
    own (`.github/workflows`, `.vscode/tasks.json`, `.mcp.json`). Any other existing file raises
    `OutputFileExistsError` unless `overwrite=True`.
    """
    raw_str = str(output_path).strip()
    if not raw_str:
        raise ValueError("Output path must not be empty.")

    ws_root = resolve_workspace_dir(workspace_dir)
    _require_project_root(ws_root)
    raw = Path(raw_str).expanduser()
    candidate = (ws_root / raw) if not raw.is_absolute() else raw
    resolved = candidate.resolve(strict=False)

    if not resolved.is_relative_to(ws_root):
        raise ValueError(
            f"Output path {str(output_path)!r} resolves outside the active workspace directory ({ws_root})."
        )
    if resolved == ws_root or (resolved.exists() and resolved.is_dir()):
        raise ValueError(
            f"Output path {str(output_path)!r} must point to a file inside the workspace, not a directory."
        )

    for part in resolved.relative_to(ws_root).parts:
        if part.startswith(".") or _is_sensitive_name(part):
            raise ValueError(
                f"Writing to protected or sensitive path segment {part!r} is not permitted."
            )
    if resolved.exists() and not overwrite:
        raise OutputFileExistsError(resolved)

    if create_parents:
        resolved.parent.mkdir(parents=True, exist_ok=True)
    return resolved


def _region_unless_default(region: str) -> str | None:
    """Read `global` as unset: up to v1.6.0 every attach wrote it, which hid `GCP_LOCATION`."""
    return None if region == "global" else region


class WorkspaceNotebookBinding(BaseModel):
    """Represents the Gemini Notebook attached to an Antigravity 2 or VS Code workspace."""

    notebook_id: str = Field(..., description="Unique ID of the primary attached Gemini Notebook")
    title: str | None = Field(default=None, description="Human-readable notebook title")
    engine: str = Field(
        default="auto",
        description="Preferred engine: 'auto', 'google_notebook_v1', 'gcp_rest', or 'rpc_bridge'",
    )
    active_source_ids: list[str] = Field(
        default_factory=list,
        description="Optional filter of active source IDs within the notebook (empty = all unless no_active_sources is True)",
    )
    no_active_sources: bool | None = Field(
        default=None,
        description="True when every grounding source is explicitly unchecked (0 active sources), distinct from an unfiltered notebook",
    )
    aliases: dict[str, str] = Field(
        default_factory=dict,
        description="Optional mapping of short alias names to notebook IDs for multi-notebook workspaces",
    )
    gcp_project_id: str | None = Field(
        default=None,
        description="Google Cloud Project ID for official Consumer Gemini Notebook API v1",
    )
    strict_official_only: bool = Field(
        default=False,
        description="Hard-block unofficial Engine 2 RPC fallback; allow only official Google APIs",
    )
    gcp_project_number: str | None = Field(default=None)
    gcp_location: str | None = Field(
        default=None,
        description="Google Cloud location of this workspace (unset = `GCP_LOCATION`, then 'global')",
    )
    gcp_endpoint_location: str | None = Field(
        default=None,
        description="Google Cloud endpoint multi-region (unset = `GCP_ENDPOINT_LOCATION`, then 'global')",
    )
    gcp_engine_id: str | None = Field(
        default=None,
        description="Optional Discovery Engine app/engine ID for Enterprise Grounded Q&A",
    )
    gcp_enable_interact_sources: bool | None = Field(
        default=None,
        description="Opt-in to Enterprise v1alpha `notebooks:interactSources` for notebook-scoped Q&A",
    )

    @field_validator("gcp_project_id")
    @classmethod
    def _check_project_id(cls, v: str | None) -> str | None:
        return validate_gcp_project_id(v)

    @field_validator("notebook_id")
    @classmethod
    def _check_notebook_id(cls, v: str) -> str:
        return extract_and_validate_resource_id(v, "notebook_id")

    @field_validator("active_source_ids")
    @classmethod
    def _check_active_source_ids(cls, v: list[str]) -> list[str]:
        return [extract_and_validate_resource_id(sid, "source_id") for sid in v if str(sid).strip()]

    @field_validator("aliases")
    @classmethod
    def _check_aliases(cls, v: dict[str, str]) -> dict[str, str]:
        cleaned: dict[str, str] = {}
        for k, target in v.items():
            key = extract_and_validate_resource_id(k, "alias")
            cleaned[key] = extract_and_validate_resource_id(target, "alias_notebook_id")
        return cleaned

    @field_validator("gcp_project_number")
    @classmethod
    def _check_project_number(cls, v: str | None) -> str | None:
        return validate_gcp_project_number(v)

    @field_validator("gcp_location")
    @classmethod
    def _check_location(cls, v: str | None) -> str | None:
        return None if v is None else _region_unless_default(validate_gcp_location(v))

    @field_validator("gcp_endpoint_location")
    @classmethod
    def _check_endpoint_location(cls, v: str | None) -> str | None:
        return None if v is None else _region_unless_default(validate_gcp_endpoint_location(v))

    @field_validator("gcp_engine_id")
    @classmethod
    def _check_engine_id(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        return extract_and_validate_resource_id(v, "gcp_engine_id")

    @model_validator(mode="before")
    @classmethod
    def _normalize_legacy_preferred_engine(cls, data: Any) -> Any:
        if isinstance(data, dict) and "preferred_engine" in data:
            normalized = dict(data)
            legacy_engine = normalized.pop("preferred_engine")
            if "engine" not in normalized and legacy_engine is not None:
                normalized["engine"] = legacy_engine
            return normalized
        return data

    @model_validator(mode="after")
    def _normalize_no_active_sources(self) -> WorkspaceNotebookBinding:
        if self.active_source_ids or not self.no_active_sources:
            self.no_active_sources = None
        return self


def updated_binding(
    existing: WorkspaceNotebookBinding | None,
    **changes: Any,
) -> WorkspaceNotebookBinding:
    """Apply `changes` on top of `existing`, so settings the caller does not know about are kept."""
    return WorkspaceNotebookBinding.model_validate(
        {**(existing.model_dump() if existing else {}), **changes}
    )


def _run_gcloud_sync(args: list[str], timeout: int = 10) -> subprocess.CompletedProcess[str]:
    """Run `gcloud`, falling back to `shutil.which` on Windows for `.cmd` launchers."""
    try:
        return subprocess.run(
            ["gcloud", *args],
            capture_output=True,
            text=True,
            check=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        if os.name == "nt":
            which_gcloud = shutil.which("gcloud")
            if which_gcloud:
                return subprocess.run(
                    [which_gcloud, *args],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=timeout,
                )
        raise


class PluginConfig(BaseModel):
    """Global configuration resolved from environment variables and workspace files."""

    gcp_project_id: str | None = Field(
        default_factory=lambda: (
            os.environ.get("NOTEBOOK_API_PROJECT_ID")
            or os.environ.get("GCP_PROJECT_ID")
            or os.environ.get("GOOGLE_CLOUD_PROJECT")
        )
    )
    notebook_api_access_token: str | None = Field(
        default_factory=lambda: os.environ.get("NOTEBOOK_API_ACCESS_TOKEN")
    )
    strict_official_only: bool = Field(
        default_factory=lambda: (
            os.environ.get("NOTEBOOK_STRICT_OFFICIAL_ONLY", "").strip().lower()
            in ("1", "true", "yes", "on")
        )
    )
    gcp_project_number: str | None = Field(
        default_factory=lambda: os.environ.get("GCP_PROJECT_NUMBER")
    )
    gcp_location: str = Field(
        default_factory=lambda: os.environ.get("GCP_LOCATION", "global")
    )
    gcp_endpoint_location: str = Field(
        default_factory=lambda: os.environ.get("GCP_ENDPOINT_LOCATION", "global")
    )
    gcp_access_token: str | None = Field(
        default_factory=lambda: os.environ.get("GCP_ACCESS_TOKEN")
    )
    gcp_engine_id: str | None = Field(
        default_factory=lambda: (
            os.environ.get("GCP_ENGINE_ID") or os.environ.get("GCP_DATA_STORE_ID")
        )
    )
    gcp_enable_interact_sources: bool = Field(
        default_factory=lambda: (
            os.environ.get("GCP_ENABLE_INTERACT_SOURCES", "").strip().lower()
            in ("1", "true", "yes", "on")
        )
    )
    notebooklm_profile: str | None = Field(
        default_factory=lambda: os.environ.get("NOTEBOOKLM_PROFILE")
    )
    notebooklm_storage_path: str | None = Field(
        default_factory=lambda: os.environ.get("NOTEBOOKLM_STORAGE_PATH")
    )
    notebooklm_storage_backend: str | None = Field(
        default_factory=lambda: os.environ.get("NOTEBOOKLM_STORAGE_BACKEND")
    )

    def get_gcloud_token(self, force_refresh: bool = False) -> str:
        """Retrieve a cached OAuth2 Bearer token from env or `gcloud auth print-access-token`."""
        if self.gcp_access_token:
            return self.gcp_access_token.strip()

        now = time.monotonic()
        with _GCLOUD_TOKEN_LOCK:
            cached_tok = _GCLOUD_TOKEN_CACHE.get("token")
            expires_at = float(_GCLOUD_TOKEN_CACHE.get("expires_at") or 0.0)
            if not force_refresh and cached_tok and now < expires_at:
                return str(cached_tok)

        try:
            result = _run_gcloud_sync(["auth", "print-access-token"], timeout=10)
            token = result.stdout.strip()
            if not token:
                raise ValueError("Empty token returned by gcloud.")
        except Exception as exc:
            if force_refresh:
                clear_gcloud_token_cache()
            raise RuntimeError(
                "Unable to obtain Google Cloud access token. "
                "Run `gcloud auth login` or set GCP_ACCESS_TOKEN."
            ) from exc

        with _GCLOUD_TOKEN_LOCK:
            _GCLOUD_TOKEN_CACHE["token"] = token
            _GCLOUD_TOKEN_CACHE["expires_at"] = time.monotonic() + _GCLOUD_TOKEN_TTL_SECONDS
        return token

    def get_notebook_v1_token(self, force_refresh: bool = False) -> str:
        """Retrieve a cached OAuth2 ADC Bearer token for `notebook.googleapis.com/v1`."""
        if self.notebook_api_access_token:
            return self.notebook_api_access_token.strip()

        now = time.monotonic()
        with _ADC_TOKEN_LOCK:
            cached_tok = _ADC_TOKEN_CACHE.get("token")
            expires_at = float(_ADC_TOKEN_CACHE.get("expires_at") or 0.0)
            if not force_refresh and cached_tok and now < expires_at:
                return str(cached_tok)

        try:
            result = _run_gcloud_sync(
                ["auth", "application-default", "print-access-token"],
                timeout=10,
            )
            token = result.stdout.strip()
            if not token:
                raise ValueError("Empty token returned by gcloud ADC.")
        except Exception as exc:
            raise RuntimeError(
                "Unable to obtain Google Cloud Application Default Credentials (ADC) token. "
                "Run `agy-gemini-notebook login --official-api` or set NOTEBOOK_API_ACCESS_TOKEN."
            ) from exc

        with _ADC_TOKEN_LOCK:
            _ADC_TOKEN_CACHE["token"] = token
            _ADC_TOKEN_CACHE["expires_at"] = time.monotonic() + _ADC_TOKEN_TTL_SECONDS
        return token

    def has_notebook_v1_token(self) -> bool:
        """Return True if an ADC or env access token is available for `notebook.googleapis.com/v1`."""
        try:
            return bool(self.get_notebook_v1_token())
        except RuntimeError:
            return False


def resolve_workspace_dir(workspace_dir: str | Path | None = None) -> Path:
    """Resolve the active workspace directory across Antigravity 2, VS Code, or CLI."""
    if workspace_dir:
        return workspace_path_from_uri(workspace_dir)
    env_ws = os.environ.get("AGY_WORKSPACE_DIR") or os.environ.get("VSCODE_WORKSPACE_FOLDER")
    if env_ws:
        return workspace_path_from_uri(env_ws)

    cwd = Path.cwd().resolve()
    home = Path.home().resolve()
    for candidate in (cwd, *cwd.parents):
        if candidate != cwd and candidate in (home, Path(candidate.anchor)):
            break
        if (candidate / ".agents" / "notebook.json").is_file():
            return candidate
        if (candidate / ".git").exists():
            return candidate
    return cwd


def resolve_git_main_worktree_dir(ws_root: str | Path) -> Path | None:
    """Return the main Git worktree root when `ws_root` is a linked Git worktree, else `None`.

    Pure filesystem inspection following `gitrepository-layout(5)` (no `git` subprocess).
    """
    try:
        root = Path(ws_root).expanduser().resolve(strict=False)
        dot_git = root / ".git"
        if not dot_git.is_file() or dot_git.stat().st_size > 8192:
            return None

        raw_gitdir = ""
        for line in dot_git.read_text(encoding="utf-8").splitlines():
            if line.strip().lower().startswith("gitdir:"):
                raw_gitdir = line.partition(":")[2].strip()
                break
        if not raw_gitdir:
            return None

        gitdir_candidate = Path(raw_gitdir)
        gitdir_path = (
            (root / gitdir_candidate) if not gitdir_candidate.is_absolute() else gitdir_candidate
        ).resolve(strict=False)
        if not gitdir_path.is_dir():
            return None

        commondir_file = gitdir_path / "commondir"
        if commondir_file.is_file() and commondir_file.stat().st_size <= 4096:
            commondir_raw = commondir_file.read_text(encoding="utf-8").strip()
            if not commondir_raw:
                return None
            common_candidate = Path(commondir_raw)
            common_git_dir = (
                (gitdir_path / common_candidate)
                if not common_candidate.is_absolute()
                else common_candidate
            ).resolve(strict=False)
        elif gitdir_path.parent.name == "worktrees":
            common_git_dir = gitdir_path.parent.parent.resolve(strict=False)
        else:
            return None

        if not common_git_dir.is_dir() or common_git_dir.name != ".git":
            return None

        main_wt = common_git_dir.parent.resolve(strict=False)
        if main_wt == root or not main_wt.is_dir() or _is_in_credential_store(main_wt):
            return None
        _require_project_root(main_wt)
        return main_wt
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def get_binding_path(workspace_dir: str | Path | None = None) -> Path:
    """Return the path to `.agents/notebook.json` inside the target workspace."""
    base = resolve_workspace_dir(workspace_dir)
    if base == Path(base.anchor):
        raise ValueError(f"Refusing to use filesystem root {str(base)!r} as workspace directory.")
    return base / ".agents" / "notebook.json"


def resolve_effective_binding_path(
    workspace_dir: str | Path | None = None,
) -> tuple[Path, bool, Path | None]:
    """Return `(binding_path, inherited_from_main_worktree, git_main_worktree)`.

    A local `.agents/notebook.json` inside the active worktree always takes precedence.
    When absent and `workspace_dir` is a linked Git worktree, falls back read-only to the
    main worktree's `.agents/notebook.json`.
    """
    base = resolve_workspace_dir(workspace_dir)
    local_path = get_binding_path(base)
    main_wt = resolve_git_main_worktree_dir(base)
    if local_path.is_file():
        return local_path, False, main_wt
    if main_wt is not None:
        inherited_path = main_wt / ".agents" / "notebook.json"
        if inherited_path.is_file():
            return inherited_path, True, main_wt
    return local_path, False, main_wt


def load_workspace_binding(
    workspace_dir: str | Path | None = None,
) -> WorkspaceNotebookBinding | None:
    """Load the attached notebook configuration for the workspace, if present."""
    path, _inherited, _main_wt = resolve_effective_binding_path(workspace_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise TypeError(f"Expected a JSON object, got {type(data).__name__}.")
        return WorkspaceNotebookBinding.model_validate(data)
    except (OSError, json.JSONDecodeError, ValidationError, TypeError, ValueError) as exc:
        raise CorruptWorkspaceBindingError(path, exc) from exc


def load_workspace_binding_safe(
    workspace_dir: str | Path | None = None,
) -> tuple[WorkspaceNotebookBinding | None, str | None]:
    """Load the workspace binding without failing when `.agents/notebook.json` is corrupt."""
    try:
        return load_workspace_binding(workspace_dir), None
    except CorruptWorkspaceBindingError as exc:
        return None, str(exc)


def clear_workspace_binding(workspace_dir: str | Path | None = None) -> bool:
    """Remove `.agents/notebook.json` if present; return True if a file was deleted."""
    path = get_binding_path(workspace_dir)
    if path.is_file():
        path.unlink()
        return True
    return False


def save_workspace_binding(
    binding: WorkspaceNotebookBinding,
    workspace_dir: str | Path | None = None,
) -> Path:
    """Save the attached notebook configuration to `.agents/notebook.json`."""
    path = get_binding_path(workspace_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(binding.model_dump(exclude_none=True), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return path


def compute_file_sha256(path: Path) -> str:
    """Compute the streaming SHA-256 hex digest of a local file."""
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_SYNC_HASH_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def get_sync_ledger_path(workspace_dir: str | Path | None = None) -> Path:
    """Return the path to `.agents/notebook_sync.json` inside the target workspace."""
    base = resolve_workspace_dir(workspace_dir)
    if base == Path(base.anchor):
        raise ValueError(f"Refusing to use filesystem root {str(base)!r} as workspace directory.")
    return base / ".agents" / "notebook_sync.json"


def load_sync_ledger(
    workspace_dir: str | Path | None = None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Load the per-workspace content-fingerprint sync ledger (relative POSIX paths only)."""
    path = get_sync_ledger_path(workspace_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        raw_notebooks = data.get("notebooks")
        if not isinstance(raw_notebooks, dict):
            return {}
        ledger: dict[str, dict[str, dict[str, Any]]] = {}
        for nb_id, entries in raw_notebooks.items():
            if not isinstance(nb_id, str) or not isinstance(entries, dict):
                continue
            cleaned_entries: dict[str, dict[str, Any]] = {}
            for rel_key, meta in entries.items():
                if isinstance(rel_key, str) and isinstance(meta, dict):
                    cleaned_entries[rel_key] = dict(meta)
            ledger[nb_id] = cleaned_entries
        return ledger
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return {}


def save_sync_ledger(
    notebooks_map: dict[str, dict[str, dict[str, Any]]],
    workspace_dir: str | Path | None = None,
) -> Path:
    """Persist the workspace sync ledger with owner-only `0600` permissions."""
    path = get_sync_ledger_path(workspace_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": _SYNC_LEDGER_VERSION,
        "notebooks": notebooks_map,
    }
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    with suppress(OSError):
        os.chmod(path, 0o600)
    return path


def prune_sync_ledger_notebooks(
    notebook_ids: Iterable[str],
    workspace_dir: str | Path | None = None,
) -> None:
    """Remove deleted notebook entries from `.agents/notebook_sync.json` if present."""
    path = get_sync_ledger_path(workspace_dir)
    if not path.is_file():
        return
    ledger = load_sync_ledger(workspace_dir)
    changed = False
    for raw_id in notebook_ids:
        if raw_id in ledger:
            ledger.pop(raw_id, None)
            changed = True
    if changed:
        save_sync_ledger(ledger, workspace_dir)


def prune_sync_ledger_sources(
    notebook_id: str,
    source_ids: Iterable[str],
    workspace_dir: str | Path | None = None,
) -> None:
    """Remove deleted source entries for `notebook_id` from `.agents/notebook_sync.json`."""
    path = get_sync_ledger_path(workspace_dir)
    if not path.is_file():
        return
    ledger = load_sync_ledger(workspace_dir)
    nb_entries = ledger.get(notebook_id)
    if not nb_entries:
        return
    target_sources = {str(sid) for sid in source_ids if str(sid)}
    if not target_sources:
        return
    remaining = {
        rel_key: meta
        for rel_key, meta in nb_entries.items()
        if str(meta.get("source_id") or "") not in target_sources
    }
    if len(remaining) != len(nb_entries):
        if remaining:
            ledger[notebook_id] = remaining
        else:
            ledger.pop(notebook_id, None)
        save_sync_ledger(ledger, workspace_dir)


def describe_environment(workspace_dir: str | Path | None = None) -> dict[str, Any]:
    """Return diagnostic status of engines and current workspace notebook binding."""
    cfg = PluginConfig()
    resolved_ws = resolve_workspace_dir(workspace_dir)
    eff_binding_path, binding_inherited, main_wt = resolve_effective_binding_path(resolved_ws)
    binding, binding_error = load_workspace_binding_safe(resolved_ws)

    raw_project_id = cfg.gcp_project_id or (binding.gcp_project_id if binding else None)
    project_id = validate_gcp_project_id(raw_project_id)
    strict_official = bool(cfg.strict_official_only or (binding.strict_official_only if binding else False))
    has_adc_token = cfg.has_notebook_v1_token() if (project_id or cfg.notebook_api_access_token) else False

    has_gcloud_token = False
    try:
        has_gcloud_token = bool(cfg.get_gcloud_token())
    except RuntimeError:
        has_gcloud_token = False

    project_num = cfg.gcp_project_number or (binding.gcp_project_number if binding else None)
    engine_id = cfg.gcp_engine_id or (binding.gcp_engine_id if binding else None)

    return {
        "workspace_dir": str(resolved_ws),
        "workspace_name": resolved_ws.name or str(resolved_ws),
        "binding_file": str(eff_binding_path),
        "binding_inherited_from_worktree": binding_inherited,
        "git_main_worktree": str(main_wt) if main_wt is not None else None,
        "attached_notebook": binding.model_dump(exclude_none=True) if binding else None,
        "binding_error": binding_error,
        "google_notebook_v1": {
            "configured": bool(project_id),
            "project_id": project_id,
            "adc_authenticated": has_adc_token,
            "strict_official_only": strict_official,
            "api_endpoint": "https://notebook.googleapis.com/v1",
            "compliance_status": "official_google_api_preview",
        },
        "gcp_enterprise_rest": {
            "configured": bool(project_num),
            "project_number": project_num,
            "location": binding.gcp_location if binding and binding.gcp_location else cfg.gcp_location,
            "endpoint_location": (
                binding.gcp_endpoint_location
                if binding and binding.gcp_endpoint_location
                else cfg.gcp_endpoint_location
            ),
            "engine_id": engine_id,
            "gcloud_authenticated": has_gcloud_token,
            "compliance_status": "official_google_cloud_api",
        },
    }
