# Next Steps & Implementation Roadmap (`agy-gemini-notebook-plugin`)

This document tracks completed milestones for `agy-gemini-notebook-plugin`. The plugin is at **`v1.11.0`** (`24` consolidated MCP tools with `ToolAnnotations`, reproducible `uv.lock`, `mypy`, cross-OS CI matrix, automated GitHub Releases + PyPI publishing, first-class T3 Code support, Git worktree binding inheritance, and standalone `panel` Web UI). See Section 5 for the roadmap history.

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

## 5. Multi-Session Handoff & Incremental Roadmap (`v1.2.0` – `v1.10.0`)

This section serves as a **self-contained handoff specification** so a new Antigravity 2 session can implement each remaining lot directly without re-investigating prior architectural decisions.

### Maintainer-Approved Principles & Constraints
- **Incremental Releases**: Ship **one distinct, versioned lot per release** (`v1.2.0` – `v1.10.0`) to maintain steady, transparent Git history (`develop` -> `staging` -> `main` + annotated tag).
- **Lightweight MCP Context Footprint**: Keep the MCP tool surface compact (**22 -> 24 tools total**) using consolidated action-based tools rather than 50+ single-purpose tools.
- **Mandatory Destructive Guardrails (`confirm: bool = False`)**: Require explicit `confirm=True` on destructive operations (`notebook_delete`, `notebook_delete_sources`, `notebook_artifacts(action="delete")`, `notebook_chat(action="delete_conversation")`, `notebook_notes(action="delete")`), before opening a public link (`notebook_share(public=True)`), and before replacing an existing file; when `confirm=False`, return `{"status": "confirmation_required", ...}` without mutating remote state.
- **Official-First & Workspace Containment**: Preserve `NOTEBOOK_STRICT_OFFICIAL_ONLY=1`, strict workspace containment (`validate_workspace_file_path` / `validate_workspace_output_path`), 100% English repository files, zero local filesystem path leaks, and synchronized version numbers across `pyproject.toml`, `plugin.json`, `src/agy_gemini_notebook/__init__.py`, `scripts/setup.sh`, `sidecars/notebook_context_panel/ui.html`, `AGENTS.md`, and `README.md`.

---

### Lot 1 (`v1.2.0`) — Studio Artifact Lifecycle, Secure Workspace Downloads, Docs/Sheets Export & Slide Revision — ✅ COMPLETED
- [x] `validate_workspace_output_path()` in `src/agy_gemini_notebook/config.py` (workspace containment, symlink resolution, and sensitive-path overwrite protection).
- [x] `LIST_ARTIFACTS`, `DOWNLOAD_ARTIFACT`, `EXPORT_ARTIFACT`, `REVISE_ARTIFACT`, and `DELETE_ARTIFACT` capabilities in `src/agy_gemini_notebook/engines/router.py`.
- [x] `list_artifacts`, `download_artifact`, `export_artifact`, `revise_slide`, `delete_artifact`, and typed style/format `options` in `src/agy_gemini_notebook/engines/rpc_bridge.py`.
- [x] Consolidated `notebook_artifacts` MCP tool (with `confirm=True` delete guardrail) + `agy-gemini-notebook artifacts` CLI subcommands (`list`, `download`, `export`, `revise-slide`, `delete`) + `--options` on `generate`.
- [x] Dedicated test suite in `tests/test_artifacts_lot1.py` (`45 passed` total, `ruff check` clean) and updated `v1.2.0` documentation.

---

### Lot 2 (`v1.3.0`) — Multi-Notebook Cross-Query, Chat Management, Drive Freshness Sync & Destructive Confirm Guardrails — ✅ COMPLETED

1. **Multi-Notebook Cross-Query (`0` new MCP tools)**:
   - [x] Extended `notebook_query` (`src/agy_gemini_notebook/mcp_server.py`) with `notebook_ids: list[str] | None = None` (accepts raw IDs or `.agents/notebook.json` aliases, capped at **5 notebooks max** per call).
   - [x] Executed queries concurrently with bounded concurrency (`asyncio.Semaphore(3)`) and per-notebook error isolation; returns `{"mode": "cross_notebook", "results": [...], ...}` preserving answers and citations per notebook.
   - [x] Added CLI flag `--notebooks a,b` on `agy-gemini-notebook query`.

2. **Chat Management (`+1` MCP tool: `notebook_chat`)**:
   - [x] Added `OperationCapability.MANAGE_CHAT` to `src/agy_gemini_notebook/engines/router.py` (routed to `rpc_bridge`, blocked under `NOTEBOOK_STRICT_OFFICIAL_ONLY=1`).
   - [x] Wrapped verified `notebooklm-py 0.8.5` `ChatAPI` methods in `NotebookRpcBridge`: `get_chat_settings`, `configure_chat` (with partial-update read-modify-write preservation), `get_chat_history`, `export_chat_markdown` (workspace-safe via `validate_workspace_output_path`), and `delete_chat_conversation`.
   - [x] Exposed consolidated `@mcp.tool() async def notebook_chat(action=...)` (`confirm=True` required for `delete_conversation`) + CLI `agy-gemini-notebook chat settings|configure|history|export|delete`.

3. **Google Drive Freshness & Resync (`+1` MCP tool: `notebook_sync_drive`)**:
   - [x] Added `OperationCapability.SYNC_DRIVE_SOURCES` to `src/agy_gemini_notebook/engines/router.py`.
   - [x] Wrapped verified `notebooklm-py 0.8.5` `SourcesAPI` methods (`check_freshness(notebook_id, source_id)` and `refresh(notebook_id, source_id)`) in `NotebookRpcBridge.sync_drive_sources()`.
   - [x] Default `apply: bool = False` previews stale Google Drive sources; `apply=True` refreshes targeted (`source_ids`) or all stale Drive sources.
   - [x] Exposed `@mcp.tool() async def notebook_sync_drive(...)` + CLI `agy-gemini-notebook sync-drive [--apply] [--source-id ...]`.

4. **Mandatory `confirm: bool = False` on `notebook_delete` & `notebook_delete_sources`**:
   - [x] Updated `notebook_delete` and `notebook_delete_sources` in `src/agy_gemini_notebook/mcp_server.py` (and added CLI `delete --confirm` / `delete-sources --confirm`) so `confirm=False` returns `{"status": "confirmation_required", "targets": [...], ...}` without mutating remote state.

5. **Lot 2 Verification Checklist**:
   - [x] Updated `test_mcp_stdio_server_handshake` tool count in `tests/test_rpc_bridge_and_mcp.py` (`22 -> 24`).
   - [x] Updated delete assertions in `tests/test_gcp_enterprise_rest.py` and `tests/test_rpc_bridge_and_mcp.py` to test `confirmation_required` when `confirm=False` and pass `confirm=True` for deletion.
   - [x] Added `tests/test_lot2_chat_drive_crossquery.py` (`50 passed` total, `ruff check` clean).
   - [x] Bumped versions to `1.3.0` and updated `README.md`, `SKILL.md`, `rules/AGENTS.md`, `AGENTS.md`, `scripts/setup.sh`, and `sidecars/notebook_context_panel/ui.html`.

---

### Lot 3 (`v1.4.0`) — Optional OS Keyring Storage & Diagnostic `doctor` Command — ✅ COMPLETED
- [x] Added optional `keyring>=25.0.0` extra in `pyproject.toml` and implemented `src/agy_gemini_notebook/auth_store.py` supporting `NOTEBOOKLM_STORAGE_BACKEND=file|keyring` (`service="agy-gemini-notebook"`, `username="profile:<name>"`), read-back verification before plaintext cleanup, and `0o600`/`0o700` permission auditing.
- [x] Updated `NotebookRpcBridge._open_client()` (and `login()` / `has_saved_session()`) to materialize keyring secrets into an ephemeral `0o600` temp file inside an isolated `0o700` temp directory and securely wipe + clean it up in `finally` (concurrency-safe across async profiles without mutating global env vars), and surfaced `storage_backend` metadata in `notebook_status` and Sidecar `/api/status`.
- [x] Added CLI `agy-gemini-notebook auth-storage status|migrate-to-keyring|migrate-to-file` (with `--profile`, `--storage-path`, `--keep-files`, `--keep-keyring`).
- [x] Implemented `src/agy_gemini_notebook/doctor.py` + `agy-gemini-notebook doctor [--human]` auditing Python/`.venv`/packages, Engine 1a (ADC + `GCP_PROJECT_ID` + `notebook.googleapis.com`), Engine 1b (`GCP_PROJECT_NUMBER` + `gcloud`), Engine 2 (session + `0600`/`0700` permissions + `strict_official_only`), overall readiness, `.agents/notebook.json`, Antigravity 2 symlink, and Sidecar status.
- [x] Added dedicated unit test suite in `tests/test_lot3_keyring_and_doctor.py` (`61 passed` total, `ruff check` clean) and synchronized `v1.4.0` versions and documentation.

---

### Lot 4 (`v1.5.0`) — Multi-Harness Installer (`setup --target`), CLI `--ai` & PyPI Release Packaging — ✅ COMPLETED
- [x] Implemented `src/agy_gemini_notebook/harness_setup.py` + `agy-gemini-notebook setup --target antigravity|vscode|cursor|claude|codex|all [--scope user|workspace] [--dry-run]` (atomic writes, non-destructive JSON and `tomllib`-validated Codex TOML merges, and bundled `SKILL.md` installation across wheel and checkout modes).
- [x] Added `agy-gemini-notebook --ai` concise LLM command/compliance reference and `--version` flag in `src/agy_gemini_notebook/cli.py`.
- [x] Enriched `pyproject.toml` for PyPI (`classifiers`, `urls`, `all` extra, `[tool.hatch.build.targets.wheel.force-include]` bundling `skills/gemini-notebook/SKILL.md` and `rules/AGENTS.md` under `agy_gemini_notebook/_assets/`, and explicit `sdist` inclusions/exclusions).
- [x] Added `.github/workflows/ci.yml` (`ruff` + `pytest` Python 3.11–3.13 matrix & package audit) and `.github/workflows/release.yml` (OIDC Trusted Publishing + `uv build` wheel smoke test & content audit), plus dedicated unit/integration tests in `tests/test_lot4_harness_ai_and_packaging.py` and synchronized `v1.5.0` documentation.

---

### Lot 5 (`v1.6.0`) — Sidecar UI Artifacts Panel, Keyring Status Badge & Final Polish — ✅ COMPLETED
- [x] Added authenticated `GET /api/artifacts` and `POST /api/artifacts/download` endpoints (`X-Sidecar-Token`, loopback `Origin` check, `validate_workspace_output_path`, and safe slug filename generation) plus interactive type filtering, format selection, and workspace-confined download UI controls in `sidecars/notebook_context_panel/`.
- [x] Surfaced live Engine 2 storage backend metadata (`storage_backend`, `storage_permissions_ok`, `storage_file_mode`, `env_auth_json_set`, `keyring_installed`) and status badge (`🔐 Keyring` vs `🔒 File 0600` vs `⚠️ File perms` / `⚡ Env JSON`) in the Sidecar UI without triggering keyring unlock prompts in `file` mode.
- [x] Added concise Official-First + Workspace-Bound + 24-Tool positioning comparison matrix in `README.md`, expanded `tests/test_sidecar_server.py` (HTTP + security containment tests), and synchronized `v1.6.0` release metadata.

---

### Lot 6 (`v1.6.1`) — Safe Sharing, Project-Only Files & Visible Refusals — ✅ COMPLETED
- [x] `notebook_share(email=...)` gives access to one person through `NotebookRpcBridge.share_notebook_with_user()`; `public=True` requires `confirm=True`.
- [x] `validate_workspace_file_path()` always applies a project root (never `/` or the home directory) and blocks more credential files; `notebook_sync_files` checks the whole batch before the first upload.
- [x] `validate_workspace_output_path()` refuses hidden paths and raises `OutputFileExistsError` on existing files, returned as `confirmation_required` by `notebook_artifacts` and `notebook_chat`.
- [x] `confirm=True` guardrail on `notebook_notes(action="delete")` and matching `--confirm` CLI flags.
- [x] `updated_binding()` keeps the Google Cloud region, engine ID, and strict mode on attach, create, and Sidecar source filtering.
- [x] Enterprise answers labelled with `answer_scope: "discovery_engine_app"` and a `warning`.
- [x] Sidecar server and `ui.html` show every refusal with its reason; downloads never replace a file.
- [x] One regression test per defect in `tests/test_lot6_safety.py` (with `tests/panel_harness.js` for `ui.html`), including a check of every README command.

---

### Lot 7 (`v1.7.0`) — Sidecar Reliability, Headless Login, JSONC Installer, Wheel Hygiene & Workspace Resilience — ✅ COMPLETED
- [x] Antigravity Sidecar targets the open workspace via `getWorkspaceUris()` and `onWorkspaceChange()`, supports `file://` and `vscode-remote://` URIs, guards against unscoped `SIDECAR_DIR` CWD mutations, and displays the active workspace name (plus multi-root selector and `✕ Detach` control).
- [x] Sidecar `server.py` strips `SIDECAR_DIR` from `sys.path`, re-execs under `.venv`'s Python (unresolved symlink path to preserve `pyvenv.cfg`), and restricts `site-packages` fallback strictly to matching Python `major.minor` versions.
- [x] Headless `official_api_login(no_launch_browser=True)` streams stdout/stderr chunks immediately so the OAuth URL appears before waiting on stdin, avoids reading stdin in non-interactive callers, and returns `oauth_url`.
- [x] Multi-harness JSON installer (`harness_setup.py`) parses JSONC (`//`, `/* ... */`, trailing commas, BOM) cleanly, and `scripts/setup.sh` verifies `.venv` health (`venv_is_healthy`), repairs incomplete environments, and uses `uv pip install` when `uv` is available.
- [x] PyPI wheel installs report `sidecar.status` and `antigravity.plugin_symlink` as `"info"` (and `environment.python_runtime` as `"pass"`) in `doctor`, and Engine 2 stores default sessions in a dedicated per-user config directory (`~/.config/agy-gemini-notebook/notebooklm-auth` / platform equivalent) instead of inside the package directory.
- [x] Resilient workspace state: corrupt `.agents/notebook.json` raises `CorruptWorkspaceBindingError` with clear recovery steps while keeping `status`/`list`/explicit-ID tools usable and repairable via `attach`; deleted attached notebooks detach automatically on `notebook_delete` and return `notebook_not_found` (`stale_workspace_binding: true`) across engines; unchecking the last active source persists `no_active_sources: true` instead of re-enabling all sources.
- [x] Added dedicated regression test suite in `tests/test_lot7_reliability.py` and verified wheel `doctor` status in `.github/workflows/release.yml`.
- [x] Validated with `ruff check .` (clean), `pytest -v` (`223 passed`), and wheel smoke test; promoted `develop` -> `staging` -> `main` at commit `d16fcf8`, tagged `v1.7.0`, and published to PyPI via OIDC Trusted Publishing (`uv tool install --no-cache "agy-gemini-notebook-plugin[all]==1.7.0"` verified).

---

### Lot 8 (`v1.8.0`) — Idempotent Sync, HTTP `429` Retry, Full Pagination, Session Expiry & Routing Polish — ✅ COMPLETED
- [x] **Idempotent workspace file sync by content fingerprint**: local `0600` `.agents/notebook_sync.json` SHA-256 ledger (git-ignored, relative POSIX paths only) in `config.py`, `notebook_sync_files` (`force: bool = False`, CLI `sync --force`), pruning on `notebook_delete` / `notebook_delete_sources`, and Sidecar skipped-file toast reporting.
- [x] **HTTP `429` rate-limit retry with `Retry-After`**: shared `_http_retry.py` helper honoring numeric and HTTP-date `Retry-After` headers with bounded backoff (`3s` base, `60s` cap) and jitter across both `google_notebook_v1.py` and `gcp_enterprise_rest.py`.
- [x] **Complete `nextPageToken` pagination & single-word title matching**: full pagination with cycle detection across `notebooks.list`, `notebooks.sources.list` (>10 pages), and `notebooks:listRecentlyViewed`, plus single-word title matching in `notebook_invoke`.
- [x] **Expired session detection**: `inspect_session_expiry()` and `NotebookRpcBridge.inspect_session()` surfacing expired cookies in `notebook_status`, `doctor` (`engine_2.session` = `warn`), Sidecar `/api/status` (no keyring read in `file` mode), and `ui.html` (`Session Expired` badge).
- [x] **Sticky `preferred_engine` reset on `engine="auto"`**: legacy `preferred_engine` migration on load, reset to `"auto"` in `notebook_attach` / `notebook_create` / CLI `attach`, and Sidecar `handleEngineChange()`.
- [x] **In-memory `gcloud` token cache**: 50-minute TTL cache in `PluginConfig.get_gcloud_token(force_refresh=...)` with single `HTTP 401` refresh-and-retry in `gcp_enterprise_rest.py` and cache clearing on `gcloud auth login`.
- [x] **Regression tests (`tests/test_lot8_sync_retry_pagination.py`)**: dedicated regression coverage for every item above (including `tests/panel_harness.js` UI checks and `tests/conftest.py` token-cache isolation) while keeping the MCP tool count at `24`.
- [x] Validated with `ruff check .` (clean), `pytest -v` (`234 passed`), and wheel smoke test; promoted `develop` -> `staging` -> `main` at commit `364fe12`, tagged `v1.8.0`, verified `CI` (runs `52958012400`, `52958257044`, `52958263226`) and `Release to PyPI` (run `52958268943`), and confirmed PyPI availability (`uv pip install --no-cache "agy-gemini-notebook-plugin[all]==1.8.0"` verified).

---

### Lot 9 (`v1.9.0`) — MCP Tool Annotations, Progress & Output Size Limits, and Enterprise `interactSources` Exploration — ✅ COMPLETED
- [x] Added MCP `ToolAnnotations` (`title`, `readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) across all `24` MCP tools in `src/agy_gemini_notebook/mcp_server.py`.
- [x] Added advisory MCP progress reporting (`report_progress` via optional `ctx: Context | None = None`, hidden from JSON schema and 100% backward-compatible with direct Python/CLI calls) on `notebook_sync_files`, `notebook_sync_drive`, `notebook_research`, `notebook_research_status`, `notebook_create_audio`, `notebook_generate_artifact`, and `notebook_artifacts(action="download"|"revise_slide")`.
- [x] Added safe output size limits (`max_chars` and source-text `offset`/`next_offset`) with explicit `truncated`, `total_chars`, `returned_chars`, and `truncation_notice` metadata on `notebook_get_source_text`, `notebook_search_sources`, `notebook_chat(action="history"|"export")`, `notebook_research`, and `notebook_research_status` — without ever truncating files exported to disk (`output_path`).
- [x] Verified Google's official `discoveryengine:v1alpha` Discovery Document for `projects.locations.notebooks.interactSources` (`POST .../notebooks/{notebookId}:interactSources`), implemented `GcpNotebookEnterpriseClient.interact_sources()`, and wired it as an opt-in route (`GCP_ENABLE_INTERACT_SOURCES=1` / `gcp_enable_interact_sources: true`) with EUC `403` fallback/remediation while keeping `servingConfigs:answer` (`GCP_ENGINE_ID`) as the default Enterprise Q&A path.
- [x] Added dedicated regression tests in `tests/test_lot9_annotations_and_limits.py` and strengthened `test_mcp_stdio_server_handshake` (`243` tests total, `24` MCP tools).
- [x] Validated with `ruff check .` (clean), `pytest -v` (`243 passed`), and wheel smoke test; promoted `develop` -> `staging` -> `main` at commit `05d7a36`, tagged `v1.9.0`, verified `CI` (runs `52982304629`, `52982313808`, `52982324182`) and `Release to PyPI` (run `52982333086`), and confirmed PyPI availability (`uv pip install --no-cache --refresh "agy-gemini-notebook-plugin[all]==1.9.0"` verified).

---

### Lot 10 (`v1.10.0`) — Reproducible Lockfile, Static Typing, Cross-OS CI, Single Version Source & GitHub Releases — ✅ COMPLETED
- [x] **Reproducible `uv.lock` & minimum dependency bounds**: generated and tracked `uv.lock`, switched CI/release installs to `uv sync --locked --all-extras`, and tightened realistic minimum dependency version bounds in `pyproject.toml` (`mcp>=1.8.0`, `httpx>=0.28.0`, `pydantic>=2.11.0`, `notebooklm-py[cookies]>=0.8.5`, `keyring>=25.6.0`, plus `mypy>=1.15.0` and `pytest-cov>=6.0.0` in `dev`).
- [x] **Static typing, coverage gate & cross-OS CI matrix**: added PEP 561 `py.typed` marker and `[tool.mypy]` configuration with a zero-error gate on `src/agy_gemini_notebook` and `sidecars/notebook_context_panel/server.py`, configured `[tool.coverage.report]` (`fail_under = 85`), fixed Windows/macOS portability details (`auth_store.py`, `doctor.py`, `config.py`, `google_notebook_v1.py`, `rpc_bridge.py`, `harness_setup.py`, `server.py`), and expanded `.github/workflows/ci.yml` across `ubuntu-latest` (`3.11`/`3.12`/`3.13`), `macos-latest` (`3.12`), and `windows-latest` (`3.12`) with Node.js 24.
- [x] **Single source of version truth & automated GitHub Releases**: switched `pyproject.toml` to dynamic `[tool.hatch.version]` reading `src/agy_gemini_notebook/__init__.py`, added `src/agy_gemini_notebook/_release.py` (`verify-parity` across all 7 surfaces + `release-notes` extractor from `README.md`), and added an automated `github-release` job attaching `dist/*.whl` and `dist/*.tar.gz` on `v*` tags in `.github/workflows/release.yml`.
- [x] **Regression tests (`tests/test_lot10_packaging_typing_and_ci.py`)**: validated `uv.lock` presence/schema/hygiene, dynamic version resolution and mismatch detection, changelog extraction, `mypy` config, coverage threshold, cross-OS workflow assertions, and Windows-simulated `auth_store`/`doctor` behavior.
- [x] Validated with `ruff check .` (clean), `mypy src sidecars/notebook_context_panel/server.py` (0 errors), `pytest -v --cov=agy_gemini_notebook` (`256 passed`, 0 skipped, 0 warnings, `86.47%` coverage), and isolated wheel smoke test; promoted `develop` -> `staging` -> `main` at commit `38b1c29`, tagged `v1.10.0`, verified multi-OS `CI` across `ubuntu-latest`/`macos-latest`/`windows-latest` (runs `52988764216`, `52989846845`, `52990836322`), `Release to PyPI` + `Publish GitHub Release` (run `52990842434`), official GitHub Release (`https://github.com/Chryzalide/agy-gemini-notebook-plugin/releases/tag/v1.10.0`, `.whl` + `.tar.gz` attached), and live PyPI availability (`uv pip install --no-cache --refresh "agy-gemini-notebook-plugin[all]==1.10.0"` verified). All `Lots 1–10` (`v1.2.0` – `v1.10.0`) are now completed in production.

---

### Lot 11 (`v1.11.0`) — First-Class T3 Code Support, Git Worktree Inheritance & Standalone `panel` Web UI — ✅ COMPLETED
- [x] **Multi-harness `t3code` target (`t3`, `t3-code` aliases)**: added T3 Code support in `src/agy_gemini_notebook/harness_setup.py` and `src/agy_gemini_notebook/cli.py`, merging `mcpServers.gemini_notebook_mcp` non-destructively into `<t3-home>/userdata/settings.json` (respecting `T3CODE_HOME` / `T3_HOME`), installing `.agents/skills/gemini-notebook/SKILL.md` in user or workspace scope, and deferring `settings.json` writes with a ready-to-use `t3_mcp_server_update` payload when running inside a live T3 Code agent session (`T3_ACP_MCP_NODE` / `T3_ACP_MCP_CALL`).
- [x] **Transparent Git linked-worktree `.agents/notebook.json` inheritance**: added pure-`pathlib` `resolve_git_main_worktree_dir()` and `resolve_effective_binding_path()` in `src/agy_gemini_notebook/config.py` so linked Git worktrees (used by T3 Code parallel threads) inherit `.agents/notebook.json` read-only from the main Git worktree while keeping all writes, deletes, and file containment strictly inside the active worktree. Surfaced inheritance metadata in `describe_environment()`, `doctor`, `mcp_server.py`, Sidecar `server.py`, and `ui.html` (`Attached (Worktree)` badge with hidden Detach button).
- [x] **Standalone loopback `agy-gemini-notebook panel` Web UI**: added `src/agy_gemini_notebook/panel.py` and the `panel` CLI subcommand (`--host`, `--port`, `--open`, `--check`), bundled `panel_server.py` and `ui.html` into the wheel under `agy_gemini_notebook/_assets/`, supported IPv6 `::1` and automatic fallback from busy `8765` to an ephemeral port, avoided writing Antigravity `server_info.json`, and updated CI/Release wheel audits and smoke tests.
- [x] **Regression tests (`tests/test_lot11_t3code_worktrees_and_panel.py`)**: covered `t3code` installer modes (including live T3 session deferral and `T3CODE_HOME`), Git linked-worktree inheritance & local override isolation, `panel_harness.js` worktree badge, and standalone `panel` loopback enforcement, wheel-asset fallback, and CLI `--check`.
- [x] Validated with `ruff check .` (clean), `mypy src sidecars/notebook_context_panel/server.py` (0 errors across 16 files), `pytest -v --cov=agy_gemini_notebook` (`277 passed`, 0 skipped, 0 warnings, `86.49%` coverage), and isolated wheel smoke test; promoted `develop` -> `staging` -> `main` at commit `ebd8c84`, tagged `v1.11.0`, verified multi-OS `CI` across `ubuntu-latest`/`macos-latest`/`windows-latest` (runs `53012333058`, `53012676859`, `53013697067`), `Release to PyPI` + `Publish GitHub Release` (run `53013703910`), official GitHub Release (`https://github.com/Chryzalide/agy-gemini-notebook-plugin/releases/tag/v1.11.0`, `.whl` + `.tar.gz` attached), and live PyPI availability (`uv pip install --no-cache --refresh "agy-gemini-notebook-plugin[all]==1.11.0"` + `panel --check` returning `asset_source: "wheel_asset"` verified). All `Lots 1–11` (`v1.2.0` – `v1.11.0`) are now completed in production.
