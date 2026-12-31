"""MCP Server for the Gemini Notebook Plugin (`gemini_notebook_mcp`).

Designed for Google Antigravity 2, VS Code (GitHub Copilot / Cline / Roo Code / Continue),
Cursor, Claude Code, and any MCP-compatible agent harness.

Unifies three complementary engines under a Tri-Engine Official-First architecture:
1a. Engine 1a (`GoogleNotebookV1Client`): Official Google Gemini Notebook API v1
    (`notebook.googleapis.com/v1`) for personal Google Accounts (CRUD, rename,
    text/web/YouTube sources, and chunked resumable UploadSource).
1b. Engine 1b (`GcpNotebookEnterpriseClient`): Official Google Cloud `v1alpha` Discovery Engine
    Notebooks REST API + optional Enterprise `servingConfigs:answer` Grounded Q&A.
2.  Engine 2 (`NotebookRpcBridge`): Complementary `notebooklm-py` RPC bridge for
    grounded Q&A, passage search, autonomous Fast/Deep Research, Studio artifacts,
    notes, and consumer delete/share/Drive operations not yet in the official API.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import re
from contextlib import suppress
from typing import Any

import httpx

try:
    from mcp.server.mcpserver import Context
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:
    from mcp.server.fastmcp import Context, FastMCP  # type: ignore[attr-defined,no-redef]
from mcp.types import ToolAnnotations


def _tool_annotations(
    *,
    title: str,
    read_only_hint: bool,
    destructive_hint: bool,
    idempotent_hint: bool,
    open_world_hint: bool,
) -> ToolAnnotations:
    """Build MCP `ToolAnnotations` compatible with both `mcp` 1.x and 2.x."""
    return ToolAnnotations.model_validate(
        {
            "title": title,
            "readOnlyHint": read_only_hint,
            "destructiveHint": destructive_hint,
            "idempotentHint": idempotent_hint,
            "openWorldHint": open_world_hint,
        }
    )

from agy_gemini_notebook.auth_store import (
    KEYRING_SERVICE_NAME,
    is_keyring_installed,
    keyring_username,
)
from agy_gemini_notebook.config import (
    NotebookNotFoundError,
    OutputFileExistsError,
    clear_workspace_binding,
    compute_file_sha256,
    describe_environment,
    extract_and_validate_resource_id,
    load_sync_ledger,
    load_workspace_binding,
    load_workspace_binding_safe,
    prune_sync_ledger_notebooks,
    prune_sync_ledger_sources,
    resolve_effective_binding_path,
    resolve_workspace_dir,
    save_sync_ledger,
    save_workspace_binding,
    updated_binding,
    validate_gcp_project_id,
    validate_workspace_file_path,
)
from agy_gemini_notebook.engines.gcp_enterprise_rest import GcpNotebookEnterpriseClient
from agy_gemini_notebook.engines.google_notebook_v1 import (
    GoogleNotebookV1Error,
    UnsupportedOfficialOperationError,
    official_api_login,
)
from agy_gemini_notebook.engines.router import (
    COMPLIANCE_BY_ENGINE,
    EngineBundle,
    OperationCapability,
    describe_routing_mode,
    normalize_engine_preference,
    official_api_limitation_response,
    resolve_engine_for_capability,
)
from agy_gemini_notebook.engines.rpc_bridge import (
    COMPLIANCE_NOTICE,
    NotebookAuthRequiredError,
    NotebookRpcBridge,
)

mcp = FastMCP(
    "gemini_notebook_mcp",
    instructions=(
        "Connect Antigravity 2, VS Code, and agentic coding workspaces to Gemini Notebooks "
        "(NotebookLM & NotebookLM Enterprise). Prioritizes official Google APIs (`notebook.googleapis.com/v1` "
        "and Google Cloud `v1alpha`) and complements them with grounded Q&A, passage search, "
        "Fast & Deep Research across Web/Drive, Studio artifacts, and persistent notes."
    ),
)


SIDECAR_URI = "sidecar://gemini-notebook/notebook_context_panel/ui.html"
MAX_CROSS_QUERY_NOTEBOOKS = 5
CROSS_QUERY_CONCURRENCY = 3
DEFAULT_SOURCE_TEXT_MAX_CHARS = 50_000
DEFAULT_CHAT_MAX_CHARS = 50_000
DEFAULT_RESEARCH_REPORT_MAX_CHARS = 50_000
DEFAULT_SEARCH_SOURCES_MAX_CHARS = 30_000
ENTERPRISE_ANSWER_SCOPE = "discovery_engine_app"
ENTERPRISE_ANSWER_WARNING = (
    "This answer covers every source of the Discovery Engine app (`GCP_ENGINE_ID`), not only the "
    "requested notebook: Google's Enterprise answer endpoint takes no notebook ID. Tell the user, "
    "and do not cite the notebook as its source."
)
INTERACT_SOURCES_REMEDIATION = (
    "Google Cloud v1alpha `notebooks:interactSources` requires `discoveryengine.notebooks.interactSources` "
    "IAM permission and an End-User-Credential (EUC) side channel. Configure `GCP_ENGINE_ID` to use "
    "`servingConfigs:answer`, unset `GCP_ENABLE_INTERACT_SOURCES`, or use Engine 2 (`rpc_bridge`)."
)
_EMAIL_RE = re.compile(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


async def _emit_progress(
    ctx: Context | None,
    progress: float,
    total: float | None = None,
    message: str | None = None,
) -> None:
    """Emit an advisory MCP progress notification when a Context is injected."""
    if ctx is None:
        return
    reporter = getattr(ctx, "report_progress", None)
    if reporter is None:
        return
    with suppress(Exception):
        params = list(inspect.signature(reporter).parameters.values())
        accepts_message = len(params) >= 3 or any(
            p.kind == inspect.Parameter.VAR_POSITIONAL
            or (p.kind == inspect.Parameter.KEYWORD_ONLY and p.name == "message")
            or p.kind == inspect.Parameter.VAR_KEYWORD
            for p in params
        )
        if accepts_message:
            outcome = reporter(progress, total, message)
        else:
            outcome = reporter(progress, total)
        if asyncio.iscoroutine(outcome) or hasattr(outcome, "__await__"):
            await outcome


def _make_progress_callback(ctx: Context | None) -> Any:
    """Return an async progress callback bound to `ctx`, or None when called without Context."""
    if ctx is None:
        return None

    async def _callback(
        progress: float,
        total: float | None = None,
        message: str | None = None,
    ) -> None:
        await _emit_progress(ctx, progress, total, message)

    return _callback


def _accepts_progress_callback(fn: Any) -> bool:
    """Return True if `fn` accepts a `progress_callback` keyword argument."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return "progress_callback" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def _validate_max_chars(max_chars: int | None, default: int) -> int:
    """Validate an optional output size ceiling in characters."""
    if max_chars is None:
        return default
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
        raise ValueError("`max_chars` must be a positive integer (>= 1).")
    return max_chars


def _validate_offset(offset: int) -> int:
    """Validate a character pagination offset."""
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("`offset` must be a non-negative integer (>= 0).")
    return offset


def _apply_source_text_limit(
    res: dict[str, Any],
    max_chars: int,
    offset: int,
) -> dict[str, Any]:
    """Slice source full-text output and attach explicit pagination/truncation metadata."""
    full_text = str(res.get("content") or "")
    total_chars = len(full_text)
    window = full_text[offset : offset + max_chars]
    returned_chars = len(window)
    truncated = (offset + returned_chars) < total_chars
    res["content"] = window
    res["char_count"] = total_chars
    res["truncated"] = truncated
    res["total_chars"] = total_chars
    res["returned_chars"] = returned_chars
    res["offset"] = offset
    if truncated:
        next_offset = offset + returned_chars
        res["next_offset"] = next_offset
        res["truncation_notice"] = (
            f"Source text truncated ({returned_chars} of {total_chars} chars returned from offset "
            f"{offset}). Call notebook_get_source_text with offset={next_offset} or increase "
            "max_chars to read further."
        )
    return res


def _apply_search_sources_limit(res: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """Cap combined search-match text within `max_chars` and attach truncation metadata."""
    matches = list(res.get("matches") or [])
    total_chars = sum(len(str(m.get("text", ""))) for m in matches if isinstance(m, dict))
    if total_chars <= max_chars:
        res["truncated"] = False
        res["total_chars"] = total_chars
        res["returned_chars"] = total_chars
        return res

    kept: list[dict[str, Any]] = []
    remaining = max_chars
    for item in matches:
        if remaining <= 0:
            break
        if not isinstance(item, dict):
            continue
        text = str(item.get("text", ""))
        if len(text) <= remaining:
            kept.append(dict(item))
            remaining -= len(text)
        else:
            clipped = dict(item)
            clipped["text"] = text[:remaining]
            clipped["match_truncated"] = True
            kept.append(clipped)
            remaining = 0
            break

    returned_chars = max_chars - remaining
    res["total_matches"] = len(matches)
    res["count"] = len(kept)
    res["matches"] = kept
    res["truncated"] = True
    res["total_chars"] = total_chars
    res["returned_chars"] = returned_chars
    res["truncation_notice"] = (
        f"Search results truncated ({returned_chars} of {total_chars} chars across "
        f"{len(kept)} of {len(matches)} matches). Narrow your query, reduce `limit`, "
        "or increase `max_chars` to inspect more text."
    )
    return res


def _apply_chat_history_limit(res: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """Cap chat history Q&A turn text within `max_chars` and attach truncation metadata."""
    turns = list(res.get("turns") or [])
    total_chars = sum(
        len(str(t.get("question", ""))) + len(str(t.get("answer", "")))
        for t in turns
        if isinstance(t, dict)
    )
    res["total_turns"] = len(turns)
    if total_chars <= max_chars:
        res["returned_turns"] = len(turns)
        res["truncated"] = False
        res["total_chars"] = total_chars
        res["returned_chars"] = total_chars
        return res

    kept: list[dict[str, Any]] = []
    remaining = max_chars
    for item in turns:
        if remaining <= 0:
            break
        if not isinstance(item, dict):
            continue
        q_text = str(item.get("question", ""))
        a_text = str(item.get("answer", ""))
        turn_len = len(q_text) + len(a_text)
        if turn_len <= remaining:
            kept.append(dict(item))
            remaining -= turn_len
        else:
            clipped = dict(item)
            if len(q_text) >= remaining:
                clipped["question"] = q_text[:remaining]
                clipped["answer"] = ""
            else:
                clipped["question"] = q_text
                clipped["answer"] = a_text[: remaining - len(q_text)]
            clipped["turn_truncated"] = True
            kept.append(clipped)
            remaining = 0
            break

    returned_chars = max_chars - remaining
    res["turns"] = kept
    res["count"] = len(kept)
    res["returned_turns"] = len(kept)
    res["truncated"] = True
    res["total_chars"] = total_chars
    res["returned_chars"] = returned_chars
    res["truncation_notice"] = (
        f"Chat history truncated ({returned_chars} of {total_chars} chars across "
        f"{len(kept)} of {len(turns)} turns). Use `notebook_chat(action='export', output_path=...)` "
        "to write the full transcript to disk, or increase `max_chars`."
    )
    return res


def _apply_chat_export_limit(res: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """Cap inline chat export Markdown while preserving untruncated disk exports."""
    full_md = str(res.get("markdown") or "")
    total_chars = len(full_md)
    output_path = res.get("outputPath")
    if output_path:
        res["saved_chars"] = total_chars
        res["file_truncated"] = False

    if total_chars > max_chars:
        preview = full_md[:max_chars]
        res["markdown"] = preview
        res["truncated"] = True
        res["total_chars"] = total_chars
        res["returned_chars"] = len(preview)
        if output_path:
            res["truncation_notice"] = (
                f"Inline Markdown preview truncated ({len(preview)} of {total_chars} chars); "
                f"the complete untruncated transcript ({total_chars} chars) was written to "
                f"{output_path}."
            )
        else:
            res["truncation_notice"] = (
                f"Chat Markdown export truncated ({len(preview)} of {total_chars} chars). "
                "Provide `output_path` to save the full untruncated transcript to the workspace, "
                "or increase `max_chars`."
            )
    else:
        res["truncated"] = False
        res["total_chars"] = total_chars
        res["returned_chars"] = total_chars
    return res


def _apply_research_limit(res: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """Cap research summary, report, and per-source report markdown within `max_chars`."""
    if res.get("status") in ("in_progress", "cancelled"):
        return res
    if "report" not in res and "summary" not in res:
        return res

    summary = str(res.get("summary") or "")
    report = str(res.get("report") or "")
    raw_sources = list(res.get("sources") or [])
    source_md_total = sum(
        len(str(s.get("report_markdown") or ""))
        for s in raw_sources
        if isinstance(s, dict) and s.get("report_markdown") is not None
    )
    total_chars = len(summary) + len(report) + source_md_total
    if total_chars <= max_chars:
        res["truncated"] = False
        res["total_chars"] = total_chars
        res["returned_chars"] = total_chars
        return res

    remaining = max_chars
    if len(summary) <= remaining:
        new_summary = summary
        remaining -= len(summary)
    else:
        new_summary = summary[:remaining]
        remaining = 0

    if len(report) <= remaining:
        new_report = report
        remaining -= len(report)
    else:
        new_report = report[:remaining]
        remaining = 0

    new_sources: list[Any] = []
    for item in raw_sources:
        if isinstance(item, dict) and item.get("report_markdown") is not None:
            copied = dict(item)
            md_text = str(copied.get("report_markdown") or "")
            if len(md_text) <= remaining:
                copied["report_markdown"] = md_text
                remaining -= len(md_text)
            else:
                copied["report_markdown"] = md_text[:remaining]
                remaining = 0
            new_sources.append(copied)
        else:
            new_sources.append(item)

    returned_chars = max_chars - remaining
    res["summary"] = new_summary
    res["report"] = new_report
    if raw_sources:
        res["sources"] = new_sources
    res["truncated"] = True
    res["total_chars"] = total_chars
    res["returned_chars"] = returned_chars
    res["truncation_notice"] = (
        f"Research output truncated ({returned_chars} of {total_chars} chars returned). "
        "Increase `max_chars` or query the imported notebook sources via `notebook_query` "
        "for full detail."
    )
    return res


class _TargetResolutionRefusal(RuntimeError):
    """Internal signal carrying a structured engine refusal from target resolution."""

    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__(str(payload.get("error") or payload.get("status") or "refused"))
        self.payload = payload


def _canonical_binding_engine(engine: str | None) -> str:
    """Normalize an engine preference for persistence in `.agents/notebook.json`."""
    norm = normalize_engine_preference(engine)
    return "gcp_rest" if norm == "gcp_enterprise_rest" else norm


def _is_valid_bare_id(value: str) -> bool:
    """Return True if `value` is a syntactically valid bare resource ID (no path slash)."""
    if "/" in value:
        return False
    try:
        extract_and_validate_resource_id(value, "notebook_id")
        return True
    except ValueError:
        return False


def _extract_uploaded_source_id(res: dict[str, Any]) -> str | None:
    """Extract a bare source ID from any engine's upload response payload."""
    raw: Any = res.get("sourceId")
    if raw is None and isinstance(res.get("source"), dict):
        raw = res["source"].get("sourceId") or res["source"].get("id")
    if isinstance(raw, dict):
        raw = raw.get("id")
    if raw is None and res.get("name"):
        raw = str(res["name"]).rsplit("/", 1)[-1]
    if raw is None:
        return None
    cleaned = str(raw).strip()
    return cleaned or None


def _auth_error_response(exc: Exception, engine: str = "rpc_bridge") -> dict[str, Any]:
    """Return a structured, non-crashing MCP response when authentication is missing."""
    return {
        "status": "auth_required",
        "authenticated": False,
        "engine": engine,
        "compliance_status": COMPLIANCE_BY_ENGINE.get(engine, "unofficial_rpc_grey_area"),
        "error": str(exc),
        "remediation": (
            "Prefer official auth: run `notebook_login(official_api=True, project_id='...')` for "
            "personal Google Accounts (`notebook.googleapis.com/v1`), or set `GCP_PROJECT_NUMBER` "
            "with `gcloud auth login` for Enterprise. To enable Q&A, Deep Research, and Studio, "
            "connect Engine 2 via `notebook_login(browser_cookies='auto')`."
        ),
        "compliance_notice": COMPLIANCE_NOTICE,
        "sidecar_link": SIDECAR_URI,
    }


def _v1_error_response(
    exc: GoogleNotebookV1Error,
    *,
    notebook_id: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Return a structured, non-crashing MCP response for `GoogleNotebookV1Error`."""
    if exc.code == "auth_required":
        resp = _auth_error_response(exc, engine="google_notebook_v1")
        if exc.remediation:
            resp["remediation"] = exc.remediation
        return resp
    remediation = exc.remediation
    stale_binding = False
    if exc.status_code == 404 and notebook_id:
        binding, _ = load_workspace_binding_safe(workspace_dir)
        if binding and _extract_notebook_id(binding.notebook_id) == notebook_id:
            stale_binding = True
            suffix = (
                " If this attached notebook was deleted, attach another notebook via "
                "`notebook_attach`."
            )
            remediation = f"{remediation}{suffix}" if remediation else suffix.strip()
    resp = {
        "status": "official_api_error",
        "code": exc.code,
        "http_status": exc.status_code,
        "engine": "google_notebook_v1",
        "compliance_status": "official_google_api_preview",
        "error": str(exc),
        "remediation": remediation,
        "sidecar_link": SIDECAR_URI,
    }
    if stale_binding:
        resp["stale_workspace_binding"] = True
    return resp


def _notebook_not_found_response(
    exc: Exception,
    target_id: str,
    engine: str = "rpc_bridge",
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Return a structured response when a notebook was deleted or does not exist remotely."""
    binding, _ = load_workspace_binding_safe(workspace_dir)
    is_attached = bool(binding and _extract_notebook_id(binding.notebook_id) == target_id)
    return {
        "status": "notebook_not_found",
        "notebook_id": target_id,
        "stale_workspace_binding": is_attached,
        "binding_file": str(resolve_effective_binding_path(workspace_dir)[0]) if is_attached else None,
        "engine": engine,
        "compliance_status": COMPLIANCE_BY_ENGINE.get(engine, "unofficial_rpc_grey_area"),
        "error": (
            f"Attached notebook {target_id!r} was not found (it may have been deleted remotely). {exc}"
            if is_attached
            else str(exc)
        ),
        "remediation": (
            "Attach a different notebook with `notebook_attach` (CLI: `agy-gemini-notebook attach <id>`), "
            "create a new one with `notebook_create`, or remove `.agents/notebook.json`."
            if is_attached
            else "Call `notebook_list` to verify available notebook IDs."
        ),
        "sidecar_link": SIDECAR_URI,
    }


def _no_active_sources_response(target_id: str) -> dict[str, Any]:
    """Return a structured response when all grounding sources are explicitly unchecked."""
    return {
        "status": "no_active_sources",
        "notebook_id": target_id,
        "error": (
            "All grounding sources are currently unchecked in `.agents/notebook.json` "
            "(`no_active_sources: true`)."
        ),
        "remediation": (
            "Enable at least one source in the Sidecar Grounding Sources Filter, "
            "pass explicit `source_ids=[...]`, or re-attach the notebook."
        ),
        "sidecar_link": SIDECAR_URI,
    }


def _limitation_if_blocked(
    selected_engine: str,
    capability: OperationCapability,
    bundle: EngineBundle,
) -> dict[str, Any] | None:
    """Return an `official_api_limitation` payload when official-only constraints block fallback."""
    if selected_engine in ("strict_official_blocked", "official_v1_unsupported"):
        res = official_api_limitation_response(
            capability,
            strict_official_only=bundle.strict_official_only,
        )
        res["sidecar_link"] = SIDECAR_URI
        return res
    return None


def _confirmation_required(
    action: str,
    targets: list[str],
    message: str,
    engine: str,
) -> dict[str, Any]:
    """Return the payload that asks for `confirm=True` before an irreversible or public action."""
    return {
        "status": "confirmation_required",
        "action": action,
        "targets": targets,
        "message": message,
        "engine": engine,
        "compliance_status": COMPLIANCE_BY_ENGINE.get(engine, "unofficial_rpc_grey_area"),
    }


def _overwrite_confirmation(exc: OutputFileExistsError, engine: str) -> dict[str, Any]:
    """Ask before replacing a file of the user's project."""
    return _confirmation_required(
        "overwrite_file",
        [str(exc.path)],
        "This file already exists and nothing was written. Choose another `output_path`, or re-run "
        "with `confirm=True` if the user agrees to replace it.",
        engine,
    )


def _extract_notebook_id(raw_id: str) -> str:
    """Extract the bare notebook ID if a full resource name `projects/.../notebooks/{id}` is given and validate it."""
    return extract_and_validate_resource_id(raw_id, "notebook_id")


def _resolve_notebook_id(
    notebook_id: str | None = None,
    workspace_dir: str | None = None,
) -> str:
    """Resolve `notebook_id` from explicit argument, workspace alias, or `.agents/notebook.json`."""
    if notebook_id:
        candidate = notebook_id.strip()
        binding, _ = load_workspace_binding_safe(workspace_dir)
        if binding and candidate in binding.aliases:
            return _extract_notebook_id(binding.aliases[candidate])
        return _extract_notebook_id(candidate)
    binding = load_workspace_binding(workspace_dir)
    if binding and binding.notebook_id:
        return _extract_notebook_id(binding.notebook_id)
    raise ValueError(
        "No `notebook_id` provided and no notebook is currently attached in `.agents/notebook.json`. "
        "Call `notebook_list` to find a notebook, `notebook_attach` to bind one, or `notebook_create` to create one."
    )


def _select_engine(
    engine: str = "auto",
    workspace_dir: str | None = None,
) -> tuple[str, GcpNotebookEnterpriseClient, NotebookRpcBridge]:
    """Determine the primary engine for general operations (backward-compatible helper)."""
    selected, bundle = resolve_engine_for_capability(
        OperationCapability.LIST_NOTEBOOKS,
        engine=engine,
        workspace_dir=workspace_dir,
    )
    return selected, bundle.enterprise, bundle.rpc


async def _fetch_notebooks_list(
    page_size: int = 25,
    query: str | None = None,
    engine: str = "auto",
    workspace_dir: str | None = None,
    *,
    max_results: int | None = None,
) -> dict[str, Any]:
    """Fetch notebooks across paginated engine endpoints, optionally filtering by `query`."""
    selected_engine, bundle = resolve_engine_for_capability(
        OperationCapability.LIST_NOTEBOOKS,
        engine=engine,
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(selected_engine, OperationCapability.LIST_NOTEBOOKS, bundle):
        return blocked

    effective_max = None if query else max_results
    try:
        if selected_engine == "gcp_enterprise_rest":
            notebooks = await bundle.enterprise.list_recently_viewed(
                page_size=page_size,
                max_results=effective_max,
            )
        elif selected_engine == "google_notebook_v1":
            notebooks = await bundle.consumer_v1.list_notebooks(
                page_size=page_size,
                max_results=effective_max,
            )
        else:
            notebooks = await bundle.rpc.list_notebooks()
    except GoogleNotebookV1Error as exc:
        return _v1_error_response(exc)
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, selected_engine)

    if query:
        needle = query.lower().strip()
        notebooks = [nb for nb in notebooks if needle in (nb.get("title") or "").lower()]

    if max_results is not None:
        notebooks = notebooks[:max_results]
    return {
        "engine": selected_engine,
        "compliance_status": COMPLIANCE_BY_ENGINE.get(selected_engine, "unofficial_rpc_grey_area"),
        "count": len(notebooks),
        "notebooks": notebooks,
    }


async def _resolve_notebook_target_async(
    target: str | None = None,
    engine: str = "auto",
    workspace_dir: str | None = None,
) -> str:
    """Resolve a notebook ID from an explicit ID, workspace alias, or single/multi-word title."""
    if not target:
        return _resolve_notebook_id(None, workspace_dir=workspace_dir)

    binding, _ = load_workspace_binding_safe(workspace_dir)
    cleaned = target.strip()
    if binding and cleaned in binding.aliases:
        return _extract_notebook_id(binding.aliases[cleaned])
    if "/" in cleaned:
        return _extract_notebook_id(cleaned)
    if binding:
        bound_id = _extract_notebook_id(binding.notebook_id)
        if bound_id == cleaned:
            return bound_id
        if binding.title and binding.title.strip().lower() == cleaned.lower():
            return bound_id
    if _UUID_RE.fullmatch(cleaned):
        return cleaned

    listing = await _fetch_notebooks_list(
        page_size=100,
        query=None,
        engine=engine,
        workspace_dir=workspace_dir,
        max_results=None,
    )
    if "notebooks" in listing:
        notebooks = listing["notebooks"]
        needle = cleaned.lower()
        entries: list[tuple[str, str]] = []
        for nb in notebooks:
            raw_nid = nb.get("notebookId") or str(nb.get("name") or "").rsplit("/", 1)[-1]
            nid = str(raw_nid).strip()
            if not nid:
                continue
            entries.append((nid, str(nb.get("title") or "").strip().lower()))

        # Priority: exact ID -> exact title (case-insensitive) -> substring title
        for nid, _title_lower in entries:
            if nid == cleaned:
                return nid
        for nid, title_lower in entries:
            if title_lower == needle:
                return nid
        for nid, title_lower in entries:
            if needle in title_lower:
                return nid
    elif not _is_valid_bare_id(cleaned) and listing.get("status") in (
        "auth_required",
        "official_api_error",
        "official_api_limitation",
    ):
        raise _TargetResolutionRefusal(listing)

    return _extract_notebook_id(cleaned)


# =============================================================================
# 1. Workspace Context & Notebook Invocation Tools
# =============================================================================


@mcp.tool(
    annotations=_tool_annotations(
        title="Check Notebook Workspace & Auth Status",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
async def notebook_status(workspace_dir: str | None = None) -> dict[str, Any]:
    """Check workspace Gemini Notebook binding and authentication status across all three engines."""
    info = describe_environment(workspace_dir)
    _, bundle = resolve_engine_for_capability(
        OperationCapability.LIST_NOTEBOOKS,
        engine="auto",
        workspace_dir=workspace_dir,
    )
    resolved_storage = bundle.rpc.resolve_storage_path()
    session_info = bundle.rpc.inspect_session()
    has_session = bool(
        session_info["present"] and session_info["valid"] and not session_info["expired"]
    )
    try:
        storage_backend = bundle.rpc.effective_storage_backend
    except ValueError:
        storage_backend = "invalid"
    info["rpc_bridge"] = {
        "notebooklm_py_installed": bundle.rpc.is_available(),
        "has_saved_session": has_session,
        "session_present": session_info["present"],
        "session_expired": session_info["expired"],
        "expired_cookies": session_info["expired_cookies"],
        "session_expires_at": session_info["expires_at"],
        "profile": bundle.rpc.profile or "default",
        "storage_backend": storage_backend,
        "storage_path": str(resolved_storage) if resolved_storage else None,
        "keyring_installed": is_keyring_installed(),
        "keyring_service": KEYRING_SERVICE_NAME,
        "keyring_username": keyring_username(bundle.rpc.profile),
        "compliance_status": "unofficial_rpc_grey_area",
    }
    v1_info = info.get("google_notebook_v1") or {}
    gcp_info = info.get("gcp_enterprise_rest") or {}
    v1_ready = bool(v1_info.get("configured") and v1_info.get("adc_authenticated"))
    gcp_ready = bool(gcp_info.get("configured") and gcp_info.get("gcloud_authenticated"))

    info["routing_mode"] = describe_routing_mode(bundle)
    info["strict_official_only"] = bundle.strict_official_only
    info["setup_ready"] = bool(v1_ready or gcp_ready or (has_session and not bundle.strict_official_only))
    info["compliance_notice"] = COMPLIANCE_NOTICE
    info["sidecar_link"] = SIDECAR_URI
    return info


@mcp.tool(
    annotations=_tool_annotations(
        title="Authenticate Gemini Notebook Engines",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def notebook_login(
    browser_cookies: str | None = "auto",
    account: str | None = None,
    gcloud: bool = False,
    official_api: bool = False,
    project_id: str | None = None,
    no_launch_browser: bool = False,
    open_system_browser: bool = False,
    browser: str = "auto",
    timeout: int = 300,
    fresh: bool = False,
) -> dict[str, Any]:
    """Connect your Gemini Notebook session without Playwright sign-in automation on `accounts.google.com`.

    - `official_api=True`: Authenticates Google Cloud Application Default Credentials (ADC) with the
      official `notebook` OAuth scope for `notebook.googleapis.com/v1` (Engine 1a — 100% official
      for personal Google Accounts; optionally enables `notebook.googleapis.com` on `project_id`).
    - `gcloud=True`: Runs official `gcloud auth login` OAuth 2.0 flow for Google Cloud Discovery
      Engine `v1alpha` (Engine 1b — 100% official Enterprise API).
    - Default (`browser_cookies='auto'` or `'chrome'`, `'brave'`, `'firefox'`, `'edge'`, `'chromium'`):
      Imports your already-signed-in `notebooklm.google.com` session directly from your installed
      browser in ~1 second (Engine 2 — complementary RPC bridge for Q&A, Deep Research, Studio).
    - `open_system_browser=True`: Opens `https://notebooklm.google.com/` in your genuine OS browser.
    """
    if official_api:
        return await official_api_login(
            project_id=project_id,
            no_launch_browser=no_launch_browser,
        )

    bridge = NotebookRpcBridge()
    sig_kwargs: dict[str, Any] = {
        "browser": browser,
        "timeout": timeout,
        "browser_cookies": browser_cookies,
        "account": account,
        "fresh": fresh,
    }
    params = inspect.signature(bridge.login).parameters
    if "gcloud" in params:
        sig_kwargs["gcloud"] = gcloud
    if "open_system_browser" in params:
        sig_kwargs["open_system_browser"] = open_system_browser
    return await bridge.login(**sig_kwargs)


@mcp.tool(
    annotations=_tool_annotations(
        title="Attach Notebook to Workspace",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
async def notebook_attach(
    notebook_id: str,
    title: str | None = None,
    active_source_ids: list[str] | None = None,
    alias: str | None = None,
    engine: str = "auto",
    gcp_project_id: str | None = None,
    gcp_project_number: str | None = None,
    strict_official_only: bool | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Attach a Gemini Notebook to the active workspace (`.agents/notebook.json`).

    Supports optional `alias` so multiple notebooks can be registered and invoked by short name
    (e.g. `alias="architecture"` or `alias="research"`), as well as `gcp_project_id` and
    `strict_official_only` for Official-First routing. Other settings already in the file, such as
    the Google Cloud region, are kept.
    """
    existing, prev_error = load_workspace_binding_safe(workspace_dir)
    aliases = dict(existing.aliases) if existing and existing.aliases else {}
    clean_id = _extract_notebook_id(notebook_id)
    if alias:
        aliases[alias.strip()] = clean_id

    resolved_project_id = validate_gcp_project_id(
        gcp_project_id if gcp_project_id is not None else (existing.gcp_project_id if existing else None)
    )
    resolved_strict = (
        bool(strict_official_only)
        if strict_official_only is not None
        else (existing.strict_official_only if existing else False)
    )

    binding = updated_binding(
        existing,
        notebook_id=clean_id,
        title=title or (existing.title if existing and existing.notebook_id == clean_id else None),
        engine=_canonical_binding_engine(engine),
        active_source_ids=active_source_ids if active_source_ids is not None else [],
        no_active_sources=None,
        aliases=aliases,
        gcp_project_id=resolved_project_id,
        strict_official_only=resolved_strict,
        gcp_project_number=gcp_project_number
        or (existing.gcp_project_number if existing else None),
    )
    saved_path = save_workspace_binding(binding, workspace_dir)
    response: dict[str, Any] = {
        "status": "attached",
        "binding_file": str(saved_path),
        "binding": binding.model_dump(exclude_none=True),
        "sidecar_link": SIDECAR_URI,
    }
    if prev_error is not None:
        response["repaired_corrupt_binding"] = True
    return response


@mcp.tool(
    annotations=_tool_annotations(
        title="Invoke Gemini Notebook",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def notebook_invoke(
    target: str | None = None,
    question: str | None = None,
    include_sources: bool = True,
    engine: str = "auto",
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Invoke a Gemini Notebook by ID, workspace alias, or title to ground the current task.

    - If `question` is provided: executes a grounded query against the target notebook and returns
      the synthesized answer, inline citations, and follow-up suggestions.
    - If `question` is omitted: fetches the notebook's metadata, AI summary, suggested topics,
      and source list so the agent can immediately inspect and use the notebook context.
    """
    try:
        resolved_id = await _resolve_notebook_target_async(
            target=target,
            engine=engine,
            workspace_dir=workspace_dir,
        )
    except _TargetResolutionRefusal as refusal:
        return refusal.payload
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, engine)

    result: dict[str, Any] = {
        "invoked_notebook_id": resolved_id,
        "target": target or "active_workspace_notebook",
        "sidecar_link": SIDECAR_URI,
    }
    if include_sources or not question:
        details = await notebook_get(
            notebook_id=resolved_id,
            engine=engine,
            workspace_dir=workspace_dir,
        )
        if details.get("status") in (
            "auth_required",
            "official_api_error",
            "official_api_limitation",
            "notebook_not_found",
            "no_active_sources",
        ):
            return details
        result["notebook"] = details
    if question:
        qa = await notebook_query(
            question=question,
            notebook_id=resolved_id,
            engine=engine,
            workspace_dir=workspace_dir,
        )
        if qa.get("status") in (
            "auth_required",
            "official_api_error",
            "notebook_not_found",
            "no_active_sources",
        ):
            return qa
        result["query_result"] = qa
    return result


# =============================================================================
# 2. Tri-Engine Notebook CRUD & Sharing Tools
# =============================================================================


@mcp.tool(
    annotations=_tool_annotations(
        title="List Gemini Notebooks",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
async def notebook_list(
    page_size: int = 25,
    query: str | None = None,
    engine: str = "auto",
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """List Gemini Notebooks via Official API v1, GCP Enterprise v1alpha, or RPC bridge."""
    return await _fetch_notebooks_list(
        page_size=page_size,
        query=query,
        engine=engine,
        workspace_dir=workspace_dir,
        max_results=page_size,
    )


@mcp.tool(
    annotations=_tool_annotations(
        title="Get Gemini Notebook Details & Sources",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
async def notebook_get(
    notebook_id: str | None = None,
    engine: str = "auto",
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Get metadata, AI summary, and list of sources for a Gemini Notebook (Tri-Engine)."""
    target_id = _resolve_notebook_id(notebook_id, workspace_dir=workspace_dir)
    selected_engine, bundle = resolve_engine_for_capability(
        OperationCapability.GET_NOTEBOOK,
        engine=engine,
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(selected_engine, OperationCapability.GET_NOTEBOOK, bundle):
        return blocked

    try:
        if selected_engine == "gcp_enterprise_rest":
            data = await bundle.enterprise.get_notebook(target_id)
            data.setdefault("engine", "gcp_enterprise_rest")
            data.setdefault("compliance_status", "official_google_cloud_api")
            return data
        if selected_engine == "google_notebook_v1":
            return await bundle.consumer_v1.get_notebook(target_id)
        res = await bundle.rpc.get_notebook(target_id)
        res.setdefault("compliance_status", "unofficial_rpc_grey_area")
        return res
    except GoogleNotebookV1Error as exc:
        return _v1_error_response(exc, notebook_id=target_id, workspace_dir=workspace_dir)
    except NotebookNotFoundError as exc:
        return _notebook_not_found_response(exc, target_id, selected_engine, workspace_dir)
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, selected_engine)


@mcp.tool(
    annotations=_tool_annotations(
        title="Create Gemini Notebook",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def notebook_create(
    title: str,
    attach_to_workspace: bool = True,
    alias: str | None = None,
    emoji: str | None = None,
    engine: str = "auto",
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Create a new Gemini Notebook via Official API v1, GCP v1alpha, or RPC bridge and optionally attach it."""
    selected_engine, bundle = resolve_engine_for_capability(
        OperationCapability.CREATE_NOTEBOOK,
        engine=engine,
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(selected_engine, OperationCapability.CREATE_NOTEBOOK, bundle):
        return blocked

    try:
        if selected_engine == "gcp_enterprise_rest":
            created = await bundle.enterprise.create_notebook(title=title)
            created.setdefault("engine", "gcp_enterprise_rest")
            created.setdefault("compliance_status", "official_google_cloud_api")
        elif selected_engine == "google_notebook_v1":
            created = await bundle.consumer_v1.create_notebook(title=title)
        else:
            created = await bundle.rpc.create_notebook(title=title, emoji=emoji)
            created.setdefault("compliance_status", "unofficial_rpc_grey_area")
    except GoogleNotebookV1Error as exc:
        return _v1_error_response(exc)
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, selected_engine)

    notebook_id = created.get("notebookId") or created.get("name", "").split("/")[-1]
    if attach_to_workspace and notebook_id:
        existing, _ = load_workspace_binding_safe(workspace_dir)
        aliases = dict(existing.aliases) if existing and existing.aliases else {}
        if alias:
            aliases[alias.strip()] = notebook_id
        requested_engine = _canonical_binding_engine(engine)
        save_workspace_binding(
            updated_binding(
                existing,
                notebook_id=notebook_id,
                title=title,
                engine=_canonical_binding_engine(selected_engine)
                if requested_engine != "auto"
                else "auto",
                active_source_ids=[],
                no_active_sources=None,
                aliases=aliases,
                gcp_project_id=bundle.consumer_v1.project_id or (existing.gcp_project_id if existing else None),
                strict_official_only=bundle.strict_official_only,
                gcp_project_number=bundle.enterprise.project_number,
                gcp_location=bundle.enterprise.location,
                gcp_endpoint_location=bundle.enterprise.endpoint_location,
            ),
            workspace_dir=workspace_dir,
        )
        created["attached_to_workspace"] = True
        created["sidecar_link"] = SIDECAR_URI
    return created


@mcp.tool(
    annotations=_tool_annotations(
        title="Delete Gemini Notebooks",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def notebook_delete(
    notebook_ids: list[str],
    confirm: bool = False,
    engine: str = "auto",
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Delete one or more Gemini Notebooks via GCP v1alpha `batchDelete` or RPC bridge (`confirm=True` required)."""
    if not notebook_ids:
        raise ValueError("`notebook_ids` must contain at least one notebook ID.")
    clean_ids = [_extract_notebook_id(nid) for nid in notebook_ids]
    selected_engine, bundle = resolve_engine_for_capability(
        OperationCapability.DELETE_NOTEBOOK,
        engine=engine,
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(selected_engine, OperationCapability.DELETE_NOTEBOOK, bundle):
        return blocked

    if not confirm:
        return {
            "status": "confirmation_required",
            "action": "delete_notebooks",
            "targets": clean_ids,
            "notebook_ids": clean_ids,
            "message": (
                "Deleting one or more notebooks is permanent. "
                "Re-run with `confirm=True` to proceed."
            ),
            "engine": selected_engine,
            "compliance_status": COMPLIANCE_BY_ENGINE.get(
                selected_engine, "unofficial_rpc_grey_area"
            ),
        }

    try:
        if selected_engine == "gcp_enterprise_rest":
            res = await bundle.enterprise.batch_delete_notebooks(clean_ids)
            out: dict[str, Any] = {
                "engine": "gcp_enterprise_rest",
                "compliance_status": "official_google_cloud_api",
                "deleted": clean_ids,
                "result": res,
            }
        else:
            out = await bundle.rpc.delete_notebooks(clean_ids)
            out.setdefault("compliance_status", "unofficial_rpc_grey_area")
    except NotebookNotFoundError as exc:
        return _notebook_not_found_response(exc, clean_ids[0], selected_engine, workspace_dir)
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, selected_engine)

    prune_sync_ledger_notebooks(clean_ids, workspace_dir=workspace_dir)
    deleted_set = set(clean_ids)
    binding, _ = load_workspace_binding_safe(workspace_dir)
    if binding:
        remaining_aliases = {
            k: v
            for k, v in binding.aliases.items()
            if _extract_notebook_id(v) not in deleted_set
        }
        if _extract_notebook_id(binding.notebook_id) in deleted_set:
            clear_workspace_binding(workspace_dir)
            out["detached_from_workspace"] = True
        elif remaining_aliases != binding.aliases:
            binding.aliases = remaining_aliases
            save_workspace_binding(binding, workspace_dir)
    return out


@mcp.tool(
    annotations=_tool_annotations(
        title="Rename Gemini Notebook",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
async def notebook_rename(
    new_title: str,
    notebook_id: str | None = None,
    engine: str = "auto",
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Rename a Gemini Notebook via Official API v1 (`PATCH`) or RPC bridge and update `.agents/notebook.json`."""
    target_id = _resolve_notebook_id(notebook_id, workspace_dir=workspace_dir)
    selected_engine, bundle = resolve_engine_for_capability(
        OperationCapability.RENAME_NOTEBOOK,
        engine=engine,
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(selected_engine, OperationCapability.RENAME_NOTEBOOK, bundle):
        return blocked

    try:
        if selected_engine == "google_notebook_v1":
            res = await bundle.consumer_v1.rename_notebook(target_id, new_title)
        else:
            res = await bundle.rpc.rename_notebook(target_id, new_title)
            res.setdefault("compliance_status", "unofficial_rpc_grey_area")
    except GoogleNotebookV1Error as exc:
        return _v1_error_response(exc, notebook_id=target_id, workspace_dir=workspace_dir)
    except NotebookNotFoundError as exc:
        return _notebook_not_found_response(exc, target_id, selected_engine, workspace_dir)
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, selected_engine)

    binding, _ = load_workspace_binding_safe(workspace_dir)
    if binding and _extract_notebook_id(binding.notebook_id) == target_id:
        binding.title = new_title
        save_workspace_binding(binding, workspace_dir=workspace_dir)
    return res


@mcp.tool(
    annotations=_tool_annotations(
        title="Share Gemini Notebook",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
async def notebook_share(
    email: str | None = None,
    role: str = "PROJECT_ROLE_READER",
    public: bool | None = None,
    notify_via_email: bool = True,
    confirm: bool = False,
    notebook_id: str | None = None,
    engine: str = "auto",
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Share a Gemini Notebook with one person, or open or close its public link.

    - `email`: gives access to that person only. `role` is `PROJECT_ROLE_READER`,
      `PROJECT_ROLE_WRITER`, or `PROJECT_ROLE_NOT_SHARED` to revoke. The public link does not change.
    - `public=True`: anyone with the link can read the notebook (`confirm=True` required).
      `public=False`: closes the link.
    """
    email = (email or "").strip() or None
    if email is None and public is None:
        raise ValueError(
            "Nothing to share: pass `email` to give one person access, or `public=True` / "
            "`public=False` to open or close the public link."
        )
    if email and public:
        raise ValueError(
            "Pass either `email` (one person) or `public=True` (anyone with the link), not both."
        )
    if email and not _EMAIL_RE.fullmatch(email):
        raise ValueError(f"Invalid email address {email!r}: expected a single address.")

    target_id = _resolve_notebook_id(notebook_id, workspace_dir=workspace_dir)
    cap = (
        OperationCapability.SHARE_NOTEBOOK_EMAIL
        if email
        else OperationCapability.SHARE_NOTEBOOK_PUBLIC
    )
    selected_engine, bundle = resolve_engine_for_capability(
        cap,
        engine=engine,
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(selected_engine, cap, bundle):
        return blocked

    try:
        if selected_engine == "gcp_enterprise_rest" and email:
            res = await bundle.enterprise.share_notebook(
                notebook_id=target_id,
                email=email,
                role=role,
                notify_via_email=notify_via_email,
            )
            return {
                "engine": "gcp_enterprise_rest",
                "compliance_status": "official_google_cloud_api",
                "notebookId": target_id,
                "result": res,
            }
        if bundle.strict_official_only:
            return official_api_limitation_response(cap, strict_official_only=True)
        if email:
            res = await bundle.rpc.share_notebook_with_user(
                notebook_id=target_id,
                email=email,
                role=role,
                notify=notify_via_email,
            )
        elif public and not confirm:
            return _confirmation_required(
                "make_notebook_public",
                [target_id],
                "Anyone with the link will be able to read this notebook and its sources. "
                "Ask the user, then re-run with `confirm=True`.",
                selected_engine,
            )
        else:
            res = await bundle.rpc.share_notebook(notebook_id=target_id, public=bool(public))
        res.setdefault("compliance_status", "unofficial_rpc_grey_area")
        return res
    except NotebookNotFoundError as exc:
        return _notebook_not_found_response(exc, target_id, selected_engine, workspace_dir)
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, selected_engine)


# =============================================================================
# 3. Tri-Engine Source Ingestion, Sync & Passage Search Tools
# =============================================================================


@mcp.tool(
    annotations=_tool_annotations(
        title="Sync Workspace Files to Notebook",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
async def notebook_sync_files(
    file_paths: list[str],
    notebook_id: str | None = None,
    wait: bool = False,
    engine: str = "auto",
    workspace_dir: str | None = None,
    force: bool = False,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Upload project files (.md, .pdf, .txt, .docx, .pptx, .xlsx, audio, images) to a Gemini Notebook.

    Files outside the project and known credential files are refused, and then nothing is
    uploaded. Unchanged files matching the local SHA-256 fingerprint ledger
    (`.agents/notebook_sync.json`) are skipped unless `force=True`. Pass the project's
    absolute path as `workspace_dir` if this server runs elsewhere.
    """
    target_id = _resolve_notebook_id(notebook_id, workspace_dir=workspace_dir)
    selected_engine, bundle = resolve_engine_for_capability(
        OperationCapability.UPLOAD_FILE_SOURCE,
        engine=engine,
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(selected_engine, OperationCapability.UPLOAD_FILE_SOURCE, bundle):
        return blocked

    # Check the whole batch first: a refused file must not leave the others already uploaded.
    validated_paths = [
        validate_workspace_file_path(fpath, workspace_dir=workspace_dir) for fpath in file_paths
    ]
    ws_root = resolve_workspace_dir(workspace_dir)
    ledger = load_sync_ledger(ws_root)
    nb_entries = dict(ledger.get(target_id, {}))
    results: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    total_files = len(validated_paths)
    if total_files > 0:
        await _emit_progress(
            ctx,
            0.0,
            float(total_files),
            f"Starting sync of {total_files} file(s)",
        )
    try:
        for idx, (fpath, validated_path) in enumerate(
            zip(file_paths, validated_paths, strict=True),
            start=1,
        ):
            rel_key = validated_path.relative_to(ws_root).as_posix()
            digest = compute_file_sha256(validated_path)
            prev = nb_entries.get(rel_key)
            if not force and isinstance(prev, dict) and prev.get("sha256") == digest:
                skipped.append(
                    {
                        "file": fpath,
                        "sha256": digest,
                        "reason": "unchanged_fingerprint",
                        "source_id": prev.get("source_id"),
                    }
                )
                await _emit_progress(
                    ctx,
                    float(idx),
                    float(total_files),
                    f"Skipped unchanged {validated_path.name} ({idx}/{total_files})",
                )
                continue

            if selected_engine == "gcp_enterprise_rest":
                res = await bundle.enterprise.upload_file_source(
                    notebook_id=target_id,
                    file_path=validated_path,
                    workspace_dir=workspace_dir,
                )
            elif selected_engine == "google_notebook_v1":
                res = await bundle.consumer_v1.upload_file_source(
                    notebook_id=target_id,
                    file_path=validated_path,
                    wait=wait,
                    workspace_dir=workspace_dir,
                )
            else:
                res = await bundle.rpc.upload_file_source(
                    notebook_id=target_id,
                    file_path=validated_path,
                    wait=wait,
                    workspace_dir=workspace_dir,
                )

            source_id = _extract_uploaded_source_id(res) if isinstance(res, dict) else None
            nb_entries[rel_key] = {
                "sha256": digest,
                "source_id": source_id,
                "title": validated_path.name,
                "size": validated_path.stat().st_size,
            }
            ledger[target_id] = nb_entries
            save_sync_ledger(ledger, ws_root)
            results.append({"file": fpath, "sha256": digest, "result": res})
            await _emit_progress(
                ctx,
                float(idx),
                float(total_files),
                f"Uploaded {validated_path.name} ({idx}/{total_files})",
            )
    except GoogleNotebookV1Error as exc:
        return _v1_error_response(exc, notebook_id=target_id, workspace_dir=workspace_dir)
    except NotebookNotFoundError as exc:
        return _notebook_not_found_response(exc, target_id, selected_engine, workspace_dir)
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, selected_engine)

    return {
        "engine": selected_engine,
        "compliance_status": COMPLIANCE_BY_ENGINE.get(selected_engine, "unofficial_rpc_grey_area"),
        "notebook_id": target_id,
        "uploaded": results,
        "skipped": skipped,
        "uploaded_count": len(results),
        "skipped_count": len(skipped),
    }


@mcp.tool(
    annotations=_tool_annotations(
        title="Add Source to Notebook",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def notebook_add_source(
    source_type: str,
    value: str,
    title: str = "Workspace Source",
    mime_type: str = "application/vnd.google-apps.document",
    notebook_id: str | None = None,
    wait: bool = False,
    engine: str = "auto",
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Add a text, web URL, YouTube video, or Google Drive document to a Gemini Notebook (Tri-Engine).

    Args:
        source_type: One of 'text', 'web', 'youtube', or 'gdrive'.
        value: Raw text content, URL, YouTube URL, or Google Drive documentId.
        title: Display name for the source.
        mime_type: Used for `gdrive` (or optional MIME override for `text`).
        notebook_id: Target notebook ID or workspace alias (defaults to workspace-attached notebook).
        wait: Wait for source processing/indexing to complete where supported.
        engine: 'auto', 'google_notebook_v1' ('official'), 'gcp_rest', or 'rpc_bridge'.
        workspace_dir: Optional workspace directory override.
    """
    target_id = _resolve_notebook_id(notebook_id, workspace_dir=workspace_dir)
    cap = (
        OperationCapability.ADD_SOURCE_GDRIVE
        if source_type == "gdrive"
        else OperationCapability.ADD_SOURCE_STANDARD
    )
    selected_engine, bundle = resolve_engine_for_capability(
        cap,
        engine=engine,
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(selected_engine, cap, bundle):
        return blocked

    if selected_engine == "gcp_enterprise_rest":
        if source_type == "text":
            user_content: dict[str, Any] = {
                "textContent": {"sourceName": title, "content": value}
            }
        elif source_type == "web":
            user_content = {"webContent": {"url": value, "sourceName": title}}
        elif source_type == "youtube":
            user_content = {"videoContent": {"youtubeUrl": value}}
        elif source_type == "gdrive":
            user_content = {
                "googleDriveContent": {
                    "documentId": value,
                    "mimeType": mime_type,
                    "sourceName": title,
                }
            }
        else:
            raise ValueError(
                f"Unsupported source_type '{source_type}'. Expected 'text', 'web', 'youtube', or 'gdrive'."
            )

        res = await bundle.enterprise.batch_create_sources(
            notebook_id=target_id,
            user_contents=[user_content],
        )
        res.setdefault("engine", "gcp_enterprise_rest")
        res.setdefault("compliance_status", "official_google_cloud_api")
        return res

    if selected_engine == "google_notebook_v1":
        try:
            text_mime = mime_type if mime_type != "application/vnd.google-apps.document" else None
            return await bundle.consumer_v1.add_source(
                notebook_id=target_id,
                source_type=source_type,
                value=value,
                title=title,
                mime_type=text_mime,
                wait=wait,
            )
        except UnsupportedOfficialOperationError:
            return official_api_limitation_response(cap, strict_official_only=bundle.strict_official_only)
        except GoogleNotebookV1Error as exc:
            return _v1_error_response(exc, notebook_id=target_id, workspace_dir=workspace_dir)

    try:
        res = await bundle.rpc.add_source(
            notebook_id=target_id,
            source_type=source_type,
            value=value,
            title=title,
            mime_type=mime_type,
            wait=wait,
        )
        res.setdefault("compliance_status", "unofficial_rpc_grey_area")
        return res
    except NotebookNotFoundError as exc:
        return _notebook_not_found_response(exc, target_id, "rpc_bridge", workspace_dir)
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, "rpc_bridge")


@mcp.tool(
    annotations=_tool_annotations(
        title="Delete Notebook Sources",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def notebook_delete_sources(
    source_ids: list[str],
    notebook_id: str | None = None,
    confirm: bool = False,
    engine: str = "auto",
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Delete one or more sources from a Gemini Notebook (`confirm=True` required)."""
    if not source_ids:
        raise ValueError("`source_ids` must contain at least one source ID.")
    clean_source_ids = [extract_and_validate_resource_id(sid, "source_id") for sid in source_ids]
    target_id = _resolve_notebook_id(notebook_id, workspace_dir=workspace_dir)
    selected_engine, bundle = resolve_engine_for_capability(
        OperationCapability.DELETE_SOURCES,
        engine=engine,
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(selected_engine, OperationCapability.DELETE_SOURCES, bundle):
        return blocked

    if not confirm:
        return {
            "status": "confirmation_required",
            "action": "delete_sources",
            "notebook_id": target_id,
            "targets": clean_source_ids,
            "source_ids": clean_source_ids,
            "message": (
                "Deleting sources from a notebook is permanent. "
                "Re-run with `confirm=True` to proceed."
            ),
            "engine": selected_engine,
            "compliance_status": COMPLIANCE_BY_ENGINE.get(
                selected_engine, "unofficial_rpc_grey_area"
            ),
        }

    try:
        if selected_engine == "gcp_enterprise_rest":
            res = await bundle.enterprise.batch_delete_sources(
                notebook_id=target_id,
                source_ids=clean_source_ids,
            )
            prune_sync_ledger_sources(target_id, clean_source_ids, workspace_dir=workspace_dir)
            return {
                "engine": "gcp_enterprise_rest",
                "compliance_status": "official_google_cloud_api",
                "notebookId": target_id,
                "deletedSourceIds": clean_source_ids,
                "result": res,
            }
        res = await bundle.rpc.delete_sources(notebook_id=target_id, source_ids=clean_source_ids)
        prune_sync_ledger_sources(target_id, clean_source_ids, workspace_dir=workspace_dir)
        res.setdefault("compliance_status", "unofficial_rpc_grey_area")
        return res
    except NotebookNotFoundError as exc:
        return _notebook_not_found_response(exc, target_id, selected_engine, workspace_dir)
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, selected_engine)


@mcp.tool(
    annotations=_tool_annotations(
        title="Search Gemini Notebook Passages",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
async def notebook_search_sources(
    query: str,
    notebook_id: str | None = None,
    source_ids: list[str] | None = None,
    limit: int = 10,
    max_chars: int | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Search indexed passages across a Gemini Notebook's sources and return ranked chunks."""
    char_limit = _validate_max_chars(max_chars, DEFAULT_SEARCH_SOURCES_MAX_CHARS)
    target_id = _resolve_notebook_id(notebook_id, workspace_dir=workspace_dir)
    if source_ids is not None and len(source_ids) == 0:
        return _no_active_sources_response(target_id)
    if source_ids is None:
        binding, _ = load_workspace_binding_safe(workspace_dir)
        if binding and _extract_notebook_id(binding.notebook_id) == target_id:
            if binding.no_active_sources:
                return _no_active_sources_response(target_id)
            if binding.active_source_ids:
                source_ids = binding.active_source_ids

    selected_engine, bundle = resolve_engine_for_capability(
        OperationCapability.SEARCH_SOURCES,
        engine="auto",
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(selected_engine, OperationCapability.SEARCH_SOURCES, bundle):
        return blocked

    try:
        res = await bundle.rpc.search_sources(
            notebook_id=target_id,
            query=query,
            source_ids=source_ids,
            limit=limit,
        )
        res.setdefault("compliance_status", "unofficial_rpc_grey_area")
        return _apply_search_sources_limit(res, char_limit)
    except NotebookNotFoundError as exc:
        return _notebook_not_found_response(exc, target_id, "rpc_bridge", workspace_dir)
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, "rpc_bridge")


@mcp.tool(
    annotations=_tool_annotations(
        title="Get Source Full Text",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
async def notebook_get_source_text(
    source_id: str,
    notebook_id: str | None = None,
    include_guide: bool = False,
    max_chars: int | None = None,
    offset: int = 0,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Fetch indexed text (and optional AI summary/keywords guide) of a source with pagination."""
    char_limit = _validate_max_chars(max_chars, DEFAULT_SOURCE_TEXT_MAX_CHARS)
    start_offset = _validate_offset(offset)
    target_id = _resolve_notebook_id(notebook_id, workspace_dir=workspace_dir)
    selected_engine, bundle = resolve_engine_for_capability(
        OperationCapability.GET_SOURCE_TEXT,
        engine="auto",
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(selected_engine, OperationCapability.GET_SOURCE_TEXT, bundle):
        return blocked

    try:
        res = await bundle.rpc.get_source_fulltext(
            notebook_id=target_id,
            source_id=source_id,
            include_guide=include_guide,
        )
        res.setdefault("compliance_status", "unofficial_rpc_grey_area")
        return _apply_source_text_limit(res, char_limit, start_offset)
    except NotebookNotFoundError as exc:
        return _notebook_not_found_response(exc, target_id, "rpc_bridge", workspace_dir)
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, "rpc_bridge")


# =============================================================================
# 4. Grounded Conversational Q&A (`notebook_query`)
# =============================================================================


async def _query_enterprise_app(
    bundle: EngineBundle,
    target_id: str,
    question: str,
    source_ids: list[str] | None,
    conversation_id: str | None,
    save_as_note: bool,
) -> dict[str, Any]:
    """Query the Discovery Engine app and label the answer, which no notebook or source limits."""
    res = await bundle.enterprise.query_enterprise(question=question, session_id=conversation_id)
    res.setdefault("compliance_status", "official_google_cloud_api")
    res["answer_scope"] = ENTERPRISE_ANSWER_SCOPE
    res["requested_notebook_id"] = target_id
    res["warning"] = ENTERPRISE_ANSWER_WARNING
    requested = {"source_ids": source_ids, "save_as_note": save_as_note}
    if ignored := [name for name, value in requested.items() if value]:
        res["ignored_parameters"] = ignored
    return res


async def _query_enterprise_interact_sources(
    bundle: EngineBundle,
    target_id: str,
    question: str,
    source_ids: list[str] | None,
    conversation_id: str | None,
    save_as_note: bool,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Query notebook sources via opt-in Enterprise v1alpha `notebooks:interactSources`."""
    try:
        res = await bundle.enterprise.interact_sources(
            notebook_id=target_id,
            question=question,
            source_ids=source_ids,
        )
    except NotebookNotFoundError as exc:
        return _notebook_not_found_response(exc, target_id, "gcp_enterprise_rest", workspace_dir)
    except httpx.HTTPStatusError as exc:
        if bundle.enterprise.engine_id:
            fallback = await _query_enterprise_app(
                bundle,
                target_id,
                question,
                source_ids,
                conversation_id,
                save_as_note,
            )
            fallback["interact_sources_error"] = str(exc)
            return fallback
        return {
            "status": "official_api_error",
            "http_status": exc.response.status_code,
            "engine": "gcp_enterprise_rest",
            "compliance_status": "official_google_cloud_api",
            "error": str(exc),
            "remediation": INTERACT_SOURCES_REMEDIATION,
            "sidecar_link": SIDECAR_URI,
        }

    res.setdefault("compliance_status", "official_google_cloud_api")
    requested = {"conversation_id": conversation_id, "save_as_note": save_as_note}
    if ignored := [name for name, value in requested.items() if value]:
        res["ignored_parameters"] = ignored
    return res


async def _execute_single_notebook_query(
    bundle: EngineBundle,
    selected_engine: str,
    target_id: str,
    question: str,
    source_ids: list[str] | None,
    conversation_id: str | None,
    save_as_note: bool,
    note_title: str | None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Execute a grounded query against a single resolved notebook using `bundle`."""
    enterprise_args = (bundle, target_id, question, source_ids, conversation_id, save_as_note)
    if selected_engine == "gcp_enterprise_rest":
        if bundle.enterprise.enable_interact_sources:
            return await _query_enterprise_interact_sources(
                *enterprise_args,
                workspace_dir=workspace_dir,
            )
        if bundle.enterprise.engine_id:
            return await _query_enterprise_app(*enterprise_args)

    try:
        res = await bundle.rpc.query_notebook(
            notebook_id=target_id,
            question=question,
            source_ids=source_ids,
            conversation_id=conversation_id,
            save_as_note=save_as_note,
            note_title=note_title,
        )
    except NotebookNotFoundError as exc:
        return _notebook_not_found_response(exc, target_id, selected_engine, workspace_dir)
    except NotebookAuthRequiredError as exc:
        if bundle.enterprise.project_number and bundle.enterprise.enable_interact_sources:
            return await _query_enterprise_interact_sources(
                *enterprise_args,
                workspace_dir=workspace_dir,
            )
        if bundle.enterprise.project_number and bundle.enterprise.engine_id:
            return await _query_enterprise_app(*enterprise_args)
        return _auth_error_response(exc, "rpc_bridge")

    if res.get("status") == "rpc_unavailable" and bundle.enterprise.project_number:
        if bundle.enterprise.enable_interact_sources:
            return await _query_enterprise_interact_sources(
                *enterprise_args,
                workspace_dir=workspace_dir,
            )
        if bundle.enterprise.engine_id:
            return await _query_enterprise_app(*enterprise_args)
    res.setdefault("compliance_status", "unofficial_rpc_grey_area")
    return res


@mcp.tool(
    annotations=_tool_annotations(
        title="Query Gemini Notebook",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def notebook_query(
    question: str,
    notebook_id: str | None = None,
    notebook_ids: list[str] | None = None,
    source_ids: list[str] | None = None,
    conversation_id: str | None = None,
    save_as_note: bool = False,
    note_title: str | None = None,
    engine: str = "auto",
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Ask a grounded question against one or up to 5 Gemini Notebooks concurrently.

    - Single-notebook mode (default): uses `notebook_id` (or `.agents/notebook.json`),
      automatically filters to `active_source_ids` if `source_ids` is omitted, and
      supports `conversation_id` follow-ups and `save_as_note=True`.
    - Cross-notebook mode (`notebook_ids=[...]`): accepts up to 5 notebook IDs or
      workspace aliases, queries them concurrently (`Semaphore(3)`) with per-notebook
      error isolation, and returns `{"mode": "cross_notebook", "results": [...]}`.
    - Enterprise answers (`answer_scope: "discovery_engine_app"`) cover the whole
      `GCP_ENGINE_ID` app, not one notebook: relay their `warning` to the user.
    """
    binding, _ = load_workspace_binding_safe(workspace_dir)

    if notebook_ids is not None:
        raw_items = [str(item).strip() for item in notebook_ids if str(item).strip()]
        if not raw_items:
            raise ValueError(
                "`notebook_ids` must contain between 1 and 5 notebook IDs or aliases."
            )
        if len(raw_items) > MAX_CROSS_QUERY_NOTEBOOKS:
            raise ValueError(
                f"Cross-notebook query supports at most {MAX_CROSS_QUERY_NOTEBOOKS} "
                f"notebooks per call (got {len(raw_items)})."
            )

        resolved_targets: list[tuple[str, str]] = []
        seen_ids: set[str] = set()
        for raw_target in raw_items:
            nid = _resolve_notebook_id(raw_target, workspace_dir=workspace_dir)
            if nid not in seen_ids:
                seen_ids.add(nid)
                resolved_targets.append((raw_target, nid))

        selected_engine, bundle = resolve_engine_for_capability(
            OperationCapability.QUERY_NOTEBOOK,
            engine=engine,
            workspace_dir=workspace_dir,
        )
        if blocked := _limitation_if_blocked(selected_engine, OperationCapability.QUERY_NOTEBOOK, bundle):
            return blocked

        sem = asyncio.Semaphore(CROSS_QUERY_CONCURRENCY)

        async def _run_cross_item(raw_target: str, resolved_nid: str) -> dict[str, Any]:
            async with sem:
                nb_source_ids: list[str] | None = None
                if binding and _extract_notebook_id(binding.notebook_id) == resolved_nid:
                    if binding.no_active_sources:
                        return {
                            **_no_active_sources_response(resolved_nid),
                            "target": raw_target,
                        }
                    if binding.active_source_ids:
                        nb_source_ids = binding.active_source_ids
                try:
                    item_res = await _execute_single_notebook_query(
                        bundle=bundle,
                        selected_engine=selected_engine,
                        target_id=resolved_nid,
                        question=question,
                        source_ids=nb_source_ids,
                        conversation_id=None,
                        save_as_note=save_as_note,
                        note_title=note_title,
                        workspace_dir=workspace_dir,
                    )
                    item_res["target"] = raw_target
                    item_res["notebook_id"] = resolved_nid
                    return item_res
                except Exception as exc:  # noqa: BLE001
                    return {
                        "target": raw_target,
                        "notebook_id": resolved_nid,
                        "status": "error",
                        "engine": selected_engine,
                        "error": str(exc),
                    }

        results = list(
            await asyncio.gather(
                *(_run_cross_item(raw_t, nid) for raw_t, nid in resolved_targets)
            )
        )
        failure_statuses = {
            "error",
            "auth_required",
            "rpc_unavailable",
            "official_api_error",
            "official_api_limitation",
            "notebook_not_found",
            "no_active_sources",
        }
        failed_count = sum(1 for item in results if item.get("status") in failure_statuses)
        succeeded_count = len(results) - failed_count
        if failed_count == 0:
            overall_status = "ok"
        elif succeeded_count > 0:
            overall_status = "partial"
        else:
            overall_status = "error"

        response: dict[str, Any] = {
            "status": overall_status,
            "mode": "cross_notebook",
            "engine": selected_engine,
            "compliance_status": COMPLIANCE_BY_ENGINE.get(
                selected_engine, "unofficial_rpc_grey_area"
            ),
            "question": question,
            "notebook_count": len(results),
            "succeeded_count": succeeded_count,
            "failed_count": failed_count,
            "results": results,
        }
        if any(item.get("answer_scope") == ENTERPRISE_ANSWER_SCOPE for item in results):
            response["warning"] = (
                "These notebooks cannot be compared: results marked `answer_scope: "
                f"{ENTERPRISE_ANSWER_SCOPE}` all come from the same Discovery Engine app."
            )
        return response

    target_id = _resolve_notebook_id(notebook_id, workspace_dir=workspace_dir)
    if source_ids is not None and len(source_ids) == 0:
        return _no_active_sources_response(target_id)
    if source_ids is None and binding and _extract_notebook_id(binding.notebook_id) == target_id:
        if binding.no_active_sources:
            return _no_active_sources_response(target_id)
        if binding.active_source_ids:
            source_ids = binding.active_source_ids

    selected_engine, bundle = resolve_engine_for_capability(
        OperationCapability.QUERY_NOTEBOOK,
        engine=engine,
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(selected_engine, OperationCapability.QUERY_NOTEBOOK, bundle):
        return blocked

    return await _execute_single_notebook_query(
        bundle=bundle,
        selected_engine=selected_engine,
        target_id=target_id,
        question=question,
        source_ids=source_ids,
        conversation_id=conversation_id,
        save_as_note=save_as_note,
        note_title=note_title,
        workspace_dir=workspace_dir,
    )


# =============================================================================
# 5. Autonomous Web / Drive Research & Deep Research Tools
# =============================================================================


@mcp.tool(
    annotations=_tool_annotations(
        title="Run Autonomous Notebook Research",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def notebook_research(
    query: str,
    mode: str = "fast",
    source: str = "web",
    wait: bool = True,
    import_sources: bool = True,
    cited_only: bool = False,
    timeout: float = 600.0,
    allow_duplicate: bool = False,
    max_chars: int | None = None,
    notebook_id: str | None = None,
    create_notebook_title: str | None = None,
    workspace_dir: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Launch a Fast Research, Deep Research, or Source Discovery session on a Gemini Notebook.

    Allows the agent harness to pilot NotebookLM as an autonomous research engine:
    - Set `create_notebook_title` to spin up a brand-new notebook before launching research.
    - Set `mode='fast'` for rapid web/Drive search (~10-30s).
    - Set `mode='deep'` for exhaustive multi-step Deep Research with a synthesized Markdown report.
    - Set `mode='discover'` (or `'curious'`) for instant synchronous web source discovery.
    - Set `source='web'` or `source='drive'`.
    - When `wait=True` and `import_sources=True`, discovered sources are automatically imported
      into the notebook so you can immediately query or generate artifacts from them.
    """
    char_limit = _validate_max_chars(max_chars, DEFAULT_RESEARCH_REPORT_MAX_CHARS)
    selected_engine, bundle = resolve_engine_for_capability(
        OperationCapability.RESEARCH,
        engine="auto",
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(selected_engine, OperationCapability.RESEARCH, bundle):
        return blocked

    created_notebook: dict[str, Any] | None = None
    if create_notebook_title:
        if wait:
            await _emit_progress(
                ctx,
                5.0,
                100.0,
                f"Creating notebook {create_notebook_title!r}...",
            )
        created_notebook = await notebook_create(
            title=create_notebook_title,
            attach_to_workspace=True,
            engine="auto",
            workspace_dir=workspace_dir,
        )
        if created_notebook.get("status") in ("auth_required", "official_api_error"):
            return created_notebook
        target_id = str(
            created_notebook.get("notebookId")
            or created_notebook.get("name", "").split("/")[-1]
        )
    else:
        target_id = _resolve_notebook_id(notebook_id, workspace_dir=workspace_dir)

    try:
        research_kwargs: dict[str, Any] = {
            "notebook_id": target_id,
            "query": query,
            "mode": mode,
            "source": source,
            "wait": wait,
            "import_sources": import_sources,
            "cited_only": cited_only,
            "timeout": timeout,
            "allow_duplicate": allow_duplicate,
        }
        progress_cb = _make_progress_callback(ctx)
        if progress_cb is not None and _accepts_progress_callback(bundle.rpc.run_research):
            research_kwargs["progress_callback"] = progress_cb
        res = await bundle.rpc.run_research(**research_kwargs)
    except NotebookNotFoundError as exc:
        return _notebook_not_found_response(exc, target_id, "rpc_bridge", workspace_dir)
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, "rpc_bridge")

    if created_notebook:
        res["created_notebook"] = created_notebook
    res.setdefault("compliance_status", "unofficial_rpc_grey_area")
    return _apply_research_limit(res, char_limit)


@mcp.tool(
    annotations=_tool_annotations(
        title="Check or Import Research Status",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def notebook_research_status(
    task_id: str | None = None,
    report_id: str | None = None,
    poll_task_id: str | None = None,
    wait: bool = False,
    import_sources: bool = False,
    cited_only: bool = False,
    timeout: float = 600.0,
    allow_duplicate: bool = False,
    cancel: bool = False,
    max_chars: int | None = None,
    notebook_id: str | None = None,
    workspace_dir: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Check status, wait for completion, import sources from, or cancel a Fast/Deep Research run."""
    char_limit = _validate_max_chars(max_chars, DEFAULT_RESEARCH_REPORT_MAX_CHARS)
    target_id = _resolve_notebook_id(notebook_id, workspace_dir=workspace_dir)
    selected_engine, bundle = resolve_engine_for_capability(
        OperationCapability.RESEARCH,
        engine="auto",
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(selected_engine, OperationCapability.RESEARCH, bundle):
        return blocked

    effective_task_id = poll_task_id or report_id or task_id
    try:
        if cancel:
            if not effective_task_id:
                raise ValueError("`task_id` (or `report_id` / `poll_task_id`) is required when `cancel=True`.")
            res = await bundle.rpc.cancel_research(notebook_id=target_id, task_id=effective_task_id)
            res.setdefault("compliance_status", "unofficial_rpc_grey_area")
            return res

        poll_kwargs: dict[str, Any] = {
            "notebook_id": target_id,
            "task_id": effective_task_id,
            "wait": wait,
            "timeout": timeout,
            "import_sources": import_sources,
            "cited_only": cited_only,
            "allow_duplicate": allow_duplicate,
        }
        progress_cb = _make_progress_callback(ctx)
        if progress_cb is not None and _accepts_progress_callback(bundle.rpc.poll_research):
            poll_kwargs["progress_callback"] = progress_cb
        res = await bundle.rpc.poll_research(**poll_kwargs)
        res.setdefault("compliance_status", "unofficial_rpc_grey_area")
        return _apply_research_limit(res, char_limit)
    except NotebookNotFoundError as exc:
        return _notebook_not_found_response(exc, target_id, "rpc_bridge", workspace_dir)
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, "rpc_bridge")


# =============================================================================
# 6. Tri-Engine Audio Overview, Studio Artifacts & Persistent Notes
# =============================================================================


@mcp.tool(
    annotations=_tool_annotations(
        title="Create Audio Overview",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def notebook_create_audio(
    episode_focus: str = "",
    language_code: str = "en",
    source_ids: list[str] | None = None,
    audio_format: str | None = None,
    audio_length: str | None = None,
    wait: bool = False,
    notebook_id: str | None = None,
    engine: str = "auto",
    workspace_dir: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Generate an Audio Overview podcast on the notebook via GCP v1alpha REST or RPC bridge."""
    target_id = _resolve_notebook_id(notebook_id, workspace_dir=workspace_dir)
    selected_engine, bundle = resolve_engine_for_capability(
        OperationCapability.CREATE_AUDIO,
        engine=engine,
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(selected_engine, OperationCapability.CREATE_AUDIO, bundle):
        return blocked

    try:
        if selected_engine == "gcp_enterprise_rest":
            if wait:
                await _emit_progress(ctx, 10.0, 100.0, "Submitting Enterprise Audio Overview...")
            res = await bundle.enterprise.create_audio_overview(
                notebook_id=target_id,
                episode_focus=episode_focus,
                language_code=language_code,
                source_ids=source_ids,
            )
            if wait:
                await _emit_progress(ctx, 100.0, 100.0, "Audio Overview submitted.")
            res.setdefault("engine", "gcp_enterprise_rest")
            res.setdefault("compliance_status", "official_google_cloud_api")
            return res

        audio_kwargs: dict[str, Any] = {
            "notebook_id": target_id,
            "episode_focus": episode_focus,
            "language_code": language_code,
            "source_ids": source_ids,
            "audio_format": audio_format,
            "audio_length": audio_length,
            "wait": wait,
        }
        progress_cb = _make_progress_callback(ctx)
        if progress_cb is not None and _accepts_progress_callback(bundle.rpc.create_audio_overview):
            audio_kwargs["progress_callback"] = progress_cb
        res = await bundle.rpc.create_audio_overview(**audio_kwargs)
        res.setdefault("compliance_status", "unofficial_rpc_grey_area")
        return res
    except NotebookNotFoundError as exc:
        return _notebook_not_found_response(exc, target_id, selected_engine, workspace_dir)
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, selected_engine)


@mcp.tool(
    annotations=_tool_annotations(
        title="Generate Studio Artifact",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def notebook_generate_artifact(
    artifact_type: str,
    instructions: str = "",
    report_format: str = "briefing_doc",
    language_code: str = "en",
    source_ids: list[str] | None = None,
    wait: bool = False,
    timeout: float = 300.0,
    options: dict[str, Any] | None = None,
    notebook_id: str | None = None,
    workspace_dir: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Generate a NotebookLM Studio Artifact (`report`, `study_guide`, `briefing_doc`, `blog_post`, `mind_map`, `quiz`, `flashcards`, `slide_deck`, `data_table`, `infographic`, `video`, `audio`)."""
    target_id = _resolve_notebook_id(notebook_id, workspace_dir=workspace_dir)
    selected_engine, bundle = resolve_engine_for_capability(
        OperationCapability.GENERATE_ARTIFACT,
        engine="auto",
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(selected_engine, OperationCapability.GENERATE_ARTIFACT, bundle):
        return blocked

    try:
        gen_kwargs: dict[str, Any] = {
            "notebook_id": target_id,
            "artifact_type": artifact_type,
            "instructions": instructions,
            "report_format": report_format,
            "language_code": language_code,
            "source_ids": source_ids,
            "wait": wait,
            "timeout": timeout,
        }
        if options is not None:
            gen_kwargs["options"] = options
        progress_cb = _make_progress_callback(ctx)
        if progress_cb is not None and _accepts_progress_callback(bundle.rpc.generate_artifact):
            gen_kwargs["progress_callback"] = progress_cb
        res = await bundle.rpc.generate_artifact(**gen_kwargs)
        res.setdefault("compliance_status", "unofficial_rpc_grey_area")
        return res
    except NotebookNotFoundError as exc:
        return _notebook_not_found_response(exc, target_id, "rpc_bridge", workspace_dir)
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, "rpc_bridge")


@mcp.tool(
    annotations=_tool_annotations(
        title="Manage Studio Artifacts",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def notebook_artifacts(
    action: str = "list",
    artifact_type: str | None = None,
    artifact_id: str | None = None,
    output_path: str | None = None,
    output_format: str | None = None,
    export_type: str = "docs",
    title: str = "Export",
    slide_index: int | None = None,
    prompt: str = "",
    wait: bool = False,
    timeout: float = 300.0,
    confirm: bool = False,
    notebook_id: str | None = None,
    workspace_dir: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Manage Studio artifacts: `list`, `download` into workspace, `export` to Docs/Sheets, `revise_slide`, or `delete`.

    `confirm=True` is required to `delete`, and to `download` over an existing file. Downloads stay
    inside the project: pass its absolute path as `workspace_dir` if this server runs elsewhere.
    """
    act = (action or "list").lower().strip().replace("-", "_")
    cap_map = {
        "list": OperationCapability.LIST_ARTIFACTS,
        "download": OperationCapability.DOWNLOAD_ARTIFACT,
        "export": OperationCapability.EXPORT_ARTIFACT,
        "revise_slide": OperationCapability.REVISE_ARTIFACT,
        "delete": OperationCapability.DELETE_ARTIFACT,
    }
    cap = cap_map.get(act)
    if cap is None:
        raise ValueError(
            f"Unsupported artifact action '{action}'. Expected one of: "
            "'list', 'download', 'export', 'revise_slide', 'delete'."
        )

    target_id = _resolve_notebook_id(notebook_id, workspace_dir=workspace_dir)
    selected_engine, bundle = resolve_engine_for_capability(
        cap,
        engine="auto",
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(selected_engine, cap, bundle):
        return blocked

    try:
        if act == "list":
            res = await bundle.rpc.list_artifacts(
                notebook_id=target_id,
                artifact_type=artifact_type,
            )
        elif act == "download":
            if not artifact_type or not artifact_type.strip():
                raise ValueError("`artifact_type` is required when `action == 'download'`.")
            if not output_path or not output_path.strip():
                raise ValueError("`output_path` is required when `action == 'download'`.")
            dl_kwargs: dict[str, Any] = {
                "notebook_id": target_id,
                "artifact_type": artifact_type,
                "output_path": output_path,
                "artifact_id": artifact_id,
                "output_format": output_format,
                "workspace_dir": workspace_dir,
                "overwrite": confirm,
            }
            progress_cb = _make_progress_callback(ctx)
            if progress_cb is not None and _accepts_progress_callback(bundle.rpc.download_artifact):
                dl_kwargs["progress_callback"] = progress_cb
            res = await bundle.rpc.download_artifact(**dl_kwargs)
        elif act == "export":
            if not artifact_id or not artifact_id.strip():
                raise ValueError("`artifact_id` is required when `action == 'export'`.")
            res = await bundle.rpc.export_artifact(
                notebook_id=target_id,
                artifact_id=artifact_id,
                title=title,
                export_type=export_type,
            )
        elif act == "revise_slide":
            if not artifact_id or not artifact_id.strip():
                raise ValueError("`artifact_id` is required when `action == 'revise_slide'`.")
            if slide_index is None:
                raise ValueError("`slide_index` (0-based) is required when `action == 'revise_slide'`.")
            if not prompt or not prompt.strip():
                raise ValueError("`prompt` is required when `action == 'revise_slide'`.")
            rev_kwargs: dict[str, Any] = {
                "notebook_id": target_id,
                "artifact_id": artifact_id,
                "slide_index": slide_index,
                "prompt": prompt,
                "wait": wait,
                "timeout": timeout,
            }
            progress_cb = _make_progress_callback(ctx)
            if progress_cb is not None and _accepts_progress_callback(bundle.rpc.revise_slide):
                rev_kwargs["progress_callback"] = progress_cb
            res = await bundle.rpc.revise_slide(**rev_kwargs)
        else:
            if not artifact_id or not artifact_id.strip():
                raise ValueError("`artifact_id` is required when `action == 'delete'`.")
            clean_aid = extract_and_validate_resource_id(artifact_id, "artifact_id")
            if not confirm:
                return {
                    "status": "confirmation_required",
                    "action": "delete_artifact",
                    "notebook_id": target_id,
                    "artifact_id": clean_aid,
                    "targets": [clean_aid],
                    "message": (
                        "Deleting a Studio artifact is permanent. "
                        "Re-run with `confirm=True` to proceed."
                    ),
                    "engine": selected_engine,
                    "compliance_status": COMPLIANCE_BY_ENGINE.get(
                        selected_engine, "unofficial_rpc_grey_area"
                    ),
                }
            res = await bundle.rpc.delete_artifact(
                notebook_id=target_id,
                artifact_id=clean_aid,
            )
        res.setdefault("compliance_status", "unofficial_rpc_grey_area")
        return res
    except OutputFileExistsError as exc:
        return _overwrite_confirmation(exc, selected_engine)
    except NotebookNotFoundError as exc:
        return _notebook_not_found_response(exc, target_id, "rpc_bridge", workspace_dir)
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, "rpc_bridge")


@mcp.tool(
    annotations=_tool_annotations(
        title="Manage Notebook Notes",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def notebook_notes(
    action: str = "list",
    title: str = "Agent Note",
    content: str = "",
    note_id: str | None = None,
    confirm: bool = False,
    notebook_id: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Manage persistent notes inside a Gemini Notebook.

    `action`: 'list', 'get', 'create', 'update', or 'delete' (`confirm=True` required).
    """
    act = action.lower().strip()
    target_id = _resolve_notebook_id(notebook_id, workspace_dir=workspace_dir)
    selected_engine, bundle = resolve_engine_for_capability(
        OperationCapability.MANAGE_NOTES,
        engine="auto",
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(selected_engine, OperationCapability.MANAGE_NOTES, bundle):
        return blocked
    if act == "delete" and not confirm:
        if not note_id:
            raise ValueError("`note_id` is required when `action == 'delete'`.")
        return _confirmation_required(
            "delete_note",
            [note_id],
            "Deleting a note is permanent. Re-run with `confirm=True` to proceed.",
            selected_engine,
        )

    try:
        res = await bundle.rpc.manage_notes(
            notebook_id=target_id,
            action=act,
            title=title,
            content=content,
            note_id=note_id,
        )
        res.setdefault("compliance_status", "unofficial_rpc_grey_area")
        return res
    except NotebookNotFoundError as exc:
        return _notebook_not_found_response(exc, target_id, "rpc_bridge", workspace_dir)
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, "rpc_bridge")


@mcp.tool(
    annotations=_tool_annotations(
        title="Manage Notebook Chat & Transcripts",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def notebook_chat(
    action: str = "settings",
    goal: str | None = None,
    response_length: str | None = None,
    custom_prompt: str | None = None,
    limit: int = 100,
    max_chars: int | None = None,
    conversation_id: str | None = None,
    output_path: str | None = None,
    title: str | None = None,
    confirm: bool = False,
    notebook_id: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Manage notebook chat persona/settings, history, Markdown export, and conversation deletion.

    `confirm=True` is required to delete a conversation, and to `export` over an existing file.
    Exports stay inside the project: pass its absolute path as `workspace_dir` if this server runs elsewhere.
    """
    raw_action = (action or "settings").lower().strip().replace("-", "_")
    action_aliases = {
        "settings": "settings",
        "get_settings": "settings",
        "configure": "configure",
        "history": "history",
        "get_history": "history",
        "export": "export",
        "export_markdown": "export",
        "delete_conversation": "delete_conversation",
        "delete": "delete_conversation",
    }
    act = action_aliases.get(raw_action)
    if act is None:
        raise ValueError(
            f"Unsupported chat action '{action}'. Expected one of: "
            "'settings', 'configure', 'history', 'export', 'delete_conversation'."
        )

    char_limit: int | None = None
    if act in ("history", "export"):
        char_limit = _validate_max_chars(max_chars, DEFAULT_CHAT_MAX_CHARS)

    target_id = _resolve_notebook_id(notebook_id, workspace_dir=workspace_dir)
    selected_engine, bundle = resolve_engine_for_capability(
        OperationCapability.MANAGE_CHAT,
        engine="auto",
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(selected_engine, OperationCapability.MANAGE_CHAT, bundle):
        return blocked

    try:
        if act == "settings":
            res = await bundle.rpc.get_chat_settings(notebook_id=target_id)
        elif act == "configure":
            res = await bundle.rpc.configure_chat(
                notebook_id=target_id,
                goal=goal,
                response_length=response_length,
                custom_prompt=custom_prompt,
            )
        elif act == "history":
            res = await bundle.rpc.get_chat_history(
                notebook_id=target_id,
                limit=limit,
                conversation_id=conversation_id,
            )
            assert char_limit is not None
            res = _apply_chat_history_limit(res, char_limit)
        elif act == "export":
            res = await bundle.rpc.export_chat_markdown(
                notebook_id=target_id,
                limit=limit,
                conversation_id=conversation_id,
                output_path=output_path,
                title=title,
                workspace_dir=workspace_dir,
                overwrite=confirm,
            )
            assert char_limit is not None
            res = _apply_chat_export_limit(res, char_limit)
        else:
            if not conversation_id or not conversation_id.strip():
                raise ValueError(
                    "`conversation_id` is required when `action == 'delete_conversation'`."
                )
            clean_cid = extract_and_validate_resource_id(conversation_id, "conversation_id")
            if not confirm:
                return {
                    "status": "confirmation_required",
                    "action": "delete_conversation",
                    "notebook_id": target_id,
                    "conversation_id": clean_cid,
                    "targets": [clean_cid],
                    "message": (
                        "Deleting a chat conversation is permanent. "
                        "Re-run with `confirm=True` to proceed."
                    ),
                    "engine": selected_engine,
                    "compliance_status": COMPLIANCE_BY_ENGINE.get(
                        selected_engine, "unofficial_rpc_grey_area"
                    ),
                }
            res = await bundle.rpc.delete_chat_conversation(
                notebook_id=target_id,
                conversation_id=clean_cid,
            )
        res.setdefault("compliance_status", "unofficial_rpc_grey_area")
        return res
    except OutputFileExistsError as exc:
        return _overwrite_confirmation(exc, selected_engine)
    except NotebookNotFoundError as exc:
        return _notebook_not_found_response(exc, target_id, "rpc_bridge", workspace_dir)
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, "rpc_bridge")


@mcp.tool(
    annotations=_tool_annotations(
        title="Sync Google Drive Sources",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
async def notebook_sync_drive(
    apply: bool = False,
    source_ids: list[str] | None = None,
    notebook_id: str | None = None,
    workspace_dir: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Check Google Drive source freshness (`apply=False` preview) and optionally refresh stale sources (`apply=True`)."""
    target_id = _resolve_notebook_id(notebook_id, workspace_dir=workspace_dir)
    selected_engine, bundle = resolve_engine_for_capability(
        OperationCapability.SYNC_DRIVE_SOURCES,
        engine="auto",
        workspace_dir=workspace_dir,
    )
    if blocked := _limitation_if_blocked(
        selected_engine, OperationCapability.SYNC_DRIVE_SOURCES, bundle
    ):
        return blocked

    try:
        drive_kwargs: dict[str, Any] = {
            "notebook_id": target_id,
            "source_ids": source_ids,
            "apply": apply,
        }
        progress_cb = _make_progress_callback(ctx)
        if progress_cb is not None and _accepts_progress_callback(bundle.rpc.sync_drive_sources):
            drive_kwargs["progress_callback"] = progress_cb
        res = await bundle.rpc.sync_drive_sources(**drive_kwargs)
        res.setdefault("compliance_status", "unofficial_rpc_grey_area")
        return res
    except NotebookNotFoundError as exc:
        return _notebook_not_found_response(exc, target_id, "rpc_bridge", workspace_dir)
    except NotebookAuthRequiredError as exc:
        return _auth_error_response(exc, "rpc_bridge")


# =============================================================================
# 7. MCP Resources & Prompts (for VS Code, Antigravity 2, Cursor, Claude)
# =============================================================================


@mcp.resource(
    "notebook://status",
    name="notebook_workspace_status",
    description="Active workspace Gemini Notebook binding and Dual-Engine authentication status.",
    mime_type="application/json",
)
async def resource_notebook_status() -> str:
    status = await notebook_status()
    return json.dumps(status, indent=2, ensure_ascii=False)


@mcp.resource(
    "notebook://active",
    name="active_workspace_notebook",
    description="Metadata, AI summary, and source list for the workspace's active Gemini Notebook.",
    mime_type="application/json",
)
async def resource_active_notebook() -> str:
    details = await notebook_get()
    return json.dumps(details, indent=2, ensure_ascii=False)


@mcp.resource(
    "notebook://info/{target}",
    name="notebook_by_id_or_alias",
    description="Metadata, AI summary, and source list for a specific Gemini Notebook by ID or workspace alias.",
    mime_type="application/json",
)
async def resource_notebook_by_target(target: str) -> str:
    resolved_id = _resolve_notebook_id(target)
    details = await notebook_get(notebook_id=resolved_id)
    return json.dumps(details, indent=2, ensure_ascii=False)


@mcp.prompt(
    name="invoke_notebook",
    description="Invoke a Gemini Notebook by ID, alias, or title to ground the current coding or research task.",
)
def prompt_invoke_notebook(target: str = "", question: str = "") -> str:
    target_clause = f"target='{target}'" if target else "the active workspace notebook"
    question_clause = (
        f" and ask the grounded question: {question!r}"
        if question
        else " to load its summary, suggested topics, and sources into context"
    )
    return (
        f"Call the `notebook_invoke` MCP tool on {target_clause}{question_clause}. "
        "Cite the notebook title and specific source names in your response."
    )


@mcp.prompt(
    name="deep_research_notebook",
    description="Create or select a Gemini Notebook, run Deep Research on a topic, import cited sources, and synthesize findings.",
)
def prompt_deep_research(topic: str, notebook_title: str = "") -> str:
    create_clause = (
        f"create_notebook_title={notebook_title!r}"
        if notebook_title
        else "the active workspace notebook (or create one if none is attached)"
    )
    return (
        f"Use `notebook_research` with query={topic!r}, mode='deep', wait=True, "
        f"import_sources=True on {create_clause}. "
        "Once Deep Research completes and sources are imported, summarize the synthesized report "
        "and cite the discovered sources."
    )


def main(argv: list[str] | None = None) -> None:
    """Entrypoint for the `agy-gemini-notebook-mcp` CLI command.

    Supports `--transport stdio` (default for Antigravity 2, VS Code, Cursor, Claude Code),
    `--transport sse`, and `--transport streamable-http`.
    """
    parser = argparse.ArgumentParser(
        prog="agy-gemini-notebook-mcp",
        description="Run the Gemini Notebook MCP Server (`gemini_notebook_mcp`).",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default="stdio",
        help="MCP transport protocol (default: stdio).",
    )
    args = parser.parse_args(argv)
    mcp.run(transport=args.transport)


if __name__ == "__main__":
    main()
