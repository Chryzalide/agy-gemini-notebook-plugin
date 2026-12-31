# Project Context & Architecture Guide (`agy-gemini-notebook-plugin`)

> **Note for Antigravity 2 Agents:** This repository is an open-source **Antigravity 2 Plugin** (**Gemini Notebook by Chryzalide**) designed to bridge **Gemini Notebooks (NotebookLM & NotebookLM Enterprise)** with Antigravity 2 conversations and workspaces.

---

## 1. Problem Statement & Vision

In the consumer **Gemini Web** app, users can attach a **Gemini Notebook (NotebookLM)** as grounded context for their conversation. However, **Antigravity 2** (which is a far more capable agentic coding harness) does not natively offer a "Connect to Gemini Notebook" button.

This open-source plugin brings **first-class Gemini Notebook integration** to Antigravity 2 by combining:
1. **An MCP Server (`gemini_notebook_mcp`)** exposing tools to list, create, attach, sync workspace files into, and query Gemini Notebooks.
2. **An Antigravity 2 Skill (`skills/gemini-notebook/SKILL.md`) & Rule (`rules/AGENTS.md`)** so the agent knows how to automatically ground its answers in the workspace's active notebook (`.agents/notebook.json`).
3. **An Antigravity 2 Sidecar UI (`sidecars/notebook_context_panel/`)** in the Auxiliary Pane (`SIDECAR_UI_ENTRYPOINT_AUX_PANE`) allowing 1-click selection of active notebooks, source toggles, live Studio Artifacts browsing/workspace-safe downloads, and Engine 2 Keyring/File storage visibility (`sidecar://gemini-notebook/notebook_context_panel/ui.html`).

---

## 2. Tri-Engine *Official-First* Architecture (Key Research Findings)

Our technical investigation combines three complementary APIs under an **Official-First Tri-Engine** design:

### Engine 1a: Official Consumer Gemini Notebook API (`notebook.googleapis.com/v1` — Public Preview)
- **Documentation References:**
  - Overview & Guides: `https://developers.google.com/notebook/docs`
  - REST Reference: `https://developers.google.com/notebook/docs/reference/rest/v1/notebooks`
  - MCP Server: `https://notebook.googleapis.com/mcp`
- **Authentication:** OAuth 2.0 Application Default Credentials (`gcloud auth application-default login --scopes="https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/notebook"`) + `x-goog-user-project: <GCP_PROJECT_ID>`, cached for 50 minutes with automatic single refresh-and-retry on `HTTP 401`.
- **Capabilities Exposed (`google_notebook_v1.py`):**
  - `notebooks.list`, `notebooks.get`, `notebooks.create`, `notebooks.patch` (rename)
  - `notebooks.sources.list`, `notebooks.sources.get`, `notebooks.sources.create` (`text_content`, `web_content`, YouTube)
  - `UploadSource` (`POST https://notebook.googleapis.com/upload/v1/notebooks/{id}/sources:upload?uploadType=media`) via 8 MiB chunked streaming Google Resumable Upload up to 200 MiB.
- **Limitations:** Personal Google Accounts only during Public Preview (`403 WORKSPACE_ACCOUNT_NOT_SUPPORTED` for Workspace); no Grounded Q&A, no Deep Research, no full-text retrieval, no Studio artifacts, no `delete`/`share`/Drive yet.

### Engine 1b: Official Google Cloud REST API (`v1alpha` Discovery Engine — NotebookLM Enterprise)
- **Documentation References:**
  - Manage Notebooks: `https://docs.cloud.google.com/gemini/enterprise/notebooklm-enterprise/docs/api-notebooks`
  - Manage Sources: `https://docs.cloud.google.com/gemini/enterprise/notebooklm-enterprise/docs/api-notebooks-sources`
  - REST Reference: `https://docs.cloud.google.com/gemini/enterprise/docs/reference/rest/v1alpha/projects.locations.notebooks`
  - RPC Reference: `https://docs.cloud.google.com/gemini/enterprise/docs/reference/rpc/google.cloud.notebooklm.v1alpha`
- **Base URL:**
  `https://{ENDPOINT_LOCATION}-discoveryengine.googleapis.com/v1alpha/projects/{PROJECT_NUMBER}/locations/{LOCATION}/notebooks`
  *(where `ENDPOINT_LOCATION` is `us`, `eu`, or `global`, and `LOCATION` is e.g. `us`, `eu`, `global`)*.
- **Authentication:**
  Standard OAuth 2.0 Bearer token via `gcloud auth print-access-token` (or `gcloud auth login --enable-gdrive-access` when ingesting Google Drive documents). Requires IAM role `Cloud NotebookLM User` (`roles/discoveryengine.notebooklmUser`).
- **Capabilities Exposed by Official REST `v1alpha`:**
  - `notebooks.create` (`POST .../notebooks`)
  - `notebooks.get` (`GET .../notebooks/{notebookId}`)
  - `notebooks.listRecentlyViewed` (`GET .../notebooks:listRecentlyViewed?pageSize=...`)
  - `notebooks.batchDelete` (`POST .../notebooks:batchDelete`)
  - `notebooks.share` (`POST .../notebooks/{notebookId}:share`)
  - `notebooks.sources.batchCreate` (`POST .../notebooks/{notebookId}/sources:batchCreate`) — supports `textContent`, `webContent`, `googleDriveContent`, `videoContent` (YouTube).
  - `notebooks.sources.uploadFile` (`POST https://{ENDPOINT_LOCATION}-discoveryengine.googleapis.com/upload/v1alpha/.../notebooks/{notebookId}/sources:uploadFile`) — raw binary upload (`X-Goog-Upload-Protocol: raw`, `X-Goog-Upload-File-Name`) supporting `.pdf`, `.txt`, `.md`, `.docx`, `.pptx`, `.xlsx`, audio (`.mp3`, `.wav`, `.m4a`), and images (`.png`, `.jpg`).
  - `notebooks.sources.get` & `notebooks.sources.batchDelete`
  - `notebooks.audioOverviews.create` & `notebooks.audioOverviews.delete`
  - `notebooks.interactSources` (`POST .../notebooks/{notebookId}:interactSources`) — implemented on `GcpNotebookEnterpriseClient.interact_sources()` and wired as an **opt-in** Enterprise Q&A path via `GCP_ENABLE_INTERACT_SOURCES=1` (or `gcp_enable_interact_sources: true` in `.agents/notebook.json`). Google's `v1alpha` discovery document notes it requires `discoveryengine.notebooks.interactSources` IAM permission and an End-User-Credential (EUC) side channel, so `servingConfigs:answer` (`GCP_ENGINE_ID`) remains the default Enterprise Q&A route.
- **Important Limitation of Official `v1alpha` REST API:**
  The official `notebooks` resource in `v1alpha` is primarily a **Provisioning, Source Ingestion & Audio Overview API** (`sources.get` returns only metadata such as `wordCount`, `tokenCount`, and `status`, not raw source text). While `notebooks:interactSources` is documented in `discoveryengine:v1alpha`, Google's schema notes an EUC side-channel requirement; if rejected (`403`), the plugin falls back to `servingConfigs:answer` when `GCP_ENGINE_ID` is configured or returns actionable remediation.

### Engine 2: RPC Bridge (`rpc_bridge.py` — Consumer & Enterprise Grounded Q&A)
- To support **conversational RAG (`notebook_query`)** with inline citations, **full-text extraction (`notebook_get_source_text`)**, and **consumer Google accounts (`notebooklm.google.com`)**, Engine 2 wraps the community RPC protocol (`batchexecute` / `Orchestrate` via `notebooklm-py` or inspired by `jacob-bd/gemini-notebook-mcp-cli`).
- Additionally, for pure Google Cloud Enterprise environments, Engine 1 can optionally pair with Discovery Engine's official `servingConfigs:streamAnswer` / `conversations:converse` endpoints.

---

## 3. Repository Layout

```text
agy-gemini-notebook-plugin/
├── AGENTS.md                        # This architectural briefing for Antigravity 2
├── next-steps.md                    # Detailed implementation & testing checklist
├── README.md                        # Public open-source documentation
├── LICENSE                          # MIT License
├── pyproject.toml                   # Python package, wheel asset bundling & MCP entrypoint
├── plugin.json                      # Antigravity 2 plugin manifest ("Gemini Notebook by Chryzalide")
├── mcp_config.json                  # Antigravity 2 MCP server registration
├── .github/
│   └── workflows/
│       ├── ci.yml                   # Multi-Python Ruff, Pytest & wheel/sdist audit CI
│       └── release.yml              # Tag-triggered wheel smoke test & PyPI OIDC Trusted Publishing
├── scripts/
│   ├── setup.sh                     # Automated 5-step installation & auth setup workflow
│   └── run_mcp.sh                   # Portable MCP server launcher
├── rules/
│   └── AGENTS.md                    # Active rule injected when plugin is enabled
├── skills/
│   └── gemini-notebook/
│       └── SKILL.md                 # Skill instructions for using the Notebook tools
├── sidecars/
│   └── notebook_context_panel/
│       ├── sidecar.json             # Sidecar UI definition (Aux Pane)
│       ├── server.py                # Local HTTP server for the Sidecar UI (status, sources, artifacts)
│       └── ui.html                  # Interactive Notebook, Source Filter, Studio Artifacts & Keyring UI
└── src/
    └── agy_gemini_notebook/
        ├── __init__.py
        ├── auth_store.py            # Engine 2 credential storage (0600 file & optional OS keyring)
        ├── cli.py                   # Standalone CLI (setup --target, --ai, doctor, auth-storage, invoke, etc.)
        ├── config.py                # Env vars & .agents/notebook.json workspace binding
        ├── doctor.py                # Environment, engine, permissions & Sidecar diagnostic auditor
        ├── harness_setup.py         # Multi-harness non-destructive MCP & SKILL.md installer (incl. t3code)
        ├── mcp_server.py            # FastMCP server exposing all notebook tools
        ├── panel.py                 # Standalone loopback Web UI launcher (`agy-gemini-notebook panel`)
        └── engines/
            ├── __init__.py
            ├── google_notebook_v1.py   # Official Consumer Gemini Notebook API v1 client
            ├── gcp_enterprise_rest.py  # Official Google Cloud v1alpha REST client
            ├── router.py               # Capability-based Tri-Engine Official-First router
            └── rpc_bridge.py           # Complementary Q&A, Research & Studio RPC bridge (notebooklm-py)
```

---

## 4. Next Development Steps (Roadmap)

`Lots 1–10` (`v1.2.0` – `v1.10.0`, 24 consolidated MCP tools with `ToolAnnotations`, `256` regression tests) are completed and deployed on `main`, GitHub Releases, and PyPI. `Lot 11` (`v1.11.0`, first-class T3 Code support, Git linked-worktree binding inheritance, and standalone `panel` Web UI) is currently in local validation on `develop`. See **`next-steps.md`** at the repository root for the full release history and milestone checklists.


---

## 5. Git Branching, Versioning, Language & Public Repo Hygiene

Repository: `git@github.com:Chryzalide/agy-gemini-notebook-plugin.git`
Author: **Souryan Augé** (`https://souryan-auge.fr/`)

- **`develop`**: Default active local branch, continuously synchronized with local development (`origin/develop`).
- **`staging`**: Pre-production branch dedicated to real-world integration and E2E testing (`origin/staging`).
- **`main`**: Stable production branch (`origin/main`).
- **Mandatory Versioning & Changelog in `README.md`**:
  - Current release baseline: **`v1.11.0`** (single package version source `src/agy_gemini_notebook/__init__.py` via dynamic Hatchling in `pyproject.toml`, verified in parity with `plugin.json`, `scripts/setup.sh`, `sidecars/notebook_context_panel/ui.html`, and `README.md`, alongside `uv.lock` metadata coherence).
  - **Every change made to this repository MUST be versioned, documented, explained (why & how), and recorded in the `## 📦 Versioning & Changelog` section of `README.md`.**
- **100% English Codebase & Docs**: Even when conversing with the user in French, all files in the repository (code, comments, docstrings, UI, `README.md`, `SKILL.md`, commit messages) MUST be written **100% in English**.
- **Zero Local Path Leaks**: Never commit local machine filesystem paths, usernames, mount points, or private environment details to any tracked file in this public repository.


