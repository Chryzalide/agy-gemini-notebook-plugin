"""Tri-Engine Official-First Capability Router.

Prioritizes official Google APIs (`google_notebook_v1` for personal accounts and
`gcp_enterprise_rest` for Google Workspace / Enterprise) and restricts Engine 2
(`rpc_bridge`) strictly to capabilities not yet available via official APIs.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

from agy_gemini_notebook.config import (
    PluginConfig,
    WorkspaceNotebookBinding,
    load_workspace_binding_safe,
)
from agy_gemini_notebook.engines.gcp_enterprise_rest import GcpNotebookEnterpriseClient
from agy_gemini_notebook.engines.google_notebook_v1 import GoogleNotebookV1Client
from agy_gemini_notebook.engines.rpc_bridge import COMPLIANCE_NOTICE, NotebookRpcBridge


class OperationCapability(str, Enum):
    """Granular capabilities routed independently across the three engines."""

    LIST_NOTEBOOKS = "list_notebooks"
    GET_NOTEBOOK = "get_notebook"
    CREATE_NOTEBOOK = "create_notebook"
    RENAME_NOTEBOOK = "rename_notebook"
    DELETE_NOTEBOOK = "delete_notebook"
    SHARE_NOTEBOOK_EMAIL = "share_notebook_email"
    SHARE_NOTEBOOK_PUBLIC = "share_notebook_public"
    ADD_SOURCE_STANDARD = "add_source_standard"  # text, web, youtube
    ADD_SOURCE_GDRIVE = "add_source_gdrive"
    UPLOAD_FILE_SOURCE = "upload_file_source"
    DELETE_SOURCES = "delete_sources"
    SEARCH_SOURCES = "search_sources"
    GET_SOURCE_TEXT = "get_source_text"
    QUERY_NOTEBOOK = "query_notebook"
    RESEARCH = "research"
    CREATE_AUDIO = "create_audio"
    GENERATE_ARTIFACT = "generate_artifact"
    LIST_ARTIFACTS = "list_artifacts"
    DOWNLOAD_ARTIFACT = "download_artifact"
    EXPORT_ARTIFACT = "export_artifact"
    REVISE_ARTIFACT = "revise_artifact"
    DELETE_ARTIFACT = "delete_artifact"
    MANAGE_NOTES = "manage_notes"
    MANAGE_CHAT = "manage_chat"
    SYNC_DRIVE_SOURCES = "sync_drive_sources"


CONSUMER_V1_CAPABILITIES: frozenset[OperationCapability] = frozenset(
    {
        OperationCapability.LIST_NOTEBOOKS,
        OperationCapability.GET_NOTEBOOK,
        OperationCapability.CREATE_NOTEBOOK,
        OperationCapability.RENAME_NOTEBOOK,
        OperationCapability.ADD_SOURCE_STANDARD,
        OperationCapability.UPLOAD_FILE_SOURCE,
    }
)

ENTERPRISE_V1ALPHA_CAPABILITIES: frozenset[OperationCapability] = frozenset(
    {
        OperationCapability.LIST_NOTEBOOKS,
        OperationCapability.GET_NOTEBOOK,
        OperationCapability.CREATE_NOTEBOOK,
        OperationCapability.DELETE_NOTEBOOK,
        OperationCapability.SHARE_NOTEBOOK_EMAIL,
        OperationCapability.ADD_SOURCE_STANDARD,
        OperationCapability.ADD_SOURCE_GDRIVE,
        OperationCapability.UPLOAD_FILE_SOURCE,
        OperationCapability.DELETE_SOURCES,
        OperationCapability.CREATE_AUDIO,
    }
)

COMPLIANCE_BY_ENGINE: dict[str, str] = {
    "google_notebook_v1": "official_google_api_preview",
    "gcp_enterprise_rest": "official_google_cloud_api",
    "rpc_bridge": "unofficial_rpc_grey_area",
}


@dataclass
class EngineBundle:
    """Instantiated engine clients and effective workspace settings."""

    consumer_v1: GoogleNotebookV1Client
    enterprise: GcpNotebookEnterpriseClient
    rpc: NotebookRpcBridge
    binding: WorkspaceNotebookBinding | None
    config: PluginConfig
    strict_official_only: bool
    binding_error: str | None = None


def normalize_engine_preference(raw: str | None) -> str:
    """Normalize user/binding engine aliases to canonical engine identifiers."""
    pref = (raw or "auto").strip().lower()
    if pref in ("google_notebook_v1", "official", "official_v1", "v1", "consumer_v1"):
        return "google_notebook_v1"
    if pref in ("gcp_rest", "gcp_enterprise_rest", "gcp", "rest", "enterprise"):
        return "gcp_enterprise_rest"
    if pref in ("rpc_bridge", "rpc", "notebooklm"):
        return "rpc_bridge"
    return "auto"


def build_engine_bundle(workspace_dir: str | None = None) -> EngineBundle:
    """Construct the three engine clients using env config + `.agents/notebook.json`."""
    cfg = PluginConfig()
    binding, binding_error = load_workspace_binding_safe(workspace_dir)

    consumer_v1 = GoogleNotebookV1Client(
        config=cfg,
        project_id=binding.gcp_project_id if binding and binding.gcp_project_id else None,
    )
    enterprise = GcpNotebookEnterpriseClient(
        config=cfg,
        project_number=binding.gcp_project_number if binding and binding.gcp_project_number else None,
        location=binding.gcp_location if binding and binding.gcp_location else None,
        endpoint_location=(
            binding.gcp_endpoint_location if binding and binding.gcp_endpoint_location else None
        ),
        engine_id=binding.gcp_engine_id if binding and binding.gcp_engine_id else None,
        enable_interact_sources=(
            binding.gcp_enable_interact_sources
            if binding and binding.gcp_enable_interact_sources is not None
            else None
        ),
    )
    rpc = NotebookRpcBridge(config=cfg)
    strict = bool(cfg.strict_official_only or (binding and binding.strict_official_only))
    return EngineBundle(
        consumer_v1=consumer_v1,
        enterprise=enterprise,
        rpc=rpc,
        binding=binding,
        config=cfg,
        strict_official_only=strict,
        binding_error=binding_error,
    )


def _enterprise_supports(bundle: EngineBundle, capability: OperationCapability) -> bool:
    if capability in ENTERPRISE_V1ALPHA_CAPABILITIES:
        return True
    return bool(
        capability == OperationCapability.QUERY_NOTEBOOK
        and (bundle.enterprise.engine_id or bundle.enterprise.enable_interact_sources)
    )


def resolve_engine_for_capability(
    capability: OperationCapability,
    engine: str = "auto",
    workspace_dir: str | None = None,
) -> tuple[str, EngineBundle]:
    """Select the optimal engine for `capability` under Official-First priority."""
    bundle = build_engine_bundle(workspace_dir=workspace_dir)
    pref = normalize_engine_preference(engine)
    if pref == "auto" and bundle.binding and bundle.binding.engine != "auto":
        pref = normalize_engine_preference(bundle.binding.engine)

    # Explicit engine selection
    if pref == "google_notebook_v1":
        if capability in CONSUMER_V1_CAPABILITIES:
            return "google_notebook_v1", bundle
        return "official_v1_unsupported", bundle

    if pref == "gcp_enterprise_rest":
        if _enterprise_supports(bundle, capability):
            return "gcp_enterprise_rest", bundle
        if bundle.strict_official_only:
            return "strict_official_blocked", bundle
        return "rpc_bridge", bundle

    if pref == "rpc_bridge":
        if bundle.strict_official_only:
            return "strict_official_blocked", bundle
        return "rpc_bridge", bundle

    # Automatic Official-First routing
    if bundle.enterprise.project_number and _enterprise_supports(bundle, capability):
        return "gcp_enterprise_rest", bundle

    if bundle.consumer_v1.is_ready() and capability in CONSUMER_V1_CAPABILITIES:
        return "google_notebook_v1", bundle

    if bundle.strict_official_only:
        return "strict_official_blocked", bundle

    return "rpc_bridge", bundle


def describe_routing_mode(bundle: EngineBundle) -> str:
    """Return a concise label describing the active Tri-Engine routing posture."""
    if bundle.enterprise.project_number:
        return "enterprise_official"
    v1_ready = bundle.consumer_v1.is_ready()
    rpc_ready = bundle.rpc.has_saved_session()
    if bundle.strict_official_only:
        return "official_only"
    if v1_ready and rpc_ready:
        return "official_first_hybrid"
    if v1_ready:
        return "official_only"
    if rpc_ready:
        return "rpc_only"
    return "unconfigured"


def official_api_limitation_response(
    capability: OperationCapability,
    *,
    strict_official_only: bool = False,
) -> dict[str, Any]:
    """Return a structured, non-crashing diagnostic when official-only routing cannot serve `capability`."""
    if capability in CONSUMER_V1_CAPABILITIES:
        # Google exposes this operation: what blocks it is strict mode without an official engine.
        error = f"Strict official-only mode does not allow Engine 2 for `{capability.value}`."
        remediation = (
            "Connect an official engine (`notebook_login(official_api=True, project_id='...')`, or "
            "`GCP_PROJECT_NUMBER` with `notebook_login(gcloud=True)`) and use `engine='auto'`, or "
            "disable `strict_official_only`."
        )
    else:
        error = (
            f"Operation `{capability.value}` is not yet exposed by Google's official "
            "Gemini Notebook API (`notebook.googleapis.com/v1` Public Preview)."
        )
        remediation = (
            "Disable `strict_official_only` (or pass `engine='rpc_bridge'` after connecting "
            "Engine 2 via `notebook_login`) to enable Q&A, Deep Research, Studio artifacts, "
            "and full CRUD, or configure Engine 1b (`GCP_PROJECT_NUMBER`) for Enterprise features."
        )
    return {
        "status": "official_api_limitation",
        "capability": capability.value,
        "engine": "google_notebook_v1",
        "strict_official_only": strict_official_only,
        "compliance_status": "official_google_api_preview",
        "error": error,
        "roadmap_url": "https://developers.google.com/notebook/docs",
        "remediation": remediation,
        "compliance_notice": COMPLIANCE_NOTICE,
    }
