"""RPC Bridge Engine for Conversational Q&A, Deep Research, Studio Artifacts & Consumer Accounts.

Why this engine exists alongside `gcp_enterprise_rest.py`:
- The official Google Cloud Discovery Engine `v1alpha/projects.locations.notebooks` REST API
  handles Notebook CRUD, sharing, source ingestion (`batchCreate`, `uploadFile`), and
  `audioOverviews`, but does NOT yet expose a `:query` or `:converse` endpoint on notebooks,
  nor does it expose Web/Drive Deep Research (`research.start`), passage search (`sources.search`),
  or full source text extraction (`sources.get_fulltext`).
- Furthermore, personal Google accounts (`notebooklm.google.com`) do not have a GCP project.
- This bridge wraps `notebooklm-py` so that every notebook operation—CRUD, file upload,
  source ingestion, grounded Q&A, passage search, Fast/Deep Research, Studio artifacts,
  and persistent notes—works seamlessly across both consumer and enterprise environments.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import webbrowser
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

ProgressCallback = Callable[[float, float | None, str | None], Any]


async def _notify_progress(
    callback: ProgressCallback | None,
    progress: float,
    total: float | None = None,
    message: str | None = None,
) -> None:
    """Invoke an optional progress callback without failing the underlying operation."""
    if callback is None:
        return
    with suppress(Exception):
        outcome = callback(progress, total, message)
        if asyncio.iscoroutine(outcome) or hasattr(outcome, "__await__"):
            await outcome

from agy_gemini_notebook.auth_store import (
    KEYRING_SERVICE_NAME,
    default_user_auth_dir,
    describe_keyring_backend,
    ephemeral_storage_file,
    has_keyring_secret,
    inspect_session_expiry,
    keyring_username,
    normalize_profile_name,
    read_keyring_secret,
    resolve_fallback_auth_dir,
    resolve_storage_backend,
    secure_storage_permissions,
    secure_unlink_file,
    write_keyring_secret,
)
from agy_gemini_notebook.config import (
    NotebookNotFoundError,
    PluginConfig,
    clear_gcloud_token_cache,
    extract_and_validate_resource_id,
    validate_workspace_file_path,
    validate_workspace_output_path,
)

PLUGIN_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_INITIAL_FALLBACK_AUTH_DIR = default_user_auth_dir()
FALLBACK_AUTH_DIR = _INITIAL_FALLBACK_AUTH_DIR


def _effective_auth_dir() -> Path:
    """Return the active user auth directory, honoring explicit test patches on FALLBACK_AUTH_DIR."""
    if FALLBACK_AUTH_DIR != _INITIAL_FALLBACK_AUTH_DIR:
        return FALLBACK_AUTH_DIR
    return resolve_fallback_auth_dir()


def _translate_client_not_found(exc: Exception) -> None:
    """Convert remote notebook-not-found RPC errors into `NotebookNotFoundError`."""
    if isinstance(exc, (OSError, NotebookAuthRequiredError, NotebookNotFoundError, ValueError, TypeError)):
        return
    cls_name = type(exc).__name__
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None) if response is not None else None
    lower_msg = str(exc).lower()
    if (
        cls_name in ("NotebookNotFoundError", "NotFoundError", "ResourceNotFoundError")
        or status_code == 404
        or (
            "notebook" in lower_msg
            and any(
                tok in lower_msg
                for tok in ("not found", "does not exist", "deleted", "http 404", "status 404")
            )
        )
    ):
        raise NotebookNotFoundError(str(exc), engine="rpc_bridge") from exc
NOTEBOOKLM_WEB_URL = "https://notebooklm.google.com/"
ALLOWED_COOKIE_BROWSERS: frozenset[str] = frozenset(
    {
        "auto",
        "chrome",
        "brave",
        "firefox",
        "edge",
        "chromium",
        "vivaldi",
        "arc",
        "safari",
    }
)


def _secure_storage_permissions(storage_file: Path, base_dir: Path) -> None:
    """Enforce owner-only directory (`0o700`) and file (`0o600`) permissions on session cookie storage."""
    secure_storage_permissions(storage_file, base_dir=base_dir)

COMPLIANCE_NOTICE = (
    "Compliance & Terms of Service Notice (Tri-Engine Official-First): "
    "Engine 1a (`google_notebook_v1` via `gcloud auth application-default login` + `GCP_PROJECT_ID`) "
    "uses Google's official Gemini Notebook API (`notebook.googleapis.com/v1`, Public Preview) for "
    "personal Google Accounts (CRUD, rename, web/YouTube/text sources, and UploadSource). "
    "Engine 1b (`gcp_enterprise_rest` via `gcloud auth login` + `GCP_PROJECT_NUMBER`) uses the "
    "100% official Google Cloud Discovery Engine v1alpha REST API for Workspace & Enterprise. "
    "Engine 2 (`rpc_bridge` via `notebooklm-py`) is a complementary community bridge for "
    "`notebooklm.google.com` (`--browser-cookies`, zero Playwright sign-in automation on "
    "`accounts.google.com`) used only for capabilities missing from the official APIs (Grounded Q&A, "
    "Fast/Deep Research, source full-text/search, Studio artifacts, Notes, consumer delete/share). "
    "Set `NOTEBOOK_STRICT_OFFICIAL_ONLY=1` to disable Engine 2 fallback completely."
)


class NotebookAuthRequiredError(RuntimeError):
    """Raised when no authenticated NotebookLM or GCP Enterprise session is available."""


# Same role names as Engine 1b (Google Cloud `:share`), mapped to `notebooklm.SharePermission` members.
_SHARE_PERMISSION_BY_ROLE: dict[str, str] = {
    "PROJECT_ROLE_READER": "VIEWER",
    "PROJECT_ROLE_WRITER": "EDITOR",
}
_ROLE_NOT_SHARED = "PROJECT_ROLE_NOT_SHARED"


def _sharing_method(client: Any, name: str) -> Any:
    """Return `client.sharing.<name>`, or raise: a sharing change must never be reported without being made."""
    method = getattr(getattr(client, "sharing", None), name, None)
    if method is None:
        raise RuntimeError(
            f"The installed `notebooklm-py` does not support `sharing.{name}`, so nothing was changed. "
            "Upgrade it with `pip install -U notebooklm-py` (0.3.0 or later)."
        )
    return method


def _serialize_source(src: Any) -> dict[str, Any]:
    """Normalize a `notebooklm.types.Source` object (or dict) into a JSON-serializable dict."""
    if isinstance(src, dict):
        return src
    status_val = getattr(src, "status", None)
    status_str = getattr(status_val, "name", str(status_val)).lower() if status_val else "ready"
    kind_val = getattr(src, "kind", None)
    kind_str = getattr(kind_val, "value", str(kind_val)) if kind_val else "unknown"
    created_at = getattr(src, "created_at", None)
    return {
        "sourceId": getattr(src, "id", str(src)),
        "title": getattr(src, "title", "") or "",
        "kind": kind_str,
        "status": status_str,
        "url": getattr(src, "url", None),
        "driveDocumentId": getattr(src, "drive_document_id", None),
        "wordCount": getattr(src, "word_count", None),
        "createdAt": (
            created_at.isoformat()
            if created_at is not None and hasattr(created_at, "isoformat")
            else created_at
        ),
    }


def _serialize_reference(ref: Any) -> dict[str, Any]:
    """Normalize a `ChatReference` object into a JSON-serializable citation dict."""
    if isinstance(ref, dict):
        return ref
    return {
        "source_id": getattr(ref, "source_id", ""),
        "citation_number": getattr(ref, "citation_number", None),
        "cited_text": getattr(ref, "cited_text", None),
        "chunk_id": getattr(ref, "chunk_id", None),
        "score": getattr(ref, "score", None),
        "start_char": getattr(ref, "start_char", None),
        "end_char": getattr(ref, "end_char", None),
    }


def _serialize_research_source(src: Any) -> dict[str, Any]:
    """Normalize a `ResearchSource` object into a JSON-serializable dict."""
    if isinstance(src, dict):
        return src
    if hasattr(src, "to_public_dict") and callable(src.to_public_dict):
        with suppress(Exception):
            return src.to_public_dict()
    result_type = getattr(src, "result_type", None)
    return {
        "title": getattr(src, "title", ""),
        "url": getattr(src, "url", ""),
        "result_type": getattr(result_type, "name", str(result_type)) if result_type else "web",
        "research_task_id": getattr(src, "research_task_id", None),
        "report_markdown": getattr(src, "report_markdown", ""),
        "hint": getattr(src, "hint", ""),
    }


def _serialize_research_task(task: Any) -> dict[str, Any]:
    """Normalize a `ResearchTask` object into a JSON-serializable dict."""
    if isinstance(task, dict):
        return task
    status_val = getattr(task, "status", None)
    status_str = getattr(status_val, "name", str(status_val)).lower() if status_val else "completed"
    raw_sources = getattr(task, "sources", ()) or ()
    task_id = getattr(task, "task_id", "")
    return {
        "task_id": task_id,
        "poll_task_id": task_id,
        "status": status_str,
        "query": getattr(task, "query", ""),
        "summary": getattr(task, "summary", "") or "",
        "report": getattr(task, "report", "") or "",
        "sources": [_serialize_research_source(s) for s in raw_sources],
        "source_count": len(raw_sources),
    }


_ARTIFACT_KIND_ALIASES: dict[str, str] = {
    "slides": "slide_deck",
    "mindmap": "mind_map",
    "table": "data_table",
    "briefing_doc": "report",
    "study_guide": "report",
    "blog_post": "report",
}

_DRIVE_SOURCE_KINDS: frozenset[str] = frozenset(
    {
        "google_docs",
        "google_slides",
        "google_spreadsheet",
        "google_drive",
        "google_drive_audio",
        "google_drive_video",
        "gdrive",
    }
)


def _is_drive_source(src: Any) -> bool:
    """Return True if a source object/dict represents a Google Drive source."""
    if isinstance(src, dict):
        if src.get("driveDocumentId") or src.get("drive_document_id"):
            return True
        raw_kind = src.get("kind")
    else:
        if getattr(src, "drive_document_id", None) or getattr(src, "driveDocumentId", None):
            return True
        raw_kind = getattr(src, "kind", None)

    if raw_kind is None:
        return False
    kind_val = getattr(raw_kind, "value", raw_kind)
    return str(kind_val).strip().lower() in _DRIVE_SOURCE_KINDS


def _serialize_chat_settings(settings: Any) -> dict[str, Any]:
    """Normalize a `ChatSettings` object (or dict) into a JSON-serializable dict."""
    if isinstance(settings, dict):
        raw_goal = settings.get("goal", "default")
        raw_len = settings.get("responseLength", settings.get("response_length", "default"))
        custom_prompt = settings.get("customPrompt", settings.get("custom_prompt"))
    else:
        raw_goal = getattr(settings, "goal", "default")
        raw_len = getattr(settings, "response_length", "default")
        custom_prompt = getattr(settings, "custom_prompt", None)

    goal_str = getattr(raw_goal, "name", str(raw_goal)).lower() if raw_goal is not None else "default"
    len_str = getattr(raw_len, "name", str(raw_len)).lower() if raw_len is not None else "default"
    return {
        "goal": goal_str,
        "responseLength": len_str,
        "customPrompt": custom_prompt,
    }


def _format_chat_markdown(
    notebook_id: str,
    conversation_id: str | None,
    turns: list[dict[str, Any]],
    title: str | None = None,
) -> str:
    """Format notebook Q&A turns into a clean Markdown transcript."""
    heading = (title or "").strip() or f"Notebook Chat Transcript ({notebook_id})"
    lines = [
        f"# {heading}",
        "",
        f"- **Notebook ID:** `{notebook_id}`",
        f"- **Conversation ID:** `{conversation_id or 'latest'}`",
        f"- **Turns:** {len(turns)}",
        "",
    ]
    if not turns:
        lines.append("_No conversation turns found._")
        return "\n".join(lines) + "\n"

    for turn in turns:
        lines.extend(
            [
                f"## Turn {turn['turn']}",
                "",
                "**Question:**",
                "",
                str(turn["question"]),
                "",
                "**Answer:**",
                "",
                str(turn["answer"]),
                "",
            ]
        )
    return "\n".join(lines)


def _normalize_artifact_kind(artifact_type: str) -> str:
    """Normalize an artifact type string and resolve common aliases."""
    cleaned = (artifact_type or "").strip().lower().replace("-", "_")
    return _ARTIFACT_KIND_ALIASES.get(cleaned, cleaned)


def _resolve_enum_member(enum_cls: Any, raw_value: Any, option_name: str) -> Any:
    """Resolve a case-insensitive string or enum value against `enum_cls`."""
    if isinstance(raw_value, enum_cls):
        return raw_value
    key = str(raw_value).strip().upper().replace("-", "_").replace(" ", "_")
    try:
        return enum_cls[key]
    except KeyError as exc:
        allowed = ", ".join(m.name.lower() for m in enum_cls)
        raise ValueError(
            f"Invalid `{option_name}` value {raw_value!r}. Expected one of: {allowed}."
        ) from exc


def _resolve_artifact_type_enum(artifact_type: str) -> Any:
    """Map an artifact type string to `notebooklm._types.artifacts.ArtifactType`."""
    normalized = _normalize_artifact_kind(artifact_type)
    from notebooklm._types.artifacts import ArtifactType

    return _resolve_enum_member(ArtifactType, normalized, "artifact_type")


def _serialize_artifact(art: Any) -> dict[str, Any]:
    """Normalize a `notebooklm._types.artifacts.Artifact` object (or dict) into JSON."""
    if isinstance(art, dict):
        return art
    raw_kind = getattr(art, "kind", None)
    kind_str = (
        getattr(raw_kind, "value", str(raw_kind)).lower()
        if raw_kind is not None
        else "unknown"
    )
    status_str = getattr(art, "status_str", None)
    if status_str is None:
        raw_status = getattr(art, "status", None)
        status_str = (
            getattr(raw_status, "name", str(raw_status)).lower()
            if raw_status is not None
            else "unknown"
        )
    else:
        status_str = str(status_str).lower()
    created_at = getattr(art, "created_at", None)
    last_modified_at = getattr(art, "last_modified_at", None)
    return {
        "artifactId": getattr(art, "id", str(art)),
        "title": getattr(art, "title", "") or "",
        "kind": kind_str,
        "status": status_str,
        "url": getattr(art, "url", None),
        "reportKind": getattr(art, "report_kind", None),
        "durationSeconds": getattr(art, "duration_seconds", None),
        "createdAt": (
            created_at.isoformat()
            if created_at is not None and hasattr(created_at, "isoformat")
            else created_at
        ),
        "lastModifiedAt": (
            last_modified_at.isoformat()
            if last_modified_at is not None and hasattr(last_modified_at, "isoformat")
            else last_modified_at
        ),
    }


class NotebookRpcBridge:
    """Adapter around `notebooklm-py` for full Notebook CRUD, Q&A, Research, and Studio Artifacts."""

    def __init__(
        self,
        config: PluginConfig | None = None,
        profile: str | None = None,
        storage_path: str | None = None,
        storage_backend: str | None = None,
    ) -> None:
        self._explicit_config_backend = (
            config.notebooklm_storage_backend if config is not None else None
        )
        self.config = config or PluginConfig()
        self.profile = profile or self.config.notebooklm_profile
        self.storage_path = storage_path or self.config.notebooklm_storage_path
        self._storage_backend = storage_backend

    @property
    def effective_storage_backend(self) -> str:
        """Return the validated Engine 2 credential storage backend (`'file'` or `'keyring'`)."""
        if self._storage_backend is not None:
            return resolve_storage_backend(self._storage_backend)
        if self._explicit_config_backend is not None:
            return resolve_storage_backend(self._explicit_config_backend)
        return resolve_storage_backend()

    @staticmethod
    def is_available() -> bool:
        """Check whether the optional `notebooklm-py` package is installed."""
        try:
            import notebooklm  # noqa: F401

            return True
        except ImportError:
            return False

    def resolve_storage_path(self) -> Path | None:
        """Return the first existing `storage_state.json` path across user home and plugin fallback."""
        if self.storage_path:
            explicit = Path(self.storage_path).expanduser()
            if explicit.is_file():
                return explicit

        prof = self.profile or "default"
        auth_dir = _effective_auth_dir()
        default_home = Path(os.environ.get("NOTEBOOKLM_HOME", "~/.notebooklm")).expanduser()
        candidates: list[Path] = [
            auth_dir / "profiles" / prof / "storage_state.json",
            auth_dir / "storage_state.json",
            default_home / "profiles" / prof / "storage_state.json",
            default_home / "storage_state.json",
        ]
        if self.is_available():
            with suppress(Exception):
                from notebooklm.paths import get_storage_path

                p = get_storage_path(profile=self.profile) if self.profile else get_storage_path()
                candidates.append(Path(p))
        for cand in candidates:
            with suppress(OSError):
                if cand.is_file():
                    return cand
        return None

    def inspect_session(self, *, allow_keyring_read: bool = True) -> dict[str, Any]:
        """Inspect Engine 2 session presence and cookie expiration timestamps."""
        env_raw = os.environ.get("NOTEBOOKLM_AUTH_JSON")
        if env_raw:
            exp = inspect_session_expiry(env_raw)
            return {
                "present": True,
                "valid": bool(exp["valid_json"] and not exp["expired"]),
                "expired": bool(exp["expired"]),
                "expired_cookies": list(exp["expired_cookies"]),
                "expires_at": exp["expires_at"],
                "source": "env:NOTEBOOKLM_AUTH_JSON",
                "error": exp["error"],
            }

        try:
            backend = self.effective_storage_backend
        except ValueError as exc:
            return {
                "present": False,
                "valid": False,
                "expired": False,
                "expired_cookies": [],
                "expires_at": None,
                "source": "none",
                "error": str(exc),
            }

        if backend == "keyring" and not self.storage_path:
            if not allow_keyring_read:
                present = has_keyring_secret(self.profile)
                return {
                    "present": present,
                    "valid": present,
                    "expired": False,
                    "expired_cookies": [],
                    "expires_at": None,
                    "source": "keyring" if present else "none",
                    "error": None,
                }
            try:
                secret = read_keyring_secret(self.profile)
            except Exception as exc:  # noqa: BLE001
                return {
                    "present": False,
                    "valid": False,
                    "expired": False,
                    "expired_cookies": [],
                    "expires_at": None,
                    "source": "none",
                    "error": str(exc),
                }
            if not secret:
                return {
                    "present": False,
                    "valid": False,
                    "expired": False,
                    "expired_cookies": [],
                    "expires_at": None,
                    "source": "none",
                    "error": None,
                }
            exp = inspect_session_expiry(secret)
            return {
                "present": True,
                "valid": bool(exp["valid_json"] and not exp["expired"]),
                "expired": bool(exp["expired"]),
                "expired_cookies": list(exp["expired_cookies"]),
                "expires_at": exp["expires_at"],
                "source": "keyring",
                "error": exp["error"],
            }

        if not self.is_available() and not self.storage_path:
            return {
                "present": False,
                "valid": False,
                "expired": False,
                "expired_cookies": [],
                "expires_at": None,
                "source": "none",
                "error": None,
            }

        resolved = self.resolve_storage_path()
        if resolved is None:
            return {
                "present": False,
                "valid": False,
                "expired": False,
                "expired_cookies": [],
                "expires_at": None,
                "source": "none",
                "error": None,
            }

        try:
            payload = resolved.read_text(encoding="utf-8")
        except OSError as exc:
            return {
                "present": True,
                "valid": False,
                "expired": False,
                "expired_cookies": [],
                "expires_at": None,
                "source": "file",
                "error": str(exc),
            }
        exp = inspect_session_expiry(payload)
        return {
            "present": True,
            "valid": bool(exp["valid_json"] and not exp["expired"]),
            "expired": bool(exp["expired"]),
            "expired_cookies": list(exp["expired_cookies"]),
            "expires_at": exp["expires_at"],
            "source": "file",
            "error": exp["error"],
        }

    def has_saved_session(self) -> bool:
        """Return True when a saved, valid, non-expired `notebooklm` session is available."""
        info = self.inspect_session()
        return bool(info["present"] and info["valid"] and not info["expired"])

    @staticmethod
    def _resolve_python_executable() -> str:
        """Return the plugin `.venv` Python executable if available, else `sys.executable`."""
        candidates = [
            PLUGIN_ROOT / ".venv" / "bin" / "python",
            PLUGIN_ROOT / ".venv" / "bin" / "python3",
            PLUGIN_ROOT / ".venv" / "Scripts" / "python.exe",
            Path.home()
            / ".gemini"
            / "config"
            / "plugins"
            / "gemini-notebook"
            / ".venv"
            / "bin"
            / "python",
            Path.home()
            / ".gemini"
            / "config"
            / "plugins"
            / "gemini-notebook"
            / ".venv"
            / "Scripts"
            / "python.exe",
        ]
        for cand in candidates:
            with suppress(OSError):
                if cand.is_file() and os.access(cand, os.X_OK):
                    return str(cand)
        return sys.executable

    async def login(
        self,
        browser: str = "auto",
        timeout: int = 300,
        browser_cookies: str | None = "auto",
        account: str | None = None,
        fresh: bool = False,
        gcloud: bool = False,
        open_system_browser: bool = False,
    ) -> dict[str, Any]:
        """Authenticate without automated Playwright sign-in on `accounts.google.com`.

        Modes:
        1. `open_system_browser=True`: Opens `https://notebooklm.google.com/` in the user's genuine
           OS default browser (`webbrowser.open`, zero Playwright / zero automation flags) so the
           user can verify their normal Google session before importing cookies.
        2. `gcloud=True`: Runs official `gcloud auth login` OAuth 2.0 flow for Engine 1
           (`gcp_enterprise_rest` — 100% Google Cloud compliant).
        3. Default (`browser_cookies='auto'` or specific browser name such as `'chrome'`, `'brave'`,
           `'firefox'`, `'edge'`, `'chromium'`): Imports existing session cookies from the user's
           installed browser via `notebooklm login --browser-cookies <source>` without launching
           Playwright or automating `accounts.google.com`.
        """
        if open_system_browser:
            opened = await asyncio.to_thread(webbrowser.open, NOTEBOOKLM_WEB_URL)
            return {
                "status": "browser_opened",
                "opened": bool(opened),
                "url": NOTEBOOKLM_WEB_URL,
                "message": (
                    "Opened https://notebooklm.google.com/ in your system browser. "
                    "Once signed in there, click 'Connect Session from Browser' (or run "
                    "`agy-gemini-notebook login`) to link your session in 1 second."
                ),
                "compliance_notice": COMPLIANCE_NOTICE,
            }

        if gcloud:
            try:
                proc = await asyncio.create_subprocess_exec(
                    "gcloud",
                    "auth",
                    "login",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except FileNotFoundError:
                if os.name == "nt":
                    which_gcloud = shutil.which("gcloud")
                    if which_gcloud:
                        proc = await asyncio.create_subprocess_exec(
                            which_gcloud,
                            "auth",
                            "login",
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                    else:
                        raise
                else:
                    raise
            stdout_b, stderr_b = await proc.communicate()
            out_txt = stdout_b.decode("utf-8", errors="replace").strip()
            err_txt = stderr_b.decode("utf-8", errors="replace").strip()
            if proc.returncode == 0:
                clear_gcloud_token_cache()
                return {
                    "status": "authenticated",
                    "authenticated": True,
                    "engine": "gcp_enterprise_rest",
                    "auth_method": "gcloud_oauth2",
                    "output": out_txt or err_txt,
                    "compliance_notice": COMPLIANCE_NOTICE,
                }
            return {
                "status": "login_failed",
                "authenticated": False,
                "engine": "gcp_enterprise_rest",
                "auth_method": "gcloud_oauth2",
                "return_code": proc.returncode,
                "error": err_txt or out_txt or "`gcloud auth login` did not complete.",
                "compliance_notice": COMPLIANCE_NOTICE,
            }

        if not self.is_available():
            raise RuntimeError(
                "Optional dependency `notebooklm-py` is not installed. "
                "Install it with `pip install -e '.[rpc]'`."
            )

        prof = normalize_profile_name(self.profile)
        backend = self.effective_storage_backend
        if backend == "keyring":
            kr_info = describe_keyring_backend()
            if not kr_info.get("available"):
                raise RuntimeError(
                    kr_info.get("error")
                    or "NOTEBOOKLM_STORAGE_BACKEND=keyring is enabled, but no usable OS keyring is available."
                )

        ephemeral_login_dir: Path | None = None
        if backend == "keyring":
            ephemeral_login_dir = Path(tempfile.mkdtemp(prefix="agy-nb-login-"))
            os.chmod(ephemeral_login_dir, 0o700)
            target_storage = ephemeral_login_dir / "storage_state.json"
            home_dir_for_cmd = ephemeral_login_dir
            auth_base_dir = ephemeral_login_dir
        elif self.storage_path:
            target_storage = Path(self.storage_path).expanduser()
            auth_base_dir = target_storage.parent
            target_storage.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            _secure_storage_permissions(target_storage, auth_base_dir)
            home_dir_for_cmd = auth_base_dir
        else:
            auth_base_dir = _effective_auth_dir()
            target_storage = auth_base_dir / "profiles" / prof / "storage_state.json"
            target_storage.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            _secure_storage_permissions(target_storage, auth_base_dir)
            home_dir_for_cmd = auth_base_dir

        # Resolve cookie source from `browser_cookies` or `browser` without launching Playwright
        cookie_source = (browser_cookies or "").strip().lower()
        if not cookie_source:
            cleaned_browser = (browser or "auto").strip().lower()
            cookie_source = cleaned_browser if cleaned_browser else "auto"
        if cookie_source not in ALLOWED_COOKIE_BROWSERS:
            if ephemeral_login_dir is not None:
                shutil.rmtree(ephemeral_login_dir, ignore_errors=True)
            raise ValueError(
                f"Invalid browser_cookies source {cookie_source!r}. "
                f"Expected one of: {sorted(ALLOWED_COOKIE_BROWSERS)}."
            )

        cleaned_account: str | None = None
        if account is not None:
            cleaned_account = str(account).strip()
            if cleaned_account:
                if cleaned_account.startswith("-") or any(
                    c.isspace() or ord(c) < 32 for c in cleaned_account
                ):
                    if ephemeral_login_dir is not None:
                        shutil.rmtree(ephemeral_login_dir, ignore_errors=True)
                    raise ValueError(f"Invalid account parameter {account!r}.")
            else:
                cleaned_account = None

        python_exe = self._resolve_python_executable()
        cmd = [
            python_exe,
            "-m",
            "notebooklm",
            "--storage",
            str(target_storage),
            "login",
            "--browser-cookies",
            cookie_source,
        ]
        if cleaned_account:
            cmd.extend(["--account", cleaned_account])
        _ = (timeout, fresh)

        env = dict(os.environ)
        env["NOTEBOOKLM_HOME"] = str(home_dir_for_cmd)
        if (PLUGIN_ROOT / "plugin.json").is_file() and (
            Path(python_exe).resolve() == Path(sys.executable).resolve()
        ):
            existing_py_path = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = os.pathsep.join(
                [str(PLUGIN_ROOT / "src"), *([existing_py_path] if existing_py_path else [])]
            )
        for venv_bin in (PLUGIN_ROOT / ".venv" / "bin", PLUGIN_ROOT / ".venv" / "Scripts"):
            if venv_bin.is_dir():
                existing_path = env.get("PATH", "")
                env["PATH"] = (
                    f"{venv_bin}{os.pathsep}{existing_path}" if existing_path else str(venv_bin)
                )
                break

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            stdout_bytes, stderr_bytes = await proc.communicate()
            stdout_text = stdout_bytes.decode("utf-8", errors="replace").strip()
            stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()

            if proc.returncode == 0 and target_storage.is_file():
                if backend == "keyring":
                    payload = target_storage.read_text(encoding="utf-8")
                    written_meta = write_keyring_secret(payload, profile=prof)
                    return {
                        "status": "authenticated",
                        "authenticated": True,
                        "engine": "rpc_bridge",
                        "auth_method": f"browser_cookies:{cookie_source}",
                        "browser_cookies": cookie_source,
                        "profile": prof,
                        "storage_backend": "keyring",
                        "storage_service": written_meta["service"],
                        "storage_username": written_meta["username"],
                        "storage_path": None,
                        "output": stdout_text,
                        "compliance_notice": COMPLIANCE_NOTICE,
                    }

                _secure_storage_permissions(target_storage, auth_base_dir)
                return {
                    "status": "authenticated",
                    "authenticated": True,
                    "engine": "rpc_bridge",
                    "auth_method": f"browser_cookies:{cookie_source}",
                    "browser_cookies": cookie_source,
                    "profile": prof,
                    "storage_backend": "file",
                    "storage_path": str(target_storage),
                    "output": stdout_text,
                    "compliance_notice": COMPLIANCE_NOTICE,
                }
        finally:
            if ephemeral_login_dir is not None:
                with suppress(OSError):
                    secure_unlink_file(target_storage)
                shutil.rmtree(ephemeral_login_dir, ignore_errors=True)

        raw_err = stderr_text or stdout_text or "Could not import an active session from your browser."
        return {
            "status": "login_failed",
            "authenticated": self.has_saved_session(),
            "engine": "rpc_bridge",
            "auth_method": f"browser_cookies:{cookie_source}",
            "storage_backend": backend,
            "return_code": proc.returncode,
            "error": (
                f"{raw_err}\n\n"
                "Tip: Make sure you are signed in to https://notebooklm.google.com/ in your "
                "regular browser (Chrome, Brave, Firefox, Edge, Chromium), then try again."
            ),
            "compliance_notice": COMPLIANCE_NOTICE,
        }

    @asynccontextmanager
    async def _open_client(self) -> AsyncIterator[Any]:
        """Open an authenticated `NotebookLMClient` context manager."""
        if not self.is_available():
            raise RuntimeError(
                "Optional dependency `notebooklm-py` is not installed. "
                "Install it with `pip install -e '.[rpc]'` (or `uv sync --extra rpc`) "
                "and run `agy-gemini-notebook login`."
            )
        from notebooklm import NotebookLMClient

        async def _prepare_client_ctx(kwargs: dict[str, Any]) -> Any:
            ctx = NotebookLMClient.from_storage(**kwargs)
            if hasattr(ctx, "__aenter__"):
                return ctx
            # Support coroutine-returning mocks or legacy v0.4 `from_storage()`
            return await ctx

        backend = self.effective_storage_backend
        if (
            backend == "keyring"
            and not os.environ.get("NOTEBOOKLM_AUTH_JSON")
            and not self.storage_path
        ):
            prof = normalize_profile_name(self.profile)
            try:
                secret_payload = read_keyring_secret(prof)
            except RuntimeError as exc:
                raise NotebookAuthRequiredError(str(exc)) from exc
            if not secret_payload:
                raise NotebookAuthRequiredError(
                    "No authenticated Gemini Notebook (NotebookLM) session found in OS keyring "
                    f"(service={KEYRING_SERVICE_NAME!r}, username={keyring_username(prof)!r}). "
                    "Run `agy-gemini-notebook auth-storage migrate-to-keyring` or "
                    "`agy-gemini-notebook login`."
                )
            with ephemeral_storage_file(secret_payload) as ephemeral_path:
                try:
                    ctx_mgr = await _prepare_client_ctx({"path": str(ephemeral_path)})
                    async with ctx_mgr as client:
                        yield client
                except FileNotFoundError as exc:
                    raise NotebookAuthRequiredError(
                        "Failed to open ephemeral keyring session file for NotebookLM."
                    ) from exc
                except Exception as exc:
                    _translate_client_not_found(exc)
                    raise
            return

        kwargs: dict[str, Any] = {}
        resolved_storage = self.resolve_storage_path()
        if self.storage_path:
            kwargs["path"] = self.storage_path
        elif resolved_storage is not None:
            kwargs["path"] = str(resolved_storage)
        if self.profile and "path" not in kwargs:
            kwargs["profile"] = self.profile

        try:
            ctx_mgr = await _prepare_client_ctx(kwargs)
            async with ctx_mgr as client:
                yield client
        except FileNotFoundError as exc:
            raise NotebookAuthRequiredError(
                "No authenticated Gemini Notebook (NotebookLM) session found. "
                "Call the `notebook_login` MCP tool, run `agy-gemini-notebook login` in your terminal, "
                "or set `GCP_PROJECT_NUMBER` with `gcloud auth login` for Google Cloud Enterprise."
            ) from exc
        except Exception as exc:
            _translate_client_not_found(exc)
            raise

    # -------------------------------------------------------------------------
    # Notebooks CRUD & Metadata
    # -------------------------------------------------------------------------

    async def list_notebooks(self) -> list[dict[str, Any]]:
        """List notebooks via the RPC bridge (`notebooklm-py`)."""
        async with self._open_client() as client:
            notebooks = await client.notebooks.list()
            result: list[dict[str, Any]] = []
            for nb in notebooks:
                created_at = getattr(nb, "created_at", None)
                modified_at = getattr(nb, "modified_at", None)
                result.append(
                    {
                        "notebookId": getattr(nb, "id", str(nb)),
                        "title": getattr(nb, "title", ""),
                        "emoji": getattr(nb, "emoji", None),
                        "sourcesCount": getattr(nb, "sources_count", 0),
                        "isOwner": getattr(nb, "is_owner", True),
                        "createdAt": (
                            created_at.isoformat()
                            if created_at is not None and hasattr(created_at, "isoformat")
                            else created_at
                        ),
                        "modifiedAt": (
                            modified_at.isoformat()
                            if modified_at is not None and hasattr(modified_at, "isoformat")
                            else modified_at
                        ),
                    }
                )
            return result

    async def get_notebook(
        self,
        notebook_id: str,
        include_summary: bool = True,
    ) -> dict[str, Any]:
        """Get notebook metadata, AI description/suggested topics, and normalized source list."""
        async with self._open_client() as client:
            nb = await client.notebooks.get(notebook_id)
            if nb is None:
                raise NotebookNotFoundError(
                    f"Notebook {notebook_id!r} was not found; it may have been deleted.",
                    notebook_id=notebook_id,
                    engine="rpc_bridge",
                )
            sources = await client.sources.list(notebook_id)
            normalized_sources = [_serialize_source(s) for s in sources]

            summary_text = ""
            suggested_topics: list[str] = []
            if include_summary and hasattr(client.notebooks, "get_description"):
                with suppress(Exception):
                    desc = await client.notebooks.get_description(notebook_id)
                    summary_text = getattr(desc, "summary", "") or ""
                    raw_topics = getattr(desc, "suggested_topics", []) or []
                    suggested_topics = [
                        getattr(t, "question", str(t)) for t in raw_topics
                    ]

            nb_id = getattr(nb, "id", notebook_id)
            return {
                "notebookId": nb_id,
                "name": f"notebooks/{nb_id}",
                "title": getattr(nb, "title", ""),
                "emoji": getattr(nb, "emoji", None),
                "sourcesCount": getattr(nb, "sources_count", len(normalized_sources)),
                "isOwner": getattr(nb, "is_owner", True),
                "summary": summary_text,
                "suggestedTopics": suggested_topics,
                "sources": normalized_sources,
                "engine": "rpc_bridge",
            }

    async def create_notebook(
        self,
        title: str,
        emoji: str | None = None,
    ) -> dict[str, Any]:
        """Create a new Gemini Notebook via the RPC bridge (`notebooks.create`)."""
        async with self._open_client() as client:
            nb = await client.notebooks.create(title)
            nb_id = getattr(nb, "id", str(nb))
            if emoji and hasattr(client.notebooks, "set_emoji"):
                with suppress(Exception):
                    nb = await client.notebooks.set_emoji(nb_id, emoji)
            return {
                "notebookId": nb_id,
                "name": f"notebooks/{nb_id}",
                "title": getattr(nb, "title", title),
                "emoji": getattr(nb, "emoji", emoji),
                "engine": "rpc_bridge",
            }

    async def delete_notebooks(self, notebook_ids: list[str]) -> dict[str, Any]:
        """Delete one or more notebooks via the RPC bridge (`notebooks.delete`)."""
        async with self._open_client() as client:
            for nid in notebook_ids:
                await client.notebooks.delete(nid)
            return {
                "deleted": notebook_ids,
                "engine": "rpc_bridge",
            }

    async def rename_notebook(self, notebook_id: str, new_title: str) -> dict[str, Any]:
        """Rename a notebook via the RPC bridge (`notebooks.rename`)."""
        async with self._open_client() as client:
            nb = await client.notebooks.rename(notebook_id, new_title)
            return {
                "notebookId": getattr(nb, "id", notebook_id),
                "title": getattr(nb, "title", new_title),
                "engine": "rpc_bridge",
            }

    async def share_notebook(self, notebook_id: str, public: bool) -> dict[str, Any]:
        """Enable or disable public link sharing for a notebook via the RPC bridge."""
        async with self._open_client() as client:
            status = await _sharing_method(client, "set_public")(notebook_id, public=public)
            share_url = ""
            if hasattr(client.notebooks, "get_share_url"):
                share_url = client.notebooks.get_share_url(notebook_id)
            return {
                "notebookId": notebook_id,
                "public": getattr(status, "is_public", public),
                "shareUrl": share_url,
                "engine": "rpc_bridge",
            }

    async def share_notebook_with_user(
        self,
        notebook_id: str,
        email: str,
        role: str = "PROJECT_ROLE_READER",
        notify: bool = True,
    ) -> dict[str, Any]:
        """Give one person access by email, or revoke it, leaving the public link as it is."""
        if role != _ROLE_NOT_SHARED and role not in _SHARE_PERMISSION_BY_ROLE:
            raise ValueError(
                f"Unsupported role {role!r} for sharing via `notebooklm-py`. Expected one of: "
                f"{[*_SHARE_PERMISSION_BY_ROLE, _ROLE_NOT_SHARED]}."
            )
        async with self._open_client() as client:
            if role == _ROLE_NOT_SHARED:
                status = await _sharing_method(client, "remove_user")(notebook_id, email)
            else:
                add_user = _sharing_method(client, "add_user")
                from notebooklm import SharePermission

                permission = SharePermission[_SHARE_PERMISSION_BY_ROLE[role]]
                status = await add_user(notebook_id, email, permission=permission, notify=notify)
            result: dict[str, Any] = {
                "status": "revoked" if role == _ROLE_NOT_SHARED else "shared",
                "notebookId": notebook_id,
                "email": email,
                "role": role,
                "engine": "rpc_bridge",
            }
            if hasattr(status, "is_public"):
                result["public"] = status.is_public
            return result

    # -------------------------------------------------------------------------
    # Sources Ingestion, Upload, Search & Fulltext
    # -------------------------------------------------------------------------

    async def upload_file_source(
        self,
        notebook_id: str,
        file_path: str | Path,
        display_name: str | None = None,
        wait: bool = False,
        wait_timeout: float = 120.0,
        workspace_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        """Upload a local file to a notebook via `client.sources.add_file`."""
        path = validate_workspace_file_path(file_path, workspace_dir=workspace_dir)

        async with self._open_client() as client:
            kwargs: dict[str, Any] = {"wait": wait, "wait_timeout": wait_timeout}
            if display_name:
                kwargs["title"] = display_name
            src = await client.sources.add_file(notebook_id, path, **kwargs)
            return {
                "notebookId": notebook_id,
                "source": _serialize_source(src),
                "engine": "rpc_bridge",
            }

    async def add_source(
        self,
        notebook_id: str,
        source_type: str,
        value: str,
        title: str = "Workspace Source",
        mime_type: str = "application/vnd.google-apps.document",
        wait: bool = False,
        wait_timeout: float = 120.0,
    ) -> dict[str, Any]:
        """Add a text, web URL, YouTube video, or Google Drive source via `client.sources`."""
        if source_type not in ("text", "web", "youtube", "gdrive"):
            raise ValueError(
                f"Unsupported source_type '{source_type}'. Expected 'text', 'web', 'youtube', or 'gdrive'."
            )

        async with self._open_client() as client:
            if source_type == "text":
                src = await client.sources.add_text(
                    notebook_id,
                    title,
                    value,
                    wait=wait,
                    wait_timeout=wait_timeout,
                )
            elif source_type in ("web", "youtube"):
                url_kwargs: dict[str, Any] = {"wait": wait, "wait_timeout": wait_timeout}
                if title and title != "Workspace Source":
                    url_kwargs["title"] = title
                src = await client.sources.add_url(notebook_id, value, **url_kwargs)
            else:
                src = await client.sources.add_drive(
                    notebook_id,
                    value,
                    title,
                    mime_type=mime_type,
                    wait=wait,
                    wait_timeout=wait_timeout,
                )
            return {
                "notebookId": notebook_id,
                "source": _serialize_source(src),
                "engine": "rpc_bridge",
            }

    async def delete_sources(
        self,
        notebook_id: str,
        source_ids: list[str],
    ) -> dict[str, Any]:
        """Delete one or more sources from a notebook via `client.sources.delete`."""
        async with self._open_client() as client:
            for sid in source_ids:
                await client.sources.delete(notebook_id, sid)
            return {
                "notebookId": notebook_id,
                "deletedSourceIds": source_ids,
                "engine": "rpc_bridge",
            }

    async def search_sources(
        self,
        notebook_id: str,
        query: str,
        source_ids: list[str] | None = None,
        limit: int | None = 10,
    ) -> dict[str, Any]:
        """Search indexed passages across notebook sources via `client.sources.search`."""
        async with self._open_client() as client:
            chunks = await client.sources.search(
                notebook_id,
                query,
                source_ids=source_ids,
                limit=limit,
            )
            matches = [
                {
                    "source_id": getattr(c, "source_id", ""),
                    "text": getattr(c, "text", str(c)),
                    "rank": getattr(c, "rank", idx + 1),
                    "start": getattr(c, "start", None),
                    "end": getattr(c, "end", None),
                }
                for idx, c in enumerate(chunks)
            ]
            return {
                "notebook_id": notebook_id,
                "query": query,
                "count": len(matches),
                "matches": matches,
                "engine": "rpc_bridge",
            }

    async def get_source_fulltext(
        self,
        notebook_id: str,
        source_id: str,
        include_guide: bool = False,
    ) -> dict[str, Any]:
        """Retrieve the full indexed text (and optional AI guide) of a source via RPC."""
        if not self.is_available():
            raise RuntimeError(
                "Full-text source extraction requires `notebooklm-py` (`pip install -e '.[rpc]'`) "
                "because the official v1alpha `sources.get` endpoint only returns metadata "
                "(wordCount, tokenCount, status)."
            )

        async with self._open_client() as client:
            source = await client.sources.get_fulltext(notebook_id, source_id)
            content = getattr(source, "content", str(source))
            payload: dict[str, Any] = {
                "notebook_id": notebook_id,
                "source_id": source_id,
                "title": getattr(source, "title", ""),
                "url": getattr(source, "url", None),
                "char_count": getattr(source, "char_count", len(content)),
                "content": content,
                "engine": "rpc_bridge",
            }
            if include_guide and hasattr(client.sources, "get_guide"):
                with suppress(Exception):
                    guide = await client.sources.get_guide(notebook_id, source_id)
                    payload["guide"] = {
                        "summary": getattr(guide, "summary", ""),
                        "keywords": list(getattr(guide, "keywords", []) or []),
                    }
            return payload

    # -------------------------------------------------------------------------
    # Grounded Conversational Q&A (`client.chat`)
    # -------------------------------------------------------------------------

    async def query_notebook(
        self,
        notebook_id: str,
        question: str,
        source_ids: list[str] | None = None,
        conversation_id: str | None = None,
        save_as_note: bool = False,
        note_title: str | None = None,
    ) -> dict[str, Any]:
        """Ask a grounded question against a Gemini Notebook and return answer + citations."""
        if not self.is_available():
            return {
                "status": "rpc_unavailable",
                "notebook_id": notebook_id,
                "question": question,
                "message": (
                    "The official Google Cloud Discovery Engine v1alpha Notebooks REST API "
                    "supports notebook & source management, while conversational Q&A requires "
                    "the RPC bridge (`pip install -e '.[rpc]'` + `notebooklm login`)."
                ),
            }

        async with self._open_client() as client:
            kwargs: dict[str, Any] = {}
            if source_ids is not None:
                kwargs["source_ids"] = source_ids
            if conversation_id:
                kwargs["conversation_id"] = conversation_id
            result = await client.chat.ask(notebook_id, question, **kwargs)

            raw_refs = getattr(result, "references", None)
            if raw_refs is None:
                raw_refs = getattr(result, "citations", [])
            citations = [_serialize_reference(r) for r in (raw_refs or [])]

            raw_next = getattr(result, "next_steps", []) or []
            next_steps = [getattr(ns, "question", str(ns)) for ns in raw_next]

            response: dict[str, Any] = {
                "status": "ok",
                "engine": "rpc_bridge",
                "notebook_id": notebook_id,
                "question": question,
                "answer": getattr(result, "answer", str(result)),
                "conversation_id": getattr(result, "conversation_id", conversation_id),
                "turn_number": getattr(result, "turn_number", None),
                "citations": citations,
                "next_steps": next_steps,
            }

            if save_as_note and hasattr(client.chat, "save_answer_as_note"):
                try:
                    note = await client.chat.save_answer_as_note(
                        notebook_id,
                        result,
                        title=note_title,
                    )
                    response["saved_note"] = {
                        "id": getattr(note, "id", ""),
                        "title": getattr(note, "title", note_title or ""),
                    }
                except Exception as exc:  # noqa: BLE001
                    response["saved_note_error"] = str(exc)

            return response

    # -------------------------------------------------------------------------
    # Autonomous Web / Drive Research & Deep Research (`client.research`)
    # -------------------------------------------------------------------------

    async def _import_task_sources(
        self,
        client: Any,
        notebook_id: str,
        task: Any,
        cited_only: bool = False,
        allow_duplicate: bool = False,
        fallback_task_id: str = "",
    ) -> list[dict[str, Any]]:
        """Import discovered sources from a completed ResearchTask into the notebook."""
        raw_sources = list(getattr(task, "sources", ()) or ())
        if not raw_sources:
            return []

        selected = raw_sources
        report_text = getattr(task, "report", "") or ""
        if cited_only and report_text and hasattr(client.research, "select_cited_sources"):
            selection = client.research.select_cited_sources(raw_sources, report_text)
            selected = list(getattr(selection, "sources", raw_sources))

        task_id = getattr(task, "task_id", "") or fallback_task_id
        if hasattr(client.research, "import_sources_with_verification"):
            return await client.research.import_sources_with_verification(
                notebook_id,
                task_id,
                selected,
                allow_duplicate=allow_duplicate,
            )
        return await client.research.import_sources(notebook_id, task_id, selected)

    async def run_research(
        self,
        notebook_id: str,
        query: str,
        mode: str = "fast",
        source: str = "web",
        wait: bool = True,
        import_sources: bool = True,
        cited_only: bool = False,
        timeout: float = 600.0,
        allow_duplicate: bool = False,
        progress_callback: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Launch a Fast Research, Deep Research, or synchronous Source Discovery session.

        Args:
            notebook_id: Target Gemini Notebook ID.
            query: Research topic or question (can be empty only when mode is 'curious'/'curious_raw').
            mode: One of:
                - 'fast': Rapid multi-source search across web or Google Drive.
                - 'deep': Autonomous Deep Research (multi-step exploration + synthesized markdown report).
                - 'discover' (or 'raw', 'curious', 'curious_raw'): One-shot synchronous source discovery.
            source: 'web' or 'drive' (used for 'fast' and 'deep' modes).
            wait: Whether to wait for the research run to finish before returning.
            import_sources: When `wait=True`, automatically import discovered sources into the notebook.
            cited_only: When `import_sources=True` on a Deep Research report, import only cited sources.
            timeout: Maximum seconds to wait when `wait=True`.
            allow_duplicate: Whether to allow importing URLs already present in the notebook.
        """
        mode_norm = mode.lower().strip()
        source_norm = source.lower().strip()
        if mode_norm not in ("fast", "deep", "discover", "default", "raw", "curious", "curious_raw"):
            raise ValueError(
                f"Unsupported research mode '{mode}'. Expected 'fast', 'deep', 'discover', 'raw', or 'curious'."
            )
        if source_norm not in ("web", "drive"):
            raise ValueError(f"Unsupported research source '{source}'. Expected 'web' or 'drive'.")

        async with self._open_client() as client:
            if mode_norm in ("discover", "default", "raw", "curious", "curious_raw"):
                if wait:
                    await _notify_progress(
                        progress_callback,
                        15.0,
                        100.0,
                        f"Starting {mode_norm} research...",
                    )
                disc_mode = "default" if mode_norm == "discover" else mode_norm
                task = await client.research.discover(notebook_id, query, mode=disc_mode)
                serialized = _serialize_research_task(task)
                imported: list[dict[str, Any]] = []
                if import_sources and getattr(task, "sources", None):
                    if wait:
                        await _notify_progress(
                            progress_callback,
                            80.0,
                            100.0,
                            "Importing discovered sources...",
                        )
                    imported = await self._import_task_sources(
                        client,
                        notebook_id,
                        task,
                        cited_only=cited_only,
                        allow_duplicate=allow_duplicate,
                    )
                if wait:
                    await _notify_progress(
                        progress_callback,
                        100.0,
                        100.0,
                        "Research completed.",
                    )
                return {
                    **serialized,
                    "notebook_id": notebook_id,
                    "mode": mode_norm,
                    "source": "web",
                    "imported_sources": imported,
                    "imported_count": len(imported),
                    "engine": "rpc_bridge",
                }

            if wait:
                await _notify_progress(
                    progress_callback,
                    15.0,
                    100.0,
                    f"Starting {mode_norm} research...",
                )
            started = await client.research.start(
                notebook_id,
                query,
                source=source_norm,
                mode=mode_norm,
            )
            start_task_id = getattr(started, "task_id", "") or ""
            report_id = getattr(started, "report_id", None)
            # In NotebookLM's START_DEEP_RESEARCH RPC, slot 0 (`task_id`) is a
            # non-pollable sessionId whereas slot 1 (`report_id`) is the actual
            # poll/import/cancel task ID surfaced by POLL_RESEARCH.
            poll_task_id = (
                report_id if (mode_norm == "deep" and report_id) else start_task_id
            )
            if not wait:
                return {
                    "status": "in_progress",
                    "notebook_id": notebook_id,
                    "task_id": poll_task_id,
                    "poll_task_id": poll_task_id,
                    "start_task_id": start_task_id,
                    "report_id": report_id,
                    "query": query,
                    "mode": mode_norm,
                    "source": source_norm,
                    "engine": "rpc_bridge",
                }

            await _notify_progress(
                progress_callback,
                40.0,
                100.0,
                f"Waiting for {mode_norm} research completion...",
            )
            task = await client.research.wait_for_completion(
                notebook_id,
                poll_task_id,
                timeout=timeout,
            )
            serialized = _serialize_research_task(task)
            if report_id is not None:
                serialized["report_id"] = report_id
            if start_task_id:
                serialized["start_task_id"] = start_task_id
            if poll_task_id:
                serialized["poll_task_id"] = poll_task_id
            imported = []
            if import_sources and getattr(task, "sources", None):
                await _notify_progress(
                    progress_callback,
                    80.0,
                    100.0,
                    "Importing discovered sources...",
                )
                imported = await self._import_task_sources(
                    client,
                    notebook_id,
                    task,
                    cited_only=cited_only,
                    allow_duplicate=allow_duplicate,
                    fallback_task_id=poll_task_id,
                )
            await _notify_progress(
                progress_callback,
                100.0,
                100.0,
                "Research completed.",
            )
            return {
                **serialized,
                "notebook_id": notebook_id,
                "mode": mode_norm,
                "source": source_norm,
                "imported_sources": imported,
                "imported_count": len(imported),
                "engine": "rpc_bridge",
            }

    async def poll_research(
        self,
        notebook_id: str,
        task_id: str | None = None,
        wait: bool = False,
        timeout: float = 600.0,
        import_sources: bool = False,
        cited_only: bool = False,
        allow_duplicate: bool = False,
        progress_callback: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Poll or wait for an ongoing research task and optionally import its discovered sources."""
        async with self._open_client() as client:
            if wait:
                await _notify_progress(
                    progress_callback,
                    10.0,
                    100.0,
                    "Waiting for research task completion...",
                )
                task = await client.research.wait_for_completion(
                    notebook_id,
                    task_id,
                    timeout=timeout,
                )
            else:
                task = await client.research.poll(notebook_id, task_id)

            serialized = _serialize_research_task(task)
            imported: list[dict[str, Any]] = []
            if import_sources and getattr(task, "sources", None):
                if wait:
                    await _notify_progress(
                        progress_callback,
                        75.0,
                        100.0,
                        "Importing discovered sources...",
                    )
                imported = await self._import_task_sources(
                    client,
                    notebook_id,
                    task,
                    cited_only=cited_only,
                    allow_duplicate=allow_duplicate,
                    fallback_task_id=task_id or "",
                )
            if wait:
                await _notify_progress(
                    progress_callback,
                    100.0,
                    100.0,
                    "Research status poll completed.",
                )
            return {
                **serialized,
                "notebook_id": notebook_id,
                "imported_sources": imported,
                "imported_count": len(imported),
                "engine": "rpc_bridge",
            }

    async def cancel_research(
        self,
        notebook_id: str,
        task_id: str,
    ) -> dict[str, Any]:
        """Cancel an in-flight research run (`client.research.cancel`)."""
        async with self._open_client() as client:
            await client.research.cancel(notebook_id, task_id)
            return {
                "status": "cancelled",
                "notebook_id": notebook_id,
                "task_id": task_id,
                "engine": "rpc_bridge",
            }

    # -------------------------------------------------------------------------
    # Audio Overviews, Studio Artifacts & Persistent Notes
    # -------------------------------------------------------------------------

    async def create_audio_overview(
        self,
        notebook_id: str,
        episode_focus: str = "",
        language_code: str = "en",
        source_ids: list[str] | None = None,
        audio_format: str | None = None,
        audio_length: str | None = None,
        wait: bool = False,
        timeout: float = 600.0,
        progress_callback: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Generate an Audio Overview podcast via `client.artifacts.generate_audio`."""
        async with self._open_client() as client:
            kwargs: dict[str, Any] = {
                "source_ids": source_ids,
                "language": language_code,
                "instructions": episode_focus or None,
            }
            if audio_format:
                from notebooklm._types.enums import AudioFormat

                fmt_map = {
                    "deep-dive": AudioFormat.DEEP_DIVE,
                    "deep_dive": AudioFormat.DEEP_DIVE,
                    "brief": AudioFormat.BRIEF,
                    "critique": AudioFormat.CRITIQUE,
                    "debate": AudioFormat.DEBATE,
                }
                if audio_format.lower() in fmt_map:
                    kwargs["audio_format"] = fmt_map[audio_format.lower()]

            if audio_length:
                from notebooklm._types.enums import AudioLength

                len_map = {
                    "short": AudioLength.SHORT,
                    "default": AudioLength.DEFAULT,
                    "long": AudioLength.LONG,
                }
                if audio_length.lower() in len_map:
                    kwargs["audio_length"] = len_map[audio_length.lower()]

            if wait:
                await _notify_progress(
                    progress_callback,
                    10.0,
                    100.0,
                    "Starting Audio Overview generation...",
                )
            status = await client.artifacts.generate_audio(notebook_id, **kwargs)
            task_id = getattr(status, "task_id", "")
            if wait and task_id:
                await _notify_progress(
                    progress_callback,
                    40.0,
                    100.0,
                    "Waiting for Audio Overview completion...",
                )
                status = await client.artifacts.wait_for_completion(
                    notebook_id,
                    task_id,
                    timeout=timeout,
                )
            if wait:
                await _notify_progress(
                    progress_callback,
                    100.0,
                    100.0,
                    "Audio Overview ready.",
                )

            state_val = getattr(status, "status", None)
            return {
                "notebookId": notebook_id,
                "taskId": task_id,
                "status": getattr(state_val, "name", str(state_val)).lower() if state_val else "pending",
                "url": getattr(status, "url", None),
                "error": getattr(status, "error", None),
                "engine": "rpc_bridge",
            }

    async def generate_artifact(
        self,
        notebook_id: str,
        artifact_type: str,
        instructions: str = "",
        report_format: str = "briefing_doc",
        language_code: str = "en",
        source_ids: list[str] | None = None,
        wait: bool = False,
        timeout: float = 300.0,
        options: dict[str, Any] | None = None,
        progress_callback: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Generate a Studio Artifact (report, study_guide, mind_map, quiz, flashcards, slide_deck, data_table, infographic, video)."""
        if options is not None and not isinstance(options, dict):
            raise ValueError("`options` must be a JSON object / dict when provided.")
        opts = options or {}
        kind = artifact_type.lower().strip().replace("-", "_")
        if kind == "audio":
            return await self.create_audio_overview(
                notebook_id=notebook_id,
                episode_focus=instructions,
                language_code=language_code,
                source_ids=source_ids,
                wait=wait,
                timeout=timeout,
                progress_callback=progress_callback,
            )
        async with self._open_client() as client:
            if wait:
                await _notify_progress(
                    progress_callback,
                    10.0,
                    100.0,
                    f"Starting {kind} Studio artifact generation...",
                )
            if kind == "mind_map":
                mm = await client.artifacts.generate_mind_map(
                    notebook_id,
                    source_ids=source_ids,
                    language=language_code,
                    instructions=instructions or None,
                )
                if wait:
                    await _notify_progress(
                        progress_callback,
                        100.0,
                        100.0,
                        "Studio artifact (mind_map) ready.",
                    )
                return {
                    "notebookId": notebook_id,
                    "artifactType": "mind_map",
                    "noteId": getattr(mm, "note_id", None),
                    "mindMap": getattr(mm, "mind_map", str(mm)),
                    "engine": "rpc_bridge",
                }

            if kind in ("report", "briefing_doc", "study_guide", "blog_post"):
                from notebooklm._types.enums import ReportFormat

                fmt_key = report_format.lower().strip().replace("-", "_")
                if kind in ("briefing_doc", "study_guide", "blog_post"):
                    fmt_key = kind
                fmt_map = {
                    "briefing_doc": ReportFormat.BRIEFING_DOC,
                    "study_guide": ReportFormat.STUDY_GUIDE,
                    "blog_post": ReportFormat.BLOG_POST,
                    "concept_explanation": ReportFormat.CONCEPT_EXPLANATION,
                    "custom": ReportFormat.CUSTOM,
                }
                rfmt = fmt_map.get(fmt_key, ReportFormat.BRIEFING_DOC)
                status = await client.artifacts.generate_report(
                    notebook_id,
                    report_format=rfmt,
                    source_ids=source_ids,
                    language=language_code,
                    custom_prompt=instructions if rfmt == ReportFormat.CUSTOM else None,
                    extra_instructions=instructions if rfmt != ReportFormat.CUSTOM and instructions else None,
                )
            elif kind == "quiz":
                quiz_kwargs: dict[str, Any] = {
                    "source_ids": source_ids,
                    "instructions": instructions or None,
                }
                if opts.get("quantity") is not None or opts.get("difficulty") is not None:
                    from notebooklm._types.enums import QuizDifficulty, QuizQuantity

                    if opts.get("quantity") is not None:
                        quiz_kwargs["quantity"] = _resolve_enum_member(
                            QuizQuantity, opts["quantity"], "quantity"
                        )
                    if opts.get("difficulty") is not None:
                        quiz_kwargs["difficulty"] = _resolve_enum_member(
                            QuizDifficulty, opts["difficulty"], "difficulty"
                        )
                status = await client.artifacts.generate_quiz(notebook_id, **quiz_kwargs)
            elif kind == "flashcards":
                fc_kwargs: dict[str, Any] = {
                    "source_ids": source_ids,
                    "instructions": instructions or None,
                }
                if opts.get("quantity") is not None or opts.get("difficulty") is not None:
                    from notebooklm._types.enums import QuizDifficulty, QuizQuantity

                    if opts.get("quantity") is not None:
                        fc_kwargs["quantity"] = _resolve_enum_member(
                            QuizQuantity, opts["quantity"], "quantity"
                        )
                    if opts.get("difficulty") is not None:
                        fc_kwargs["difficulty"] = _resolve_enum_member(
                            QuizDifficulty, opts["difficulty"], "difficulty"
                        )
                status = await client.artifacts.generate_flashcards(notebook_id, **fc_kwargs)
            elif kind == "slide_deck":
                slide_kwargs: dict[str, Any] = {
                    "source_ids": source_ids,
                    "language": language_code,
                    "instructions": instructions or None,
                }
                if opts.get("slide_format") is not None or opts.get("slide_length") is not None:
                    from notebooklm._types.enums import SlideDeckFormat, SlideDeckLength

                    if opts.get("slide_format") is not None:
                        slide_kwargs["slide_format"] = _resolve_enum_member(
                            SlideDeckFormat, opts["slide_format"], "slide_format"
                        )
                    if opts.get("slide_length") is not None:
                        slide_kwargs["slide_length"] = _resolve_enum_member(
                            SlideDeckLength, opts["slide_length"], "slide_length"
                        )
                status = await client.artifacts.generate_slide_deck(notebook_id, **slide_kwargs)
            elif kind == "data_table":
                status = await client.artifacts.generate_data_table(
                    notebook_id,
                    source_ids=source_ids,
                    language=language_code,
                    instructions=instructions or None,
                )
            elif kind == "infographic":
                info_kwargs: dict[str, Any] = {
                    "source_ids": source_ids,
                    "language": language_code,
                    "instructions": instructions or None,
                }
                if (
                    opts.get("orientation") is not None
                    or opts.get("detail_level") is not None
                    or opts.get("style") is not None
                ):
                    from notebooklm._types.enums import (
                        InfographicDetail,
                        InfographicOrientation,
                        InfographicStyle,
                    )

                    if opts.get("orientation") is not None:
                        info_kwargs["orientation"] = _resolve_enum_member(
                            InfographicOrientation, opts["orientation"], "orientation"
                        )
                    if opts.get("detail_level") is not None:
                        info_kwargs["detail_level"] = _resolve_enum_member(
                            InfographicDetail, opts["detail_level"], "detail_level"
                        )
                    if opts.get("style") is not None:
                        info_kwargs["style"] = _resolve_enum_member(
                            InfographicStyle, opts["style"], "style"
                        )
                status = await client.artifacts.generate_infographic(notebook_id, **info_kwargs)
            elif kind == "video":
                vid_kwargs: dict[str, Any] = {
                    "source_ids": source_ids,
                    "language": language_code,
                    "instructions": instructions or None,
                }
                if opts.get("video_format") is not None or opts.get("video_style") is not None:
                    from notebooklm._types.enums import VideoFormat, VideoStyle

                    if opts.get("video_format") is not None:
                        vid_kwargs["video_format"] = _resolve_enum_member(
                            VideoFormat, opts["video_format"], "video_format"
                        )
                    if opts.get("video_style") is not None:
                        vid_kwargs["video_style"] = _resolve_enum_member(
                            VideoStyle, opts["video_style"], "video_style"
                        )
                if opts.get("style_prompt") is not None:
                    vid_kwargs["style_prompt"] = str(opts["style_prompt"])
                status = await client.artifacts.generate_video(notebook_id, **vid_kwargs)
            else:
                raise ValueError(
                    f"Unsupported artifact_type '{artifact_type}'. Expected one of: "
                    "'report', 'study_guide', 'briefing_doc', 'blog_post', 'mind_map', "
                    "'quiz', 'flashcards', 'slide_deck', 'data_table', 'infographic', 'video', 'audio'."
                )

            task_id = getattr(status, "task_id", "")
            if wait and task_id:
                await _notify_progress(
                    progress_callback,
                    40.0,
                    100.0,
                    f"Waiting for {kind} Studio artifact completion...",
                )
                status = await client.artifacts.wait_for_completion(
                    notebook_id,
                    task_id,
                    timeout=timeout,
                )
            if wait:
                await _notify_progress(
                    progress_callback,
                    100.0,
                    100.0,
                    f"Studio artifact ({kind}) ready.",
                )
            state_val = getattr(status, "status", None)
            return {
                "notebookId": notebook_id,
                "artifactType": kind,
                "taskId": task_id,
                "status": getattr(state_val, "name", str(state_val)).lower() if state_val else "pending",
                "url": getattr(status, "url", None),
                "error": getattr(status, "error", None),
                "engine": "rpc_bridge",
            }

    async def list_artifacts(
        self,
        notebook_id: str,
        artifact_type: str | None = None,
    ) -> dict[str, Any]:
        """List Studio artifacts inside a Gemini Notebook, optionally filtered by type."""
        type_enum = (
            _resolve_artifact_type_enum(artifact_type)
            if artifact_type and artifact_type.strip()
            else None
        )
        async with self._open_client() as client:
            if type_enum is not None:
                raw_items = await client.artifacts.list(notebook_id, artifact_type=type_enum)
            else:
                raw_items = await client.artifacts.list(notebook_id)
            items = [_serialize_artifact(item) for item in (raw_items or [])]
            return {
                "notebookId": notebook_id,
                "count": len(items),
                "artifacts": items,
                "engine": "rpc_bridge",
            }

    async def download_artifact(
        self,
        notebook_id: str,
        artifact_type: str,
        output_path: str | Path,
        artifact_id: str | None = None,
        output_format: str | None = None,
        workspace_dir: str | Path | None = None,
        overwrite: bool = False,
        progress_callback: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Download a Studio artifact inside the active workspace directory.

        Raises `OutputFileExistsError` instead of replacing a file, unless `overwrite=True`.
        """
        kind = _normalize_artifact_kind(artifact_type)
        supported_download_kinds = {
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
        if kind not in supported_download_kinds:
            raise ValueError(
                f"Unsupported artifact_type '{artifact_type}' for download. "
                f"Expected one of: {sorted(supported_download_kinds)}."
            )

        clean_aid = (
            extract_and_validate_resource_id(artifact_id, "artifact_id")
            if artifact_id
            else None
        )
        dest = validate_workspace_output_path(
            output_path,
            workspace_dir=workspace_dir,
            create_parents=True,
            overwrite=overwrite,
        )

        await _notify_progress(
            progress_callback,
            10.0,
            100.0,
            f"Preparing workspace download for {kind}...",
        )
        async with self._open_client() as client:
            await _notify_progress(
                progress_callback,
                50.0,
                100.0,
                f"Downloading {kind} artifact...",
            )
            if kind == "audio":
                saved = await client.artifacts.download_audio(
                    notebook_id, str(dest), artifact_id=clean_aid
                )
            elif kind == "video":
                saved = await client.artifacts.download_video(
                    notebook_id, str(dest), artifact_id=clean_aid
                )
            elif kind == "report":
                saved = await client.artifacts.download_report(
                    notebook_id, str(dest), artifact_id=clean_aid
                )
            elif kind == "slide_deck":
                saved = await client.artifacts.download_slide_deck(
                    notebook_id,
                    str(dest),
                    artifact_id=clean_aid,
                    output_format=output_format or "pdf",
                )
            elif kind == "data_table":
                saved = await client.artifacts.download_data_table(
                    notebook_id, str(dest), artifact_id=clean_aid
                )
            elif kind == "infographic":
                saved = await client.artifacts.download_infographic(
                    notebook_id, str(dest), artifact_id=clean_aid
                )
            elif kind == "mind_map":
                saved = await client.artifacts.download_mind_map(
                    notebook_id, str(dest), artifact_id=clean_aid
                )
            elif kind == "quiz":
                saved = await client.artifacts.download_quiz(
                    notebook_id,
                    str(dest),
                    artifact_id=clean_aid,
                    output_format=output_format or "json",
                )
            else:
                saved = await client.artifacts.download_flashcards(
                    notebook_id,
                    str(dest),
                    artifact_id=clean_aid,
                    output_format=output_format or "json",
                )

            await _notify_progress(
                progress_callback,
                100.0,
                100.0,
                f"Saved {kind} artifact to workspace.",
            )
            return {
                "status": "downloaded",
                "notebookId": notebook_id,
                "artifactType": kind,
                "artifactId": clean_aid,
                "outputPath": str(saved or dest),
                "engine": "rpc_bridge",
            }

    async def export_artifact(
        self,
        notebook_id: str,
        artifact_id: str,
        title: str = "Export",
        export_type: str = "docs",
    ) -> dict[str, Any]:
        """Export a report artifact to Google Docs or a data table artifact to Google Sheets."""
        clean_aid = extract_and_validate_resource_id(artifact_id, "artifact_id")
        etype = (export_type or "docs").strip().lower()
        async with self._open_client() as client:
            if etype in ("sheets", "sheet", "data_table", "spreadsheet"):
                normalized_type = "sheets"
                res = await client.artifacts.export_data_table(
                    notebook_id,
                    clean_aid,
                    title=title,
                )
            elif etype in ("docs", "doc", "report", "document"):
                normalized_type = "docs"
                res = await client.artifacts.export_report(
                    notebook_id,
                    clean_aid,
                    title=title,
                )
            else:
                raise ValueError(
                    f"Unsupported export_type '{export_type}'. Expected 'docs' or 'sheets'."
                )
            return {
                "status": "exported",
                "notebookId": notebook_id,
                "artifactId": clean_aid,
                "exportType": normalized_type,
                "title": title,
                "result": res,
                "engine": "rpc_bridge",
            }

    async def revise_slide(
        self,
        notebook_id: str,
        artifact_id: str,
        slide_index: int,
        prompt: str,
        wait: bool = False,
        timeout: float = 300.0,
        progress_callback: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Revise an individual slide (0-based index) inside an existing slide deck artifact."""
        clean_aid = extract_and_validate_resource_id(artifact_id, "artifact_id")
        if not isinstance(slide_index, int) or isinstance(slide_index, bool) or slide_index < 0:
            raise ValueError("`slide_index` must be a non-negative integer (0-based index).")
        cleaned_prompt = (prompt or "").strip()
        if not cleaned_prompt:
            raise ValueError("`prompt` must be a non-empty revision instruction.")

        async with self._open_client() as client:
            if wait:
                await _notify_progress(
                    progress_callback,
                    10.0,
                    100.0,
                    f"Submitting revision for slide {slide_index}...",
                )
            status = await client.artifacts.revise_slide(
                notebook_id,
                clean_aid,
                slide_index,
                cleaned_prompt,
            )
            task_id = getattr(status, "task_id", "")
            if wait and task_id:
                await _notify_progress(
                    progress_callback,
                    40.0,
                    100.0,
                    f"Waiting for slide {slide_index} revision completion...",
                )
                status = await client.artifacts.wait_for_completion(
                    notebook_id,
                    task_id,
                    timeout=timeout,
                )
            if wait:
                await _notify_progress(
                    progress_callback,
                    100.0,
                    100.0,
                    f"Slide {slide_index} revision completed.",
                )
            state_val = getattr(status, "status", None)
            return {
                "notebookId": notebook_id,
                "artifactId": clean_aid,
                "slideIndex": slide_index,
                "taskId": task_id,
                "status": getattr(state_val, "name", str(state_val)).lower() if state_val else "pending",
                "url": getattr(status, "url", None),
                "error": getattr(status, "error", None),
                "engine": "rpc_bridge",
            }

    async def delete_artifact(
        self,
        notebook_id: str,
        artifact_id: str,
    ) -> dict[str, Any]:
        """Permanently delete a Studio artifact from a Gemini Notebook."""
        clean_aid = extract_and_validate_resource_id(artifact_id, "artifact_id")
        async with self._open_client() as client:
            await client.artifacts.delete(notebook_id, clean_aid)
            return {
                "status": "deleted",
                "notebookId": notebook_id,
                "deletedArtifactId": clean_aid,
                "engine": "rpc_bridge",
            }

    async def manage_notes(
        self,
        notebook_id: str,
        action: str = "list",
        title: str = "Agent Note",
        content: str = "",
        note_id: str | None = None,
    ) -> dict[str, Any]:
        """List, get, create, update, or delete persistent notes inside a Gemini Notebook."""
        act = action.lower().strip()
        async with self._open_client() as client:
            if act == "list":
                notes = await client.notes.list(notebook_id)
                return {
                    "notebookId": notebook_id,
                    "notes": [
                        {
                            "noteId": getattr(n, "id", str(n)),
                            "title": getattr(n, "title", ""),
                            "content": getattr(n, "content", ""),
                        }
                        for n in notes
                    ],
                    "engine": "rpc_bridge",
                }
            if act == "get":
                if not note_id:
                    raise ValueError("`note_id` is required when `action == 'get'`.")
                note = await client.notes.get(notebook_id, note_id)
                return {
                    "notebookId": notebook_id,
                    "note": {
                        "noteId": getattr(note, "id", note_id),
                        "title": getattr(note, "title", ""),
                        "content": getattr(note, "content", ""),
                    },
                    "engine": "rpc_bridge",
                }
            if act == "create":
                note = await client.notes.create(notebook_id, title=title, content=content)
                return {
                    "notebookId": notebook_id,
                    "note": {
                        "noteId": getattr(note, "id", ""),
                        "title": getattr(note, "title", title),
                        "content": getattr(note, "content", content),
                    },
                    "engine": "rpc_bridge",
                }
            if act == "update":
                if not note_id:
                    raise ValueError("`note_id` is required when `action == 'update'`.")
                await client.notes.update(notebook_id, note_id, content=content, title=title)
                return {
                    "notebookId": notebook_id,
                    "noteId": note_id,
                    "status": "updated",
                    "engine": "rpc_bridge",
                }
            if act == "delete":
                if not note_id:
                    raise ValueError("`note_id` is required when `action == 'delete'`.")
                await client.notes.delete(notebook_id, note_id)
                return {
                    "notebookId": notebook_id,
                    "deletedNoteId": note_id,
                    "engine": "rpc_bridge",
                }
            raise ValueError(
                f"Unsupported note action '{action}'. Expected 'list', 'get', 'create', 'update', or 'delete'."
            )

    # -------------------------------------------------------------------------
    # Chat Management (`client.chat`: Settings, Configure, History, Export, Delete)
    # -------------------------------------------------------------------------

    @staticmethod
    def _validate_history_params(
        limit: int,
        conversation_id: str | None,
    ) -> tuple[int, str | None]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("`limit` must be a positive integer (>= 1).")
        clean_cid = (
            extract_and_validate_resource_id(conversation_id, "conversation_id")
            if conversation_id and conversation_id.strip()
            else None
        )
        return limit, clean_cid

    @staticmethod
    async def _fetch_chat_turns(
        client: Any,
        notebook_id: str,
        limit: int,
        clean_cid: str | None,
    ) -> tuple[str | None, list[dict[str, Any]]]:
        resolved_cid = clean_cid
        if resolved_cid is None and hasattr(client.chat, "get_conversation_id"):
            with suppress(Exception):
                resolved_cid = await client.chat.get_conversation_id(notebook_id)
        qa_pairs = await client.chat.get_history(
            notebook_id,
            limit=limit,
            conversation_id=resolved_cid,
        )
        turns = [
            {
                "turn": idx,
                "question": str(q),
                "answer": str(a),
            }
            for idx, (q, a) in enumerate(qa_pairs or [], start=1)
        ]
        return resolved_cid, turns

    async def get_chat_settings(self, notebook_id: str) -> dict[str, Any]:
        """Read the current chat persona/goal and response-length settings for a notebook."""
        async with self._open_client() as client:
            settings = await client.chat.get_settings(notebook_id)
            return {
                "notebookId": notebook_id,
                "settings": _serialize_chat_settings(settings),
                "engine": "rpc_bridge",
            }

    async def configure_chat(
        self,
        notebook_id: str,
        goal: str | None = None,
        response_length: str | None = None,
        custom_prompt: str | None = None,
    ) -> dict[str, Any]:
        """Configure chat persona/goal and response length with partial-update preservation."""
        from notebooklm import ChatGoal, ChatResponseLength

        cleaned_prompt = (
            custom_prompt.strip()
            if isinstance(custom_prompt, str) and custom_prompt.strip()
            else None
        )
        parsed_goal = (
            _resolve_enum_member(ChatGoal, goal, "goal")
            if goal is not None and str(goal).strip()
            else None
        )
        parsed_length = (
            _resolve_enum_member(ChatResponseLength, response_length, "response_length")
            if response_length is not None and str(response_length).strip()
            else None
        )

        if parsed_goal == ChatGoal.CUSTOM and not cleaned_prompt:
            raise ValueError("`custom_prompt` is required when `goal` is 'custom'.")
        if parsed_goal in (ChatGoal.DEFAULT, ChatGoal.LEARNING_GUIDE) and cleaned_prompt:
            raise ValueError(
                "`custom_prompt` is only supported when `goal` is 'custom' (or omitted)."
            )

        async with self._open_client() as client:
            if parsed_goal is None and parsed_length is None and cleaned_prompt is None:
                # Bare reset to defaults
                write_goal = ChatGoal.DEFAULT
                write_length = ChatResponseLength.DEFAULT
                write_prompt: str | None = None
            elif (parsed_goal is not None or cleaned_prompt is not None) and parsed_length is not None:
                # Complete block provided; no merge read needed
                write_goal = parsed_goal or ChatGoal.CUSTOM
                write_length = parsed_length
                write_prompt = cleaned_prompt if write_goal == ChatGoal.CUSTOM else None
            else:
                # Partial update: preserve the omitted field because server overwrites the full block
                current = await client.chat.get_settings(notebook_id)
                cur_goal = _resolve_enum_member(ChatGoal, getattr(current, "goal", ChatGoal.DEFAULT), "goal")
                cur_len = _resolve_enum_member(
                    ChatResponseLength,
                    getattr(current, "response_length", ChatResponseLength.DEFAULT),
                    "response_length",
                )
                cur_prompt = getattr(current, "custom_prompt", None)

                if parsed_length is not None:
                    write_goal = cur_goal
                    write_prompt = cur_prompt if cur_goal == ChatGoal.CUSTOM else None
                    write_length = parsed_length
                else:
                    write_goal = parsed_goal or ChatGoal.CUSTOM
                    write_length = cur_len
                    write_prompt = cleaned_prompt if write_goal == ChatGoal.CUSTOM else None

            await client.chat.configure(
                notebook_id,
                goal=write_goal,
                response_length=write_length,
                custom_prompt=write_prompt,
            )
            return {
                "status": "configured",
                "notebookId": notebook_id,
                "settings": {
                    "goal": write_goal.name.lower(),
                    "responseLength": write_length.name.lower(),
                    "customPrompt": write_prompt,
                },
                "engine": "rpc_bridge",
            }

    async def get_chat_history(
        self,
        notebook_id: str,
        limit: int = 100,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch Q&A conversation turns for a notebook."""
        valid_limit, clean_cid = self._validate_history_params(limit, conversation_id)
        async with self._open_client() as client:
            resolved_cid, turns = await self._fetch_chat_turns(
                client,
                notebook_id,
                valid_limit,
                clean_cid,
            )
            return {
                "notebookId": notebook_id,
                "conversationId": resolved_cid,
                "count": len(turns),
                "turns": turns,
                "engine": "rpc_bridge",
            }

    async def export_chat_markdown(
        self,
        notebook_id: str,
        limit: int = 100,
        conversation_id: str | None = None,
        output_path: str | Path | None = None,
        title: str | None = None,
        workspace_dir: str | Path | None = None,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Export chat Q&A history as Markdown, optionally writing inside the workspace.

        Raises `OutputFileExistsError` instead of replacing a file, unless `overwrite=True`.
        """
        dest: Path | None = None
        if output_path is not None and str(output_path).strip():
            dest = validate_workspace_output_path(
                output_path,
                workspace_dir=workspace_dir,
                create_parents=False,
                overwrite=overwrite,
            )
        valid_limit, clean_cid = self._validate_history_params(limit, conversation_id)

        async with self._open_client() as client:
            resolved_cid, turns = await self._fetch_chat_turns(
                client,
                notebook_id,
                valid_limit,
                clean_cid,
            )
            resolved_title = title
            if not resolved_title and hasattr(client.notebooks, "get"):
                with suppress(Exception):
                    nb = await client.notebooks.get(notebook_id)
                    nb_title = getattr(nb, "title", None)
                    if nb_title:
                        resolved_title = f"{nb_title} — Chat Transcript"

        markdown = _format_chat_markdown(
            notebook_id,
            resolved_cid,
            turns,
            title=resolved_title,
        )
        if dest is not None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(markdown, encoding="utf-8")

        result: dict[str, Any] = {
            "status": "exported",
            "notebookId": notebook_id,
            "conversationId": resolved_cid,
            "count": len(turns),
            "markdown": markdown,
            "engine": "rpc_bridge",
        }
        if dest is not None:
            result["outputPath"] = str(dest)
        return result

    async def delete_chat_conversation(
        self,
        notebook_id: str,
        conversation_id: str,
    ) -> dict[str, Any]:
        """Delete a server-side chat conversation from a notebook."""
        clean_cid = extract_and_validate_resource_id(conversation_id, "conversation_id")
        async with self._open_client() as client:
            await client.chat.delete_conversation(notebook_id, clean_cid)
            return {
                "status": "deleted",
                "notebookId": notebook_id,
                "deletedConversationId": clean_cid,
                "engine": "rpc_bridge",
            }

    # -------------------------------------------------------------------------
    # Google Drive Freshness & Resync (`client.sources`)
    # -------------------------------------------------------------------------

    async def sync_drive_sources(
        self,
        notebook_id: str,
        source_ids: list[str] | None = None,
        apply: bool = False,
        progress_callback: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Check Google Drive source freshness and optionally refresh stale sources."""
        clean_target_ids: list[str] | None = None
        if source_ids is not None:
            seen: set[str] = set()
            clean_target_ids = []
            for raw_sid in source_ids:
                sid = extract_and_validate_resource_id(str(raw_sid), "source_id")
                if sid not in seen:
                    seen.add(sid)
                    clean_target_ids.append(sid)

        async with self._open_client() as client:
            all_sources = await client.sources.list(notebook_id)
            by_id: dict[str, Any] = {
                str(getattr(s, "id", "")): s for s in (all_sources or []) if getattr(s, "id", None)
            }

            candidates: list[tuple[str, Any | None]] = []
            if clean_target_ids is not None:
                for sid in clean_target_ids:
                    candidates.append((sid, by_id.get(sid)))
            else:
                for s in all_sources or []:
                    if _is_drive_source(s):
                        sid = str(getattr(s, "id", ""))
                        if sid:
                            candidates.append((sid, s))

            results: list[dict[str, Any]] = []
            fresh_count = 0
            stale_ids: list[str] = []
            refreshed_ids: list[str] = []
            failed_count = 0
            total_candidates = len(candidates)

            if total_candidates == 0:
                await _notify_progress(
                    progress_callback,
                    0.0,
                    1.0,
                    "Checking Google Drive sources...",
                )
            else:
                await _notify_progress(
                    progress_callback,
                    0.0,
                    float(total_candidates),
                    f"Checking {total_candidates} Google Drive source(s)...",
                )

            for idx, (sid, src) in enumerate(candidates, start=1):
                if src is None:
                    failed_count += 1
                    results.append(
                        {
                            "sourceId": sid,
                            "status": "not_found",
                            "fresh": None,
                            "stale": False,
                            "refreshed": False,
                            "error": "Source not found in notebook.",
                        }
                    )
                    await _notify_progress(
                        progress_callback,
                        float(idx),
                        float(total_candidates),
                        f"Processed Drive source {sid} ({idx}/{total_candidates})",
                    )
                    continue

                meta = _serialize_source(src)
                entry: dict[str, Any] = {
                    "sourceId": meta.get("sourceId", sid),
                    "title": meta.get("title", ""),
                    "kind": meta.get("kind", "unknown"),
                    "driveDocumentId": meta.get("driveDocumentId"),
                    "fresh": None,
                    "stale": False,
                    "refreshed": False,
                }

                try:
                    is_fresh = bool(await client.sources.check_freshness(notebook_id, sid))
                except Exception as exc:  # noqa: BLE001
                    failed_count += 1
                    entry["status"] = "check_failed"
                    entry["error"] = str(exc)
                    results.append(entry)
                    await _notify_progress(
                        progress_callback,
                        float(idx),
                        float(total_candidates),
                        f"Processed Drive source {sid} ({idx}/{total_candidates})",
                    )
                    continue

                entry["fresh"] = is_fresh
                entry["stale"] = not is_fresh

                if is_fresh:
                    fresh_count += 1
                    entry["status"] = "fresh"
                    results.append(entry)
                    await _notify_progress(
                        progress_callback,
                        float(idx),
                        float(total_candidates),
                        f"Processed Drive source {sid} ({idx}/{total_candidates})",
                    )
                    continue

                stale_ids.append(sid)
                if not apply:
                    entry["status"] = "stale"
                    results.append(entry)
                    await _notify_progress(
                        progress_callback,
                        float(idx),
                        float(total_candidates),
                        f"Processed Drive source {sid} ({idx}/{total_candidates})",
                    )
                    continue

                try:
                    await client.sources.refresh(notebook_id, sid)
                    entry["refreshed"] = True
                    entry["status"] = "refreshed"
                    refreshed_ids.append(sid)
                except Exception as exc:  # noqa: BLE001
                    failed_count += 1
                    entry["status"] = "refresh_failed"
                    entry["error"] = str(exc)
                results.append(entry)
                await _notify_progress(
                    progress_callback,
                    float(idx),
                    float(total_candidates),
                    f"Processed Drive source {sid} ({idx}/{total_candidates})",
                )

            if total_candidates == 0:
                await _notify_progress(
                    progress_callback,
                    1.0,
                    1.0,
                    "No Google Drive sources found.",
                )

        if not apply:
            overall_status = "preview"
        elif failed_count > 0 and not refreshed_ids:
            overall_status = "error"
        elif failed_count > 0:
            overall_status = "partial"
        elif refreshed_ids:
            overall_status = "synced"
        else:
            overall_status = "up_to_date"

        payload: dict[str, Any] = {
            "status": overall_status,
            "mode": "apply" if apply else "preview",
            "apply": apply,
            "notebookId": notebook_id,
            "checkedCount": len(results),
            "freshCount": fresh_count,
            "staleCount": len(stale_ids),
            "refreshedCount": len(refreshed_ids),
            "failedCount": failed_count,
            "staleSourceIds": stale_ids,
            "refreshedSourceIds": refreshed_ids,
            "sources": results,
            "engine": "rpc_bridge",
        }
        if not apply and stale_ids:
            payload["message"] = (
                f"Found {len(stale_ids)} stale Google Drive source(s). "
                "Re-run with `apply=True` (or `--apply`) to refresh them."
            )
        return payload
