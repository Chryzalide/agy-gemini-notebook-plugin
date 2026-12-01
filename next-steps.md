# Next Steps & Implementation Roadmap (`agy-gemini-notebook-plugin`)

This document tracks the remaining engineering, testing, and integration tasks required to bring `agy-gemini-notebook-plugin` from its `v0.1.0-alpha` architectural foundation to a fully functional, production-ready Antigravity 2 plugin.

---

## 1. Complete Dual-Engine Fallback (`rpc_bridge.py` & `mcp_server.py`) — ✅ COMPLETED

`GcpNotebookEnterpriseClient` (`src/agy_gemini_notebook/engines/gcp_enterprise_rest.py`) and `NotebookRpcBridge` (`src/agy_gemini_notebook/engines/rpc_bridge.py`) now provide full Dual-Engine parity, multi-IDE portability (Antigravity 2, VS Code, Cursor, Claude Code), and autonomous notebook piloting (including **Fast Research**, **Deep Research**, and **Studio Artifacts**).

### Tasks:
- [x] **Inspect `notebooklm-py` SDK signatures**:
  - Initialized the local virtual environment (`.venv`) and verified exact async methods and return objects exposed by `notebooklm.NotebookLMClient` (`notebooks`, `sources`, `chat`, `research`, `artifacts`, `notes`, `sharing`).
- [x] **Expand `NotebookRpcBridge` (`src/agy_gemini_notebook/engines/rpc_bridge.py`)**:
  - Implemented `get_notebook(notebook_id)`, `create_notebook(title)`, `delete_notebooks(notebook_ids)`, `rename_notebook(notebook_id, new_title)`, and `share_notebook(notebook_id, public, email, role)`.
  - Implemented `upload_file_source(notebook_id, file_path)`, `add_source(notebook_id, source_type, value, title)`, `delete_sources(notebook_id, source_ids)`, and `search_sources(notebook_id, query)`.
  - Implemented `run_research(notebook_id, query, mode="fast"|"deep"|"discover", source="web"|"drive", auto_import=True)`, `poll_research(...)`, and `cancel_research(...)` for autonomous Deep Research and source discovery.
  - Implemented `create_audio_overview(...)`, `generate_artifact(...)` (briefing doc, study guide, mind map, quiz, flashcards, slide deck), and `manage_notes(...)`.
- [x] **Unify Engine Routing & Multi-Environment Support in `mcp_server.py` & `cli.py`**:
  - Unified routing via `_select_engine()` across all 20 MCP tools (`notebook_status`, `notebook_attach`, `notebook_invoke`, `notebook_list`, `notebook_get`, `notebook_create`, `notebook_delete`, `notebook_rename`, `notebook_share`, `notebook_sync_files`, `notebook_add_source`, `notebook_delete_sources`, `notebook_search_sources`, `notebook_get_source_text`, `notebook_query`, `notebook_research`, `notebook_research_status`, `notebook_create_audio`, `notebook_generate_artifact`, `notebook_notes`).
  - Added MCP Resources (`notebook://status`, `notebook://active`, `notebook://info/{target}`) and MCP Prompts (`invoke_notebook`, `deep_research_notebook`) plus `--transport stdio|sse|streamable-http` support and portable `scripts/run_mcp.sh` + `agy-gemini-notebook` CLI (`src/agy_gemini_notebook/cli.py`).
- [x] **Add Enterprise Grounded Q&A Option**:
  - Implemented `GcpNotebookEnterpriseClient.query_enterprise()` pairing Engine 1 with Discovery Engine's `servingConfigs:answer` endpoint when `GCP_ENGINE_ID` is configured.

---

## 2. Make the Sidecar UI Panel Interactive (`sidecars/notebook_context_panel/`) — ✅ COMPLETED

`sidecars/notebook_context_panel/server.py` and `sidecars/notebook_context_panel/ui.html` now provide a full interactive Auxiliary Pane sidecar backed by a multithreaded local JSON API server.

### Tasks:
- [x] **Upgrade `sidecars/notebook_context_panel/server.py`**:
  - Added JSON API endpoints to the local `ThreadingHTTPServer`:
    - `GET /api/status` — Returns `describe_environment()` + `rpc_bridge` auth status + active `.agents/notebook.json` binding + discovered workspace documentation files.
    - `GET /api/notebooks` — Lists and normalizes available notebooks from the active engine (`gcp_enterprise_rest` or `rpc_bridge`).
    - `GET /api/notebook?id=<notebook_id>` — Fetches and normalizes notebook metadata, AI summary, and sources inside the selected notebook.
    - `POST /api/attach` — Saves the selected `notebook_id`, `title`, and `active_source_ids` to `.agents/notebook.json`.
    - `POST /api/sources/toggle` — Updates `active_source_ids` in `.agents/notebook.json` when a user checks or unchecks sources (or resets to all sources) in the UI.
    - `POST /api/sync` & `POST /api/create` — Uploads selected workspace documentation files and creates/attaches new notebooks directly from the Sidecar UI.
- [x] **Upgrade `sidecars/notebook_context_panel/ui.html`**:
  - Added client-side JavaScript (`fetch`) and accessible dark/light UI controls to:
    - Display live authentication status for Engine 1 (GCP REST `v1alpha`) and Engine 2 (RPC Bridge) with an engine mode selector.
    - Render a 1-click notebook switcher dropdown (`#notebook-select`) and inline "+ Create" notebook action.
    - Render accessible custom checkboxes (`.checkbox-custom` with indeterminate "Select all" state) for each source in the active notebook so users can filter which sources ground the agent's responses.
    - Provide a "Sync Workspace Docs" quick action card with selectable workspace documentation chips.

---

## 3. Dependency Setup, Linting & Unit Test Suite (`tests/`) — ✅ COMPLETED

### Tasks:
- [x] **Initialize `uv` Lockfile & Virtual Environment**:
  - Initialized `.venv` and verified clean installation of `mcp`, `httpx`, `pydantic`, `notebooklm-py`, `pytest`, `pytest-asyncio`, and `ruff`.
- [x] **Expand `tests/test_gcp_enterprise_rest.py`**:
  - Added async unit tests using `httpx.MockTransport` covering:
    - `create_notebook`, `get_notebook`, `list_recently_viewed`, `batch_delete_notebooks`, `share_notebook`.
    - `batch_create_sources` (text, web, YouTube, Google Drive payloads), `get_source`, and `batch_delete_sources`.
    - `upload_file_source` (verifying `/upload/v1alpha/.../sources:uploadFile`, `X-Goog-Upload-Protocol: raw`, `X-Goog-Upload-File-Name`, and MIME type resolution across `.md`, `.pdf`, `.pptx`, `.mp3`, `.png`).
    - `create_audio_overview`, `delete_audio_overview`, `query_enterprise`, and MCP tool routing when `GCP_PROJECT_NUMBER` is configured.
- [x] **Add `tests/test_rpc_bridge_and_mcp.py` & `tests/test_sidecar_server.py`**:
  - Mocked `NotebookLMClient` to test Dual-Engine routing, fallback behavior, Deep Research, Studio artifacts, MCP resources/prompts, and CLI `_dispatch` across MCP tools.
  - Added unit and HTTP integration tests for `sidecars/notebook_context_panel/server.py` JSON endpoints and `ui.html`.
- [x] **Run Ruff & Pytest**:
  - Verified `.venv/bin/ruff check .` (`All checks passed!`) and `.venv/bin/pytest` (`16 passed`, 0 warnings/errors).

---

## 4. Real-World Integration & Staging Validation (`staging` branch) — ✅ COMPLETED

### Tasks:
- [x] **Merge `develop` into `staging`**:
  - Merged `develop` into `staging` and pushed to `origin/staging`.
- [x] **Register Plugin in Antigravity 2**:
  - Symlinked the repository into `~/.gemini/config/plugins/gemini-notebook`.
  - Verified plugin discovery via Antigravity Language Server (`GetAllPlugins` RPC) and enabled it (`JetboxWriteState`).
  - Generated and added a square SVG plugin icon (`assets/logo.svg`) and `suggestedPrompts` in `plugin.json`.
- [x] **End-to-End Live Testing**:
  - Verified live MCP stdio JSON-RPC handshake (`scripts/run_mcp.sh`), `agy-gemini-notebook` CLI (`notebook_status`), and Sidecar HTTP server (`sidecars/notebook_context_panel/server.py`).
  - Exposed `[Gemini Notebook](sidecar://gemini-notebook/ui.html)` in the Antigravity 2 Aux Pane.
- [x] **Promote to `main` (Production Release `v0.1.0`)**:
  - Merged `staging` into `main`, tagged `v0.1.0`, pushed to `origin/main`, and switched the local workspace back to `develop`.

---

## 5. Multi-Session Handoff & Incremental Roadmap (`v1.2.0` – `v1.6.0`)

This section serves as a **self-contained handoff specification** so a new Antigravity 2 session can implement each remaining lot directly without re-investigating prior architectural decisions.

### Maintainer-Approved Principles & Constraints
- **Incremental Releases**: Ship **one distinct, versioned lot per release** (`v1.3.0`, `v1.4.0`, `v1.5.0`, `v1.6.0`) to maintain steady, transparent Git history (`develop` -> `staging` -> `main` + annotated tag).
- **Lightweight MCP Context Footprint**: Keep the MCP tool surface compact (**22 -> 24 tools total**) using consolidated action-based tools rather than 50+ single-purpose tools.
- **Mandatory Destructive Guardrails (`confirm: bool = False`)**: Require explicit `confirm=True` on destructive operations (`notebook_delete`, `notebook_delete_sources`, `notebook_artifacts(action="delete")`, `notebook_chat(action="delete_conversation")`); when `confirm=False`, return `{"status": "confirmation_required", ...}` without mutating remote state.
- **Official-First & Workspace Containment**: Preserve `NOTEBOOK_STRICT_OFFICIAL_ONLY=1`, strict workspace containment (`validate_workspace_file_path` / `validate_workspace_output_path`), 100% English repository files, zero local filesystem path leaks, and synchronized version numbers across `pyproject.toml`, `plugin.json`, `src/agy_gemini_notebook/__init__.py`, `scripts/setup.sh`, `sidecars/notebook_context_panel/ui.html`, `AGENTS.md`, and `README.md`.

---

### Lot 1 (`v1.2.0`) — Studio Artifact Lifecycle, Secure Workspace Downloads, Docs/Sheets Export & Slide Revision — ✅ COMPLETED
- [x] `validate_workspace_output_path()` in `src/agy_gemini_notebook/config.py` (workspace containment, symlink resolution, and sensitive-path overwrite protection).
- [x] `LIST_ARTIFACTS`, `DOWNLOAD_ARTIFACT`, `EXPORT_ARTIFACT`, `REVISE_ARTIFACT`, and `DELETE_ARTIFACT` capabilities in `src/agy_gemini_notebook/engines/router.py`.
- [x] `list_artifacts`, `download_artifact`, `export_artifact`, `revise_slide`, `delete_artifact`, and typed style/format `options` in `src/agy_gemini_notebook/engines/rpc_bridge.py`.
- [x] Consolidated `notebook_artifacts` MCP tool (with `confirm=True` delete guardrail) + `agy-gemini-notebook artifacts` CLI subcommands (`list`, `download`, `export`, `revise-slide`, `delete`) + `--options` on `generate`.
- [x] Dedicated test suite in `tests/test_artifacts_lot1.py` (`45 passed` total, `ruff check` clean) and updated `v1.2.0` documentation.

---

### Lot 2 (`v1.3.0`) — Multi-Notebook Cross-Query, Chat Management, Drive Freshness Sync & Destructive Confirm Guardrails — ⏳ NEXT UP (Ready to Execute)

1. **Multi-Notebook Cross-Query (`0` new MCP tools)**:
   - Extend `notebook_query` (`src/agy_gemini_notebook/mcp_server.py`) with `notebook_ids: list[str] | None = None` (accepts raw IDs or `.agents/notebook.json` aliases, capped at **5 notebooks max** per call).
   - Execute queries concurrently with bounded concurrency (`asyncio.Semaphore(3)`) and per-notebook error isolation; return `{"mode": "cross_notebook", "results": [...], ...}` preserving answers and citations per notebook.
   - Add CLI flag `--notebooks a,b` on `agy-gemini-notebook query`.

2. **Chat Management (`+1` MCP tool: `notebook_chat`)**:
   - Add `OperationCapability.MANAGE_CHAT` to `src/agy_gemini_notebook/engines/router.py` (routed to `rpc_bridge`, blocked under `NOTEBOOK_STRICT_OFFICIAL_ONLY=1`).
   - Wrap verified `notebooklm-py 0.8.5` `ChatAPI` methods in `NotebookRpcBridge`:
     - `get_settings(notebook_id)` -> `client.chat.get_settings(notebook_id)`
     - `configure(notebook_id, goal=ChatGoal.*, response_length=ChatResponseLength.*, custom_prompt=...)` using verified enums `ChatGoal` (`DEFAULT`, `CUSTOM`, `LEARNING_GUIDE`) and `ChatResponseLength` (`DEFAULT`, `SHORTER`, `LONGER`)
     - `get_history(notebook_id, limit=100, conversation_id=None)` -> `client.chat.get_history(...)`
     - `export_markdown(...)` -> format transcript as Markdown (returned in JSON and optionally written to workspace via `validate_workspace_output_path`)
     - `delete_conversation(notebook_id, conversation_id)` -> `client.chat.delete_conversation(...)` (requires `confirm=True`)
   - Expose consolidated `@mcp.tool() async def notebook_chat(action=...)` + CLI `agy-gemini-notebook chat settings|configure|history|export|delete`.

3. **Google Drive Freshness & Resync (`+1` MCP tool: `notebook_sync_drive`)**:
   - Add `OperationCapability.SYNC_DRIVE_SOURCES` to `src/agy_gemini_notebook/engines/router.py`.
   - Wrap verified `notebooklm-py 0.8.5` `SourcesAPI` methods (`check_freshness(notebook_id, source_id)` and `refresh(notebook_id, source_id)`).
   - Default `apply: bool = False` previews stale Google Drive sources; `apply=True` refreshes targeted (`source_ids`) or all stale Drive sources.
   - Expose `@mcp.tool() async def notebook_sync_drive(...)` + CLI `agy-gemini-notebook sync-drive [--apply] [--source-id ...]`.

4. **Mandatory `confirm: bool = False` on `notebook_delete` & `notebook_delete_sources`**:
   - Update `notebook_delete` and `notebook_delete_sources` in `src/agy_gemini_notebook/mcp_server.py` (and `--confirm` CLI flags if missing) so calling with `confirm=False` returns `{"status": "confirmation_required", "targets": [...], ...}` without deleting anything.

5. **Lot 2 Verification Checklist**:
   - Update `test_mcp_stdio_server_handshake` tool count in `tests/test_rpc_bridge_and_mcp.py` (`22 -> 24`).
   - Update existing delete assertions in `tests/test_gcp_enterprise_rest.py` and `tests/test_rpc_bridge_and_mcp.py` to pass `confirm=True` and verify `confirmation_required` when `confirm=False`.
   - Add `tests/test_lot2_chat_drive_crossquery.py`.
   - Bump versions to `1.3.0`, update `README.md`, `SKILL.md`, `rules/AGENTS.md`, `AGENTS.md`, and run `.venv/bin/ruff check .` + `.venv/bin/pytest -v`.

---

### Lot 3 (`v1.4.0`) — Optional OS Keyring Storage & Diagnostic `doctor` Command — ⏳ PLANNED
- [ ] Add optional `keyring>=25.0.0` extra in `pyproject.toml` and implement `src/agy_gemini_notebook/auth_store.py` supporting `NOTEBOOKLM_STORAGE_BACKEND=file|keyring` (`service="agy-gemini-notebook"`, `username="profile:<name>"`).
- [ ] In `NotebookRpcBridge._open_client()`, materialize keyring secrets into an ephemeral `0o600` temp file inside a `0o700` directory and clean it up in `finally` (concurrency-safe across async profiles without mutating global env vars).
- [ ] Add CLI `agy-gemini-notebook auth-storage status|migrate-to-keyring|migrate-to-file`.
- [ ] Implement `src/agy_gemini_notebook/doctor.py` + `agy-gemini-notebook doctor [--human]` auditing Python/`.venv`/packages, Engine 1a (ADC + `GCP_PROJECT_ID` + `notebook.googleapis.com`), Engine 1b (`GCP_PROJECT_NUMBER` + `gcloud`), Engine 2 (session + `0600`/`0700` permissions + `strict_official_only`), `.agents/notebook.json`, Antigravity 2 symlink, and Sidecar status.

---

### Lot 4 (`v1.5.0`) — Multi-Harness Installer (`setup --target`), CLI `--ai` & PyPI Release Packaging — ⏳ PLANNED
- [ ] Implement `src/agy_gemini_notebook/harness_setup.py` + `agy-gemini-notebook setup --target antigravity|vscode|cursor|claude|codex [--scope user|workspace] [--dry-run]` (non-destructive MCP JSON merge + installing bundled `SKILL.md`).
- [ ] Add `agy-gemini-notebook --ai` concise LLM command/compliance reference.
- [ ] Enrich `pyproject.toml` for PyPI (`classifiers`, `urls`, `all` extra, `[tool.hatch.build.targets.wheel.force-include]` bundling `skills/gemini-notebook/SKILL.md` and `rules/AGENTS.md` under `agy_gemini_notebook/_assets/`).
- [ ] Add `.github/workflows/ci.yml` (`ruff` + `pytest`) and `.github/workflows/release.yml` (OIDC Trusted Publishing + `uv build` wheel content audit).

---

### Lot 5 (`v1.6.0`) — Sidecar UI Artifacts Panel, Keyring Status Badge & Final Polish — ⏳ PLANNED
- [ ] Add authenticated `GET /api/artifacts` and `POST /api/artifacts/download` endpoints (`X-Sidecar-Token`, loopback origin check, `validate_workspace_output_path`) plus UI controls in `sidecars/notebook_context_panel/`.
- [ ] Surface Engine 2 storage backend badge (`Keyring` vs `File 0600`) in the Sidecar UI.
- [ ] Add concise Official-First + Workspace-Bound + 24-Tool positioning comparison section in `README.md`.
