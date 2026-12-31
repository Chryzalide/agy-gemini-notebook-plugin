"""Official Google Cloud Discovery Engine v1alpha Notebooks REST Client.

Implements the official NotebookLM Enterprise API documented at:
- https://docs.cloud.google.com/gemini/enterprise/notebooklm-enterprise/docs/api-notebooks
- https://docs.cloud.google.com/gemini/enterprise/notebooklm-enterprise/docs/api-notebooks-sources
- https://docs.cloud.google.com/gemini/enterprise/docs/reference/rest/v1alpha/projects.locations.notebooks
"""

from __future__ import annotations

import asyncio
import mimetypes
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from agy_gemini_notebook.config import (
    NotebookNotFoundError,
    PluginConfig,
    extract_and_validate_resource_id,
    validate_gcp_endpoint_location,
    validate_gcp_location,
    validate_gcp_project_number,
    validate_workspace_file_path,
)
from agy_gemini_notebook.engines._http_retry import (
    MAX_PAGINATION_PAGES,
    MAX_RATE_LIMIT_RETRIES,
    compute_rate_limit_delay,
)

MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MiB safety limit for in-memory upload


def _safe_segment(raw_value: str, field_name: str = "resource_id") -> str:
    """Validate a REST URL path segment and return its URL-encoded form."""
    cleaned = extract_and_validate_resource_id(raw_value, field_name)
    return quote(cleaned, safe="")


def _extract_enterprise_source_id(raw_src: Any) -> str | None:
    """Extract and validate a bare source ID from a Discovery Engine `Source` entry."""
    if not isinstance(raw_src, dict):
        return None
    candidate: Any = None
    raw_sid = raw_src.get("sourceId")
    if isinstance(raw_sid, dict):
        candidate = raw_sid.get("id")
    elif raw_sid is not None:
        candidate = raw_sid
    if candidate is None and raw_src.get("name"):
        candidate = str(raw_src["name"]).rsplit("/", 1)[-1]
    if candidate is None:
        return None
    text = str(candidate).strip()
    if not text:
        return None
    return extract_and_validate_resource_id(text, "source_id")


def _raise_for_notebook_response(resp: httpx.Response, notebook_id: str | None = None) -> None:
    """Translate HTTP 404 responses on notebook endpoints into `NotebookNotFoundError`."""
    if resp.status_code == 404 and notebook_id:
        raise NotebookNotFoundError(
            f"Notebook {notebook_id!r} was not found in Google Cloud Discovery Engine "
            "(HTTP 404); it may have been deleted.",
            notebook_id=notebook_id,
            engine="gcp_enterprise_rest",
        )
    resp.raise_for_status()

# Supported MIME types for official `sources:uploadFile` endpoint
EXT_MIME_OVERRIDES: dict[str, str] = {
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}


class GcpNotebookEnterpriseClient:
    """Async client for the official Google Cloud Discovery Engine v1alpha Notebooks API."""

    def __init__(
        self,
        config: PluginConfig | None = None,
        project_number: str | None = None,
        location: str | None = None,
        endpoint_location: str | None = None,
        engine_id: str | None = None,
        enable_interact_sources: bool | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config or PluginConfig()
        raw_project = project_number or self.config.gcp_project_number
        self.project_number = validate_gcp_project_number(raw_project)
        self.location = validate_gcp_location(location or self.config.gcp_location)
        self.endpoint_location = validate_gcp_endpoint_location(
            endpoint_location or self.config.gcp_endpoint_location
        )
        raw_engine = engine_id or self.config.gcp_engine_id
        self.engine_id = (
            extract_and_validate_resource_id(raw_engine, "gcp_engine_id")
            if raw_engine and raw_engine.strip()
            else None
        )
        self.enable_interact_sources = bool(
            enable_interact_sources
            if enable_interact_sources is not None
            else self.config.gcp_enable_interact_sources
        )
        self._transport = transport

    def _client(self, timeout: float = 30.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout, transport=self._transport)

    def _require_project(self) -> str:
        if not self.project_number:
            raise ValueError(
                "GCP_PROJECT_NUMBER is required for the official Google Cloud Notebooks API. "
                "Set the GCP_PROJECT_NUMBER environment variable or configure it in .agents/notebook.json."
            )
        return _safe_segment(self.project_number, "gcp_project_number")

    @property
    def base_url(self) -> str:
        project = self._require_project()
        loc = quote(validate_gcp_location(self.location), safe="")
        ep_loc = validate_gcp_endpoint_location(self.endpoint_location)
        return (
            f"https://{ep_loc}-discoveryengine.googleapis.com"
            f"/v1alpha/projects/{project}/locations/{loc}"
        )

    @property
    def upload_base_url(self) -> str:
        project = self._require_project()
        loc = quote(validate_gcp_location(self.location), safe="")
        ep_loc = validate_gcp_endpoint_location(self.endpoint_location)
        return (
            f"https://{ep_loc}-discoveryengine.googleapis.com"
            f"/upload/v1alpha/projects/{project}/locations/{loc}"
        )

    def _headers(
        self,
        extra: dict[str, str] | None = None,
        *,
        force_refresh: bool = False,
    ) -> dict[str, str]:
        token = self.config.get_gcloud_token(force_refresh=force_refresh)
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        if extra:
            headers.update(extra)
        return headers

    async def _request(
        self,
        method: str,
        url: str,
        *,
        notebook_id: str | None = None,
        timeout: float = 30.0,
        extra_headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        content: bytes | None = None,
    ) -> httpx.Response:
        auth_retried = False
        force_refresh_next = False
        rate_limit_retries = 0
        async with self._client(timeout=timeout) as client:
            while True:
                req_headers = self._headers(extra=extra_headers, force_refresh=force_refresh_next)
                force_refresh_next = False
                resp = await client.request(
                    method,
                    url,
                    headers=req_headers,
                    json=json_body,
                    params=params,
                    content=content,
                )
                if resp.status_code == 401 and not auth_retried:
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
                _raise_for_notebook_response(resp, notebook_id)
                return resp

    # -------------------------------------------------------------------------
    # Notebooks CRUD & Sharing (`projects.locations.notebooks`)
    # -------------------------------------------------------------------------

    async def create_notebook(self, title: str) -> dict[str, Any]:
        """Create a new Gemini Notebook (`POST .../notebooks`)."""
        url = f"{self.base_url}/notebooks"
        resp = await self._request("POST", url, json_body={"title": title}, timeout=30.0)
        return resp.json()

    async def get_notebook(self, notebook_id: str) -> dict[str, Any]:
        """Get a Gemini Notebook and its sources (`GET .../notebooks/{notebookId}`)."""
        safe_nb = _safe_segment(notebook_id, "notebook_id")
        url = f"{self.base_url}/notebooks/{safe_nb}"
        resp = await self._request("GET", url, notebook_id=notebook_id, timeout=30.0)
        return resp.json()

    async def list_recently_viewed(
        self,
        page_size: int = 50,
        page_token: str | None = None,
        *,
        max_results: int | None = None,
    ) -> list[dict[str, Any]]:
        """List recently viewed notebooks (`GET .../notebooks:listRecentlyViewed`), following `nextPageToken`."""
        url = f"{self.base_url}/notebooks:listRecentlyViewed"
        notebooks: list[dict[str, Any]] = []
        current_token = page_token
        seen_tokens: set[str] = {page_token} if page_token else set()

        for _ in range(MAX_PAGINATION_PAGES):
            params: dict[str, Any] = {"pageSize": page_size}
            if current_token:
                params["pageToken"] = current_token
            resp = await self._request("GET", url, params=params, timeout=30.0)
            data = resp.json()
            if not isinstance(data, dict):
                break
            notebooks.extend(data.get("notebooks", []) or [])
            if max_results is not None and len(notebooks) >= max_results:
                return notebooks[:max_results]
            next_token = str(data.get("nextPageToken") or "").strip()
            if not next_token or next_token in seen_tokens:
                break
            seen_tokens.add(next_token)
            current_token = next_token
        return notebooks

    async def batch_delete_notebooks(self, notebook_ids: list[str]) -> dict[str, Any]:
        """Delete one or more notebooks (`POST .../notebooks:batchDelete`)."""
        project = self._require_project()
        loc = quote(validate_gcp_location(self.location), safe="")
        names = [
            f"projects/{project}/locations/{loc}/notebooks/{_safe_segment(n, 'notebook_id')}"
            for n in notebook_ids
        ]
        url = f"{self.base_url}/notebooks:batchDelete"
        resp = await self._request("POST", url, json_body={"names": names}, timeout=30.0)
        return resp.json()

    async def share_notebook(
        self,
        notebook_id: str,
        email: str,
        role: str = "PROJECT_ROLE_READER",
        notify_via_email: bool = True,
    ) -> dict[str, Any]:
        """Share a notebook (`POST .../notebooks/{notebookId}:share`).

        Valid roles:
        - PROJECT_ROLE_OWNER
        - PROJECT_ROLE_WRITER
        - PROJECT_ROLE_READER
        - PROJECT_ROLE_NOT_SHARED (revokes access)
        """
        safe_nb = _safe_segment(notebook_id, "notebook_id")
        url = f"{self.base_url}/notebooks/{safe_nb}:share"
        payload = {
            "accountAndRoles": [{"email": email, "role": role}],
            "notifyViaEmail": notify_via_email,
        }
        resp = await self._request(
            "POST",
            url,
            notebook_id=notebook_id,
            json_body=payload,
            timeout=30.0,
        )
        return resp.json()

    # -------------------------------------------------------------------------
    # Sources Ingestion & Management (`projects.locations.notebooks.sources`)
    # -------------------------------------------------------------------------

    async def batch_create_sources(
        self,
        notebook_id: str,
        user_contents: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Add text, web, YouTube, or Google Drive sources (`POST .../sources:batchCreate`).

        Example `user_contents` items:
        - `{"textContent": {"sourceName": "Notes", "content": "..."}}`
        - `{"webContent": {"url": "https://...", "sourceName": "Doc"}}`
        - `{"videoContent": {"youtubeUrl": "https://www.youtube.com/watch?v=..."}}`
        - `{"googleDriveContent": {"documentId": "...", "mimeType": "application/vnd.google-apps.document", "sourceName": "Spec"}}`
        """
        safe_nb = _safe_segment(notebook_id, "notebook_id")
        url = f"{self.base_url}/notebooks/{safe_nb}/sources:batchCreate"
        resp = await self._request(
            "POST",
            url,
            notebook_id=notebook_id,
            json_body={"userContents": user_contents},
            timeout=60.0,
        )
        return resp.json()

    async def upload_file_source(
        self,
        notebook_id: str,
        file_path: str | Path,
        display_name: str | None = None,
        workspace_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        """Upload a local file to a notebook (`POST /upload/v1alpha/.../sources:uploadFile`)."""
        safe_nb = _safe_segment(notebook_id, "notebook_id")
        path = validate_workspace_file_path(file_path, workspace_dir=workspace_dir)
        file_size = path.stat().st_size
        if file_size > MAX_UPLOAD_BYTES:
            raise ValueError(
                f"File {path.name!r} ({file_size} bytes) exceeds maximum upload limit ({MAX_UPLOAD_BYTES} bytes)."
            )

        ext = path.suffix.lower()
        content_type = (
            EXT_MIME_OVERRIDES.get(ext)
            or mimetypes.guess_type(path.name)[0]
            or "application/octet-stream"
        )
        file_name = (display_name or path.name).replace("\r", "").replace("\n", "")
        raw_bytes = path.read_bytes()

        url = f"{self.upload_base_url}/notebooks/{safe_nb}/sources:uploadFile"
        extra_headers = {
            "X-Goog-Upload-File-Name": file_name,
            "X-Goog-Upload-Protocol": "raw",
            "Content-Type": content_type,
        }
        resp = await self._request(
            "POST",
            url,
            notebook_id=notebook_id,
            extra_headers=extra_headers,
            content=raw_bytes,
            timeout=120.0,
        )
        return resp.json()

    async def get_source(self, notebook_id: str, source_id: str) -> dict[str, Any]:
        """Get metadata and ingestion status of a source (`GET .../sources/{sourceId}`)."""
        safe_nb = _safe_segment(notebook_id, "notebook_id")
        safe_src = _safe_segment(source_id, "source_id")
        url = f"{self.base_url}/notebooks/{safe_nb}/sources/{safe_src}"
        resp = await self._request("GET", url, notebook_id=notebook_id, timeout=30.0)
        return resp.json()

    async def batch_delete_sources(
        self,
        notebook_id: str,
        source_ids: list[str],
    ) -> dict[str, Any]:
        """Delete one or more sources from a notebook (`POST .../sources:batchDelete`)."""
        project = self._require_project()
        loc = quote(validate_gcp_location(self.location), safe="")
        safe_nb = _safe_segment(notebook_id, "notebook_id")
        names = [
            f"projects/{project}/locations/{loc}/notebooks/{safe_nb}/sources/{_safe_segment(s, 'source_id')}"
            for s in source_ids
        ]
        url = f"{self.base_url}/notebooks/{safe_nb}/sources:batchDelete"
        resp = await self._request(
            "POST",
            url,
            notebook_id=notebook_id,
            json_body={"names": names},
            timeout=30.0,
        )
        return resp.json()

    # -------------------------------------------------------------------------
    # Audio Overviews (`projects.locations.notebooks.audioOverviews`)
    # -------------------------------------------------------------------------

    async def create_audio_overview(
        self,
        notebook_id: str,
        episode_focus: str = "",
        language_code: str = "en",
        source_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Generate an Audio Overview podcast for a notebook (`POST .../audioOverviews`)."""
        safe_nb = _safe_segment(notebook_id, "notebook_id")
        url = f"{self.base_url}/notebooks/{safe_nb}/audioOverviews"
        generation_options: dict[str, Any] = {
            "languageCode": language_code,
        }
        if episode_focus:
            generation_options["episodeFocus"] = episode_focus
        if source_ids:
            generation_options["sourceIds"] = [
                {"id": extract_and_validate_resource_id(sid, "source_id")} for sid in source_ids
            ]

        resp = await self._request(
            "POST",
            url,
            notebook_id=notebook_id,
            json_body={"generationOptions": generation_options},
            timeout=60.0,
        )
        return resp.json()

    async def delete_audio_overview(
        self,
        notebook_id: str,
        audio_overview_id: str = "default",
    ) -> dict[str, Any]:
        """Delete an Audio Overview (`DELETE .../audioOverviews/{audioOverviewId}`)."""
        safe_nb = _safe_segment(notebook_id, "notebook_id")
        safe_audio = _safe_segment(audio_overview_id, "audio_overview_id")
        url = f"{self.base_url}/notebooks/{safe_nb}/audioOverviews/{safe_audio}"
        resp = await self._request("DELETE", url, notebook_id=notebook_id, timeout=30.0)
        return resp.json()

    # -------------------------------------------------------------------------
    # Optional Enterprise Grounded Q&A (`servingConfigs:answer`)
    # -------------------------------------------------------------------------

    async def query_enterprise(
        self,
        question: str,
        engine_id: str | None = None,
        serving_config_id: str = "default_search",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a grounded Enterprise Q&A call via Discovery Engine `servingConfigs:answer`.

        Used when running in a pure Google Cloud Enterprise environment (`GCP_ENGINE_ID` set)
        without browser cookies.
        """
        target_engine = engine_id or self.engine_id
        if not target_engine:
            raise ValueError(
                "GCP_ENGINE_ID is required for pure REST Discovery Engine `servingConfigs:answer` queries."
            )
        safe_engine = _safe_segment(target_engine, "engine_id")
        safe_serving = _safe_segment(serving_config_id, "serving_config_id")
        url = (
            f"{self.base_url}/collections/default_collection"
            f"/engines/{safe_engine}/servingConfigs/{safe_serving}:answer"
        )
        payload: dict[str, Any] = {
            "query": {"text": question},
            "answerGenerationSpec": {
                "includeCitations": True,
                "ignoreAdversarialQuery": True,
                "ignoreNonAnswerSeekingQuery": False,
            },
        }
        if session_id:
            payload["session"] = session_id

        resp = await self._request("POST", url, json_body=payload, timeout=60.0)
        data = resp.json()

        answer_obj = data.get("answer", {})
        answer_text = answer_obj.get("answerText", "")
        citations = answer_obj.get("citations", [])
        references = answer_obj.get("references", [])
        return {
            "status": "ok",
            "engine": "gcp_enterprise_rest",
            "engine_id": target_engine,
            "question": question,
            "answer": answer_text,
            "citations": citations,
            "references": references,
            "raw": data,
        }

    # -------------------------------------------------------------------------
    # Notebook-Scoped Grounded Interaction (`notebooks:interactSources`, v1alpha)
    # -------------------------------------------------------------------------

    async def interact_sources(
        self,
        notebook_id: str,
        question: str,
        source_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Query specific sources of a notebook via `POST .../notebooks/{notebookId}:interactSources`.

        Note: Google's Discovery Engine `v1alpha` discovery document specifies that
        `interactSources` requires `discoveryengine.notebooks.interactSources` IAM
        permission and an End-User-Credential (EUC) side channel.
        """
        clean_nb = extract_and_validate_resource_id(notebook_id, "notebook_id")
        safe_nb = _safe_segment(notebook_id, "notebook_id")
        cleaned_question = (question or "").strip()
        if not cleaned_question:
            raise ValueError("`question` must be a non-empty string.")

        resolved_source_ids: list[str] = []
        seen: set[str] = set()
        if source_ids is not None:
            if not source_ids:
                raise ValueError(
                    "`interactSources` requires at least one source ID in `source_ids`."
                )
            for raw_sid in source_ids:
                sid = extract_and_validate_resource_id(str(raw_sid), "source_id")
                if sid not in seen:
                    seen.add(sid)
                    resolved_source_ids.append(sid)
        else:
            nb_data = await self.get_notebook(clean_nb)
            for raw_src in nb_data.get("sources") or []:
                extracted_sid = _extract_enterprise_source_id(raw_src)
                if extracted_sid and extracted_sid not in seen:
                    seen.add(extracted_sid)
                    resolved_source_ids.append(extracted_sid)
            if not resolved_source_ids:
                raise ValueError(
                    f"Notebook {clean_nb!r} has no ingested sources for `interactSources`."
                )

        url = f"{self.base_url}/notebooks/{safe_nb}:interactSources"
        payload: dict[str, Any] = {
            "inputSources": [{"sourceId": {"id": sid}} for sid in resolved_source_ids],
            "freeFormAction": {"userQuery": cleaned_question},
        }
        resp = await self._request(
            "POST",
            url,
            notebook_id=clean_nb,
            json_body=payload,
            timeout=60.0,
        )
        data = resp.json()
        raw_resp = data.get("response") if isinstance(data, dict) else None
        if isinstance(raw_resp, dict):
            answer_text = str(raw_resp.get("response") or "")
        elif raw_resp is not None:
            answer_text = str(raw_resp)
        else:
            answer_text = ""

        normalized_citations: list[dict[str, Any]] = []
        raw_citations = data.get("citations") if isinstance(data, dict) else None
        for item in raw_citations or []:
            if not isinstance(item, dict):
                continue
            src_attr = item.get("sourceAttribution")
            ingested = src_attr.get("ingestedSource") if isinstance(src_attr, dict) else None
            src_obj = ingested.get("source") if isinstance(ingested, dict) else None
            obj_id = item.get("objectId")
            cited_text = item.get("text")
            normalized_citations.append(
                {
                    "source_id": src_obj.get("id") if isinstance(src_obj, dict) else None,
                    "revision_id": (
                        ingested.get("revisionId") if isinstance(ingested, dict) else None
                    ),
                    "cited_text": cited_text,
                    "text": cited_text,
                    "score": item.get("score"),
                    "object_id": obj_id.get("id") if isinstance(obj_id, dict) else None,
                }
            )

        return {
            "status": "ok",
            "engine": "gcp_enterprise_rest",
            "compliance_status": "official_google_cloud_api",
            "answer_scope": "notebook_sources",
            "notebook_id": clean_nb,
            "source_ids": resolved_source_ids,
            "question": cleaned_question,
            "answer": answer_text,
            "citations": normalized_citations,
            "raw": data,
        }
