"""Official Google Gemini Notebook API v1 REST Client (Consumer Public Preview).

Implements the official REST API documented at:
- https://developers.google.com/notebook/docs
- https://developers.google.com/notebook/docs/reference/rest/v1/notebooks
- https://developers.google.com/notebook/docs/reference/rest/v1/notebooks.sources

Uses OAuth 2.0 Application Default Credentials (ADC) with automatic 50-minute token
caching and single transparent refresh-and-retry on HTTP 401.
"""

from __future__ import annotations

import asyncio
import mimetypes
import os
import re
import shutil
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from agy_gemini_notebook.config import (
    PluginConfig,
    clear_adc_token_cache,
    extract_and_validate_resource_id,
    validate_gcp_project_id,
    validate_workspace_file_path,
)
from agy_gemini_notebook.engines._http_retry import (
    MAX_PAGINATION_PAGES,
    MAX_RATE_LIMIT_RETRIES,
    compute_rate_limit_delay,
)
from agy_gemini_notebook.engines.gcp_enterprise_rest import EXT_MIME_OVERRIDES

NOTEBOOK_V1_BASE_URL = "https://notebook.googleapis.com/v1"
NOTEBOOK_V1_UPLOAD_BASE_URL = "https://notebook.googleapis.com/upload/v1"
NOTEBOOK_WEB_INITIALIZE_URL = "https://notebook.google.com/"
NOTEBOOK_OAUTH_SCOPES = (
    "https://www.googleapis.com/auth/cloud-platform,"
    "https://www.googleapis.com/auth/notebook"
)
MAX_CONSUMER_UPLOAD_BYTES = 200 * 1024 * 1024  # 200 MiB official Notebook v1 limit
UPLOAD_CHUNK_BYTES = 8 * 1024 * 1024  # 8 MiB streaming chunk size
MAX_INLINE_TEXT_BYTES = 1_000_000  # 1 MB inline text_content limit


class GoogleNotebookV1Error(RuntimeError):
    """Structured error raised when `notebook.googleapis.com/v1` returns an API error."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str = "api_error",
        remediation: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.remediation = remediation


class UnsupportedOfficialOperationError(NotImplementedError):
    """Raised when an operation is not yet exposed by `notebook.googleapis.com/v1`."""

    def __init__(self, operation: str, roadmap_note: str) -> None:
        super().__init__(f"{operation}: {roadmap_note}")
        self.operation = operation
        self.roadmap_note = roadmap_note


def _safe_segment(raw_value: str, field_name: str = "resource_id") -> str:
    """Validate a REST URL path segment and return its URL-encoded form."""
    cleaned = extract_and_validate_resource_id(raw_value, field_name)
    return quote(cleaned, safe="")


def _sanitize_header_filename(name: str) -> str:
    """Strip CR/LF control characters from upload display names."""
    cleaned = re.sub(r"[\r\n\x00-\x1f]+", " ", name).strip()
    return cleaned or "workspace-file"


def _validate_upload_url(upload_url: str) -> str:
    """Ensure the resumable `X-Goog-Upload-URL` targets `https://notebook.googleapis.com`."""
    raw = (upload_url or "").strip()
    if not raw or any(ch in raw for ch in ("\r", "\n")):
        raise ValueError("Invalid or empty `X-Goog-Upload-URL` returned by upload session start.")
    parsed = urlparse(raw)
    if parsed.scheme != "https" or parsed.hostname != "notebook.googleapis.com":
        raise ValueError(
            f"Refusing untrusted resumable upload URL host {parsed.hostname!r}; "
            "expected 'https://notebook.googleapis.com'."
        )
    return raw


def _derive_kind_from_mime(mime_type: str | None) -> str:
    """Map an API `mimeType` to a short UI-friendly source kind."""
    mime = (mime_type or "").lower()
    if "pdf" in mime:
        return "pdf"
    if "markdown" in mime:
        return "markdown"
    if "html" in mime:
        return "web"
    if "youtube" in mime or "video" in mime:
        return "youtube"
    if mime.startswith("audio/"):
        return "audio"
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("text/"):
        return "text"
    return "document"


def _normalize_v1_notebook(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a `v1.Notebook` JSON object to the plugin's shared schema."""
    name = str(raw.get("name") or "")
    notebook_id = extract_and_validate_resource_id(name, "notebook_id") if name else ""
    title = raw.get("displayName") or raw.get("display_name") or notebook_id or "Untitled Notebook"
    return {
        **raw,
        "notebookId": notebook_id,
        "name": name or f"notebooks/{notebook_id}",
        "title": title,
        "displayName": title,
        "engine": "google_notebook_v1",
        "compliance_status": "official_google_api_preview",
    }


def _normalize_v1_source(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a `v1.Source` JSON object to the plugin's shared schema."""
    name = str(raw.get("name") or "")
    source_id = extract_and_validate_resource_id(name, "source_id") if name else ""
    title = raw.get("displayName") or raw.get("display_name") or source_id or "Untitled Source"
    state = str(raw.get("state") or "ACTIVE").upper()
    status_map = {
        "ACTIVE": "ready",
        "PROCESSING": "processing",
        "FAILED": "failed",
        "DELETING": "deleting",
    }
    mime_type = raw.get("mimeType") or raw.get("mime_type")
    web_content = raw.get("webContent") or raw.get("web_content") or {}
    return {
        **raw,
        "sourceId": source_id,
        "name": name,
        "title": title,
        "displayName": title,
        "state": state,
        "status": status_map.get(state, state.lower()),
        "mimeType": mime_type,
        "kind": _derive_kind_from_mime(mime_type),
        "url": web_content.get("url") if isinstance(web_content, dict) else None,
        "engine": "google_notebook_v1",
        "compliance_status": "official_google_api_preview",
    }


class GoogleNotebookV1Client:
    """Async client for the official Google Gemini Notebook API v1 (`notebook.googleapis.com`)."""

    def __init__(
        self,
        config: PluginConfig | None = None,
        project_id: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config or PluginConfig()
        raw_project = project_id if project_id is not None else self.config.gcp_project_id
        self.project_id = validate_gcp_project_id(raw_project)
        self._transport = transport

    @property
    def is_configured(self) -> bool:
        """Return True when a GCP project ID is set for `x-goog-user-project` quota billing."""
        return bool(self.project_id)

    def is_ready(self) -> bool:
        """Return True when both a GCP project ID and ADC/OAuth token are available."""
        return bool(self.project_id) and self.config.has_notebook_v1_token()

    def _client(self, timeout: float = 30.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout, transport=self._transport)

    def _require_project_id(self) -> str:
        if not self.project_id:
            raise GoogleNotebookV1Error(
                "A Google Cloud project ID (`GCP_PROJECT_ID` or `NOTEBOOK_API_PROJECT_ID`) is "
                "required for the official Gemini Notebook API v1.",
                code="project_not_configured",
                remediation=(
                    "Set `GCP_PROJECT_ID` (or pass `--project <PROJECT_ID>` to "
                    "`agy-gemini-notebook login --official-api`)."
                ),
            )
        return self.project_id

    def _auth_headers(
        self,
        *,
        force_refresh: bool = False,
        extra: dict[str, str] | None = None,
    ) -> dict[str, str]:
        project_id = self._require_project_id()
        try:
            token = self.config.get_notebook_v1_token(force_refresh=force_refresh)
        except RuntimeError as exc:
            raise GoogleNotebookV1Error(
                str(exc),
                status_code=401,
                code="auth_required",
                remediation=(
                    "Run `agy-gemini-notebook login --official-api --project "
                    f"{project_id}` or `gcloud auth application-default login "
                    f"--scopes='{NOTEBOOK_OAUTH_SCOPES}'`."
                ),
            ) from exc
        headers = {
            "Authorization": f"Bearer {token}",
            "x-goog-user-project": project_id,
            "Content-Type": "application/json",
        }
        if extra:
            headers.update(extra)
        return headers

    def _raise_for_api_error(self, resp: httpx.Response) -> None:
        if resp.is_success:
            return
        status = resp.status_code
        body_text = ""
        api_reason = ""
        with suppress(Exception):
            payload = resp.json()
            err = payload.get("error", {}) if isinstance(payload, dict) else {}
            body_text = str(err.get("message") or "")
            details = err.get("details") or []
            if isinstance(details, list):
                for detail in details:
                    if isinstance(detail, dict) and detail.get("reason"):
                        api_reason = str(detail["reason"])
                        break
        if not body_text:
            body_text = resp.text[:400]

        upper_combined = f"{api_reason} {body_text}".upper()
        if status == 403 and "WORKSPACE_ACCOUNT_NOT_SUPPORTED" in upper_combined:
            raise GoogleNotebookV1Error(
                f"Official Gemini Notebook API v1 returned 403 WORKSPACE_ACCOUNT_NOT_SUPPORTED: {body_text}",
                status_code=403,
                code="workspace_account_not_supported",
                remediation=(
                    "During Public Preview, `notebook.googleapis.com/v1` only supports personal "
                    "Google Accounts. For Google Workspace / Enterprise accounts, configure Engine 1b "
                    "(`GCP_PROJECT_NUMBER` for `discoveryengine.googleapis.com/v1alpha`) or authenticate "
                    "ADC with a personal Google Account."
                ),
            )
        if status == 404:
            raise GoogleNotebookV1Error(
                f"Official Gemini Notebook API v1 returned 404 NOT_FOUND: {body_text}",
                status_code=404,
                code="account_not_initialized_or_not_found",
                remediation=(
                    "Verify the notebook/source ID exists and ensure this personal Google Account has "
                    f"signed in to {NOTEBOOK_WEB_INITIALIZE_URL} at least once (required in Public Preview)."
                ),
            )
        if status == 429:
            raise GoogleNotebookV1Error(
                f"Official Gemini Notebook API v1 rate limit exceeded (HTTP 429): {body_text}",
                status_code=429,
                code="rate_limited",
                remediation=(
                    "Wait briefly and retry. Google's Gemini Notebook API enforces a quota "
                    "of roughly 20 requests per minute during Public Preview."
                ),
            )
        if status == 401:
            raise GoogleNotebookV1Error(
                f"Official Gemini Notebook API v1 authentication expired or invalid (401): {body_text}",
                status_code=401,
                code="auth_required",
                remediation=(
                    "Run `agy-gemini-notebook login --official-api` to refresh Google Cloud ADC "
                    f"credentials with scopes `{NOTEBOOK_OAUTH_SCOPES}`."
                ),
            )
        raise GoogleNotebookV1Error(
            f"Official Gemini Notebook API v1 error (HTTP {status}): {body_text}",
            status_code=status,
            code="api_error",
        )

    async def _request(
        self,
        method: str,
        url: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
        include_auth: bool = True,
        timeout: float = 30.0,
    ) -> httpx.Response:
        auth_retried = False
        force_refresh_next = False
        rate_limit_retries = 0
        async with self._client(timeout=timeout) as client:
            while True:
                req_headers = (
                    self._auth_headers(force_refresh=force_refresh_next, extra=headers)
                    if include_auth
                    else dict(headers or {})
                )
                force_refresh_next = False
                resp = await client.request(
                    method,
                    url,
                    json=json_body,
                    params=params,
                    headers=req_headers,
                    content=content,
                )
                if resp.status_code == 401 and include_auth and not auth_retried:
                    auth_retried = True
                    force_refresh_next = True
                    continue
                if resp.status_code == 429 and rate_limit_retries < MAX_RATE_LIMIT_RETRIES:
                    delay = compute_rate_limit_delay(
                        resp.headers.get("Retry-After"),
                        rate_limit_retries,
                    )
                    rate_limit_retries += 1
                    await asyncio.sleep(delay)
                    continue
                self._raise_for_api_error(resp)
                return resp

    async def list_notebooks(
        self,
        page_size: int = 25,
        page_token: str | None = None,
        owner_only: bool = False,
        *,
        max_results: int | None = None,
    ) -> list[dict[str, Any]]:
        """List accessible notebooks via `GET /v1/notebooks`, following `nextPageToken`."""
        clamped_size = max(1, min(100, int(page_size)))
        notebooks: list[dict[str, Any]] = []
        current_token = page_token
        seen_tokens: set[str] = {page_token} if page_token else set()

        for _ in range(MAX_PAGINATION_PAGES):
            params: dict[str, Any] = {"pageSize": clamped_size}
            if current_token:
                params["pageToken"] = current_token
            if owner_only:
                params["filter"] = "notebook.is_owner = true"
            resp = await self._request("GET", f"{NOTEBOOK_V1_BASE_URL}/notebooks", params=params)
            data = resp.json()
            if not isinstance(data, dict):
                break
            raw_items = data.get("notebooks", []) or []
            for nb in raw_items:
                if isinstance(nb, dict):
                    notebooks.append(_normalize_v1_notebook(nb))
            if max_results is not None and len(notebooks) >= max_results:
                return notebooks[:max_results]
            next_token = str(data.get("nextPageToken") or "").strip()
            if not next_token or next_token in seen_tokens:
                break
            seen_tokens.add(next_token)
            current_token = next_token
        return notebooks

    async def list_sources(self, notebook_id: str, page_size: int = 100) -> list[dict[str, Any]]:
        """List all sources in a notebook via `GET /v1/notebooks/{id}/sources`."""
        nb_seg = _safe_segment(notebook_id, "notebook_id")
        clamped_size = max(1, min(100, int(page_size)))
        sources: list[dict[str, Any]] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()

        for _ in range(MAX_PAGINATION_PAGES):
            params: dict[str, Any] = {"pageSize": clamped_size}
            if page_token:
                params["pageToken"] = page_token
            resp = await self._request(
                "GET",
                f"{NOTEBOOK_V1_BASE_URL}/notebooks/{nb_seg}/sources",
                params=params,
            )
            data = resp.json()
            if not isinstance(data, dict):
                break
            for item in data.get("sources", []) or []:
                if isinstance(item, dict):
                    sources.append(_normalize_v1_source(item))
            next_token = str(data.get("nextPageToken") or "").strip()
            if not next_token or next_token in seen_tokens:
                break
            seen_tokens.add(next_token)
            page_token = next_token
        return sources

    async def get_source(self, notebook_id: str, source_id: str) -> dict[str, Any]:
        """Get metadata and processing state for a single source."""
        nb_seg = _safe_segment(notebook_id, "notebook_id")
        src_seg = _safe_segment(source_id, "source_id")
        resp = await self._request(
            "GET",
            f"{NOTEBOOK_V1_BASE_URL}/notebooks/{nb_seg}/sources/{src_seg}",
        )
        return _normalize_v1_source(resp.json())

    async def get_notebook(
        self,
        notebook_id: str,
        include_sources: bool = True,
    ) -> dict[str, Any]:
        """Get notebook metadata and normalized source list concurrently."""
        nb_seg = _safe_segment(notebook_id, "notebook_id")
        if include_sources:
            nb_resp, sources = await asyncio.gather(
                self._request("GET", f"{NOTEBOOK_V1_BASE_URL}/notebooks/{nb_seg}"),
                self.list_sources(notebook_id),
            )
        else:
            nb_resp = await self._request("GET", f"{NOTEBOOK_V1_BASE_URL}/notebooks/{nb_seg}")
            sources = []

        normalized = _normalize_v1_notebook(nb_resp.json())
        normalized["sources"] = sources
        normalized["sourcesCount"] = len(sources)
        return normalized

    async def create_notebook(self, title: str) -> dict[str, Any]:
        """Create a new persistent notebook via `POST /v1/notebooks`."""
        resp = await self._request(
            "POST",
            f"{NOTEBOOK_V1_BASE_URL}/notebooks",
            json_body={"display_name": title},
        )
        return _normalize_v1_notebook(resp.json())

    async def rename_notebook(self, notebook_id: str, new_title: str) -> dict[str, Any]:
        """Rename a notebook via `PATCH /v1/notebooks/{id}?updateMask=display_name`."""
        nb_seg = _safe_segment(notebook_id, "notebook_id")
        resp = await self._request(
            "PATCH",
            f"{NOTEBOOK_V1_BASE_URL}/notebooks/{nb_seg}",
            params={"updateMask": "display_name"},
            json_body={"display_name": new_title},
        )
        return _normalize_v1_notebook(resp.json())

    async def wait_for_source_ready(
        self,
        notebook_id: str,
        source_id: str,
        timeout: float = 120.0,
        poll_interval: float = 2.0,
    ) -> dict[str, Any]:
        """Poll `notebooks.sources.get` until source processing finishes."""
        deadline = time.monotonic() + timeout
        while True:
            src = await self.get_source(notebook_id, source_id)
            if src.get("state") != "PROCESSING":
                return src
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for source {source_id!r} in notebook {notebook_id!r} "
                    "to leave PROCESSING state."
                )
            await asyncio.sleep(poll_interval)

    async def add_source(
        self,
        notebook_id: str,
        source_type: str,
        value: str,
        title: str = "Workspace Source",
        mime_type: str | None = None,
        wait: bool = False,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        """Add inline text/Markdown, a web URL, or a YouTube video to a notebook."""
        nb_seg = _safe_segment(notebook_id, "notebook_id")
        kind = (source_type or "").strip().lower()
        if kind == "gdrive":
            raise UnsupportedOfficialOperationError(
                "add_source:gdrive",
                "Google Drive URL ingestion is on the notebook.googleapis.com/v1 roadmap.",
            )
        if kind == "text":
            encoded_len = len(value.encode("utf-8"))
            if encoded_len > MAX_INLINE_TEXT_BYTES:
                raise ValueError(
                    f"Inline text content exceeds the 1 MB API limit ({encoded_len} bytes). "
                    "Save as a local file and upload via `notebook_sync_files` instead."
                )
            payload: dict[str, Any] = {
                "display_name": title,
                "mime_type": mime_type or "text/markdown",
                "text_content": {"content": value},
            }
        elif kind == "web":
            payload = {
                "display_name": title,
                "web_content": {"url": value},
            }
        elif kind == "youtube":
            payload = {"web_content": {"url": value}}
            if title and title != "Workspace Source":
                payload["display_name"] = title
        else:
            raise ValueError(
                f"Unsupported source_type {source_type!r}. Expected 'text', 'web', 'youtube', or 'gdrive'."
            )

        resp = await self._request(
            "POST",
            f"{NOTEBOOK_V1_BASE_URL}/notebooks/{nb_seg}/sources",
            json_body=payload,
            timeout=60.0,
        )
        created = _normalize_v1_source(resp.json())
        if wait and created.get("sourceId") and created.get("state") == "PROCESSING":
            return await self.wait_for_source_ready(
                notebook_id=notebook_id,
                source_id=str(created["sourceId"]),
                timeout=timeout,
            )
        return created

    async def upload_file_source(
        self,
        notebook_id: str,
        file_path: str | Path,
        display_name: str | None = None,
        wait: bool = False,
        timeout: float = 180.0,
        workspace_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        """Upload a local workspace file (up to 200 MiB) using Google's 2-step Resumable Upload."""
        path = validate_workspace_file_path(file_path, workspace_dir=workspace_dir)
        file_size = path.stat().st_size
        if file_size <= 0:
            raise ValueError(f"Cannot upload empty file: {path}")
        if file_size > MAX_CONSUMER_UPLOAD_BYTES:
            raise ValueError(
                f"File {path.name!r} is {file_size} bytes, exceeding the 200 MiB "
                "official Gemini Notebook API upload limit."
            )

        ext = path.suffix.lower()
        mime = (
            EXT_MIME_OVERRIDES.get(ext)
            or mimetypes.guess_type(path.name)[0]
            or "application/octet-stream"
        )
        safe_name = _sanitize_header_filename(display_name or path.name)
        nb_seg = _safe_segment(notebook_id, "notebook_id")

        # Step 1: Start resumable upload session (metadata + auth headers)
        start_url = f"{NOTEBOOK_V1_UPLOAD_BASE_URL}/notebooks/{nb_seg}/sources:upload"
        start_resp = await self._request(
            "POST",
            start_url,
            params={"uploadType": "media", "source.displayName": safe_name},
            headers={
                "X-Goog-Upload-Protocol": "resumable",
                "X-Goog-Upload-Command": "start",
                "X-Goog-Upload-Header-Content-Length": str(file_size),
                "X-Goog-Upload-Header-Content-Type": mime,
                "Content-Type": mime,
            },
            timeout=30.0,
        )
        upload_url = _validate_upload_url(start_resp.headers.get("X-Goog-Upload-URL", ""))

        # Step 2: Stream chunks to the pre-authorized session URL WITHOUT Bearer Authorization
        final_resp: httpx.Response | None = None
        with path.open("rb") as fh:
            offset = 0
            while offset < file_size:
                chunk = fh.read(UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                is_last = (offset + len(chunk)) >= file_size
                cmd = "upload, finalize" if is_last else "upload"
                final_resp = await self._request(
                    "POST",
                    upload_url,
                    headers={
                        "X-Goog-Upload-Command": cmd,
                        "X-Goog-Upload-Offset": str(offset),
                        "Content-Type": mime,
                    },
                    content=chunk,
                    include_auth=False,
                    timeout=120.0,
                )
                offset += len(chunk)

        if final_resp is None:
            raise GoogleNotebookV1Error("Resumable upload produced no response.", code="upload_failed")

        created = _normalize_v1_source(final_resp.json())
        if wait and created.get("sourceId") and created.get("state") == "PROCESSING":
            return await self.wait_for_source_ready(
                notebook_id=notebook_id,
                source_id=str(created["sourceId"]),
                timeout=timeout,
            )
        return created


_OAUTH_URL_RE = re.compile(
    r"https://accounts\.google\.com/[^\s\"'<>]+|https://[^\s\"'<>]*oauth[^\s\"'<>]*",
    re.IGNORECASE,
)


async def _drain_stream_to_prompt(
    stream: asyncio.StreamReader | None,
    chunks: list[bytes],
    prompt_stream: Any,
) -> None:
    """Stream subprocess output chunks immediately so headless OAuth URLs appear before stdin."""
    if stream is None:
        return
    while True:
        chunk = await stream.read(256)
        if not chunk:
            break
        chunks.append(chunk)
        if prompt_stream is not None:
            with suppress(Exception):
                prompt_stream.write(chunk.decode("utf-8", errors="replace"))
                prompt_stream.flush()


async def _spawn_gcloud_async(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
    """Spawn `gcloud` asynchronously, falling back to `shutil.which` on Windows for `.cmd`."""
    try:
        return await asyncio.create_subprocess_exec("gcloud", *args, **kwargs)
    except FileNotFoundError:
        if os.name == "nt":
            which_gcloud = shutil.which("gcloud")
            if which_gcloud:
                return await asyncio.create_subprocess_exec(which_gcloud, *args, **kwargs)
        raise


async def official_api_login(
    project_id: str | None = None,
    no_launch_browser: bool = False,
    enable_service: bool = True,
    *,
    interactive_stdin: bool | None = None,
    prompt_stream: Any = None,
) -> dict[str, Any]:
    """Authenticate Application Default Credentials for the official Gemini Notebook API v1."""
    cfg = PluginConfig()
    effective_project = validate_gcp_project_id(project_id or cfg.gcp_project_id)

    service_enabled: bool | None = None
    if effective_project and enable_service:
        proc_enable = await _spawn_gcloud_async(
            "services",
            "enable",
            "notebook.googleapis.com",
            "--project",
            effective_project,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await proc_enable.communicate()
        service_enabled = proc_enable.returncode == 0

    gcloud_args = [
        "auth",
        "application-default",
        "login",
        f"--scopes={NOTEBOOK_OAUTH_SCOPES}",
    ]
    if no_launch_browser:
        gcloud_args.append("--no-launch-browser")

    oauth_url: str | None = None
    is_interactive = False
    if no_launch_browser:
        stream_out = prompt_stream if prompt_stream is not None else sys.stderr
        is_interactive = (
            interactive_stdin
            if interactive_stdin is not None
            else bool(
                sys.stdin is not None
                and not getattr(sys.stdin, "closed", True)
                and hasattr(sys.stdin, "isatty")
                and sys.stdin.isatty()
            )
        )
        sub_env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        proc = await _spawn_gcloud_async(
            *gcloud_args,
            stdin=None if is_interactive else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=sub_env,
        )
        proc_stdout = getattr(proc, "stdout", None)
        proc_stderr = getattr(proc, "stderr", None)
        if proc_stdout is None and proc_stderr is None:
            stdout_b, stderr_b = await proc.communicate()
        else:
            out_chunks: list[bytes] = []
            err_chunks: list[bytes] = []
            await asyncio.gather(
                _drain_stream_to_prompt(proc_stdout, out_chunks, stream_out),
                _drain_stream_to_prompt(proc_stderr, err_chunks, stream_out),
                proc.wait(),
            )
            stdout_b = b"".join(out_chunks)
            stderr_b = b"".join(err_chunks)
    else:
        proc = await _spawn_gcloud_async(
            *gcloud_args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_b, stderr_b = await proc.communicate()

    out_txt = stdout_b.decode("utf-8", errors="replace").strip()
    err_txt = stderr_b.decode("utf-8", errors="replace").strip()
    combined = "\n".join(part for part in (out_txt, err_txt) if part)
    match = _OAUTH_URL_RE.search(combined)
    if match:
        oauth_url = match.group(0)

    clear_adc_token_cache()
    if proc.returncode != 0:
        failure: dict[str, Any] = {
            "status": "login_failed",
            "authenticated": False,
            "engine": "google_notebook_v1",
            "compliance_status": "official_google_api_preview",
            "project_id": effective_project,
            "return_code": proc.returncode,
            "error": err_txt or out_txt or "`gcloud auth application-default login` failed.",
        }
        if oauth_url:
            failure["oauth_url"] = oauth_url
        if no_launch_browser and not is_interactive:
            failure["remediation"] = (
                "Open the `oauth_url` or run `agy-gemini-notebook login --official-api "
                "--no-launch-browser` in an interactive terminal to enter the verification code."
            )
        return failure

    refreshed_cfg = PluginConfig(gcp_project_id=effective_project)
    token_ok = refreshed_cfg.has_notebook_v1_token()
    result: dict[str, Any] = {
        "status": "authenticated" if token_ok else "login_incomplete",
        "authenticated": token_ok,
        "engine": "google_notebook_v1",
        "auth_method": "gcloud_adc_oauth2",
        "compliance_status": "official_google_api_preview",
        "project_id": effective_project,
        "service_enabled": service_enabled,
        "scopes": NOTEBOOK_OAUTH_SCOPES.split(","),
        "output": out_txt or err_txt,
        "preview_onboarding_note": (
            f"Ensure your personal Google Account has signed in to {NOTEBOOK_WEB_INITIALIZE_URL} "
            "at least once before creating notebooks via v1."
        ),
    }
    if oauth_url:
        result["oauth_url"] = oauth_url
    return result
