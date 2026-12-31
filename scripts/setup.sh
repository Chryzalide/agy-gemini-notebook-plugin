#!/usr/bin/env bash
# =============================================================================
# Gemini Notebook by Chryzalide — Automated Installation & Setup Workflow
# =============================================================================
# Usage:
#   ./scripts/setup.sh            # Full setup (interactive auth prompt if TTY)
#   ./scripts/setup.sh --login    # Full setup + launch Google NotebookLM login
#   ./scripts/setup.sh --check    # Non-interactive setup & health verification
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
AGY_PLUGINS_DIR="${HOME}/.gemini/config/plugins"
AGY_PLUGIN_LINK="${AGY_PLUGINS_DIR}/gemini-notebook"

RUN_LOGIN=0
CHECK_ONLY=0
OFFICIAL_API=0
GCP_PROJ_ARG=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --login) RUN_LOGIN=1; shift ;;
        --official-api) OFFICIAL_API=1; RUN_LOGIN=1; shift ;;
        --project) GCP_PROJ_ARG="${2:-}"; shift 2 ;;
        --check|--non-interactive) CHECK_ONLY=1; shift ;;
        *) shift ;;
    esac
done

echo "======================================================================"
echo " 📓 Gemini Notebook by Chryzalide — Setup Workflow (v1.10.0)"
echo "======================================================================"
echo ""

# -----------------------------------------------------------------------------
# Step 1/5: Python Virtual Environment & Dependencies
# -----------------------------------------------------------------------------
venv_is_healthy() {
    [[ -x "${PLUGIN_DIR}/.venv/bin/python" ]] || return 1
    [[ -x "${PLUGIN_DIR}/.venv/bin/agy-gemini-notebook" ]] || return 1
    [[ -x "${PLUGIN_DIR}/.venv/bin/agy-gemini-notebook-mcp" ]] || return 1
    "${PLUGIN_DIR}/.venv/bin/python" -c "import agy_gemini_notebook, mcp, httpx, pydantic; from agy_gemini_notebook.mcp_server import notebook_status; from agy_gemini_notebook.cli import main" >/dev/null 2>&1
}

echo "[Step 1/5] Checking Python environment and dependencies..."
if venv_is_healthy; then
    echo "  ✓ Found existing virtual environment at ${PLUGIN_DIR}/.venv"
else
    if [[ -d "${PLUGIN_DIR}/.venv" ]]; then
        echo "  ! Existing virtual environment at ${PLUGIN_DIR}/.venv is incomplete; repairing..."
        if [[ ! -f "${PLUGIN_DIR}/.venv/pyvenv.cfg" ]]; then
            rm -rf "${PLUGIN_DIR}/.venv"
        fi
    fi
    if command -v uv >/dev/null 2>&1; then
        echo "  → Creating/repairing virtual environment and syncing packages with uv..."
        (cd "${PLUGIN_DIR}" && (uv sync --locked --all-extras 2>/dev/null || uv sync --all-extras))
    elif [[ -x "${HOME}/.local/bin/uv" ]]; then
        echo "  → Creating/repairing virtual environment and syncing packages with ~/.local/bin/uv..."
        (cd "${PLUGIN_DIR}" && ("${HOME}/.local/bin/uv" sync --locked --all-extras 2>/dev/null || "${HOME}/.local/bin/uv" sync --all-extras))
    else
        echo "  → Creating/repairing virtual environment with python3 -m venv..."
        if [[ ! -x "${PLUGIN_DIR}/.venv/bin/python" ]] || ! "${PLUGIN_DIR}/.venv/bin/python" -m pip --version >/dev/null 2>&1; then
            rm -rf "${PLUGIN_DIR}/.venv"
            python3 -m venv "${PLUGIN_DIR}/.venv"
        fi
        "${PLUGIN_DIR}/.venv/bin/python" -m pip install --upgrade pip
        "${PLUGIN_DIR}/.venv/bin/python" -m pip install -e "${PLUGIN_DIR}[rpc,dev]"
    fi
fi

if ! venv_is_healthy; then
    echo "  ✗ Virtual environment at ${PLUGIN_DIR}/.venv is still incomplete after setup." >&2
    exit 1
fi

VENV_PY="${PLUGIN_DIR}/.venv/bin/python"
VENV_CLI="${PLUGIN_DIR}/.venv/bin/agy-gemini-notebook"
echo "  ✓ Python package ready (${VENV_PY})"
echo ""

# -----------------------------------------------------------------------------
# Step 2/5: Browser Cookie Import Extra (`rookie-cookies`) Verification
# -----------------------------------------------------------------------------
echo "[Step 2/5] Checking local browser session importer (notebooklm-py[cookies])..."
if "${VENV_PY}" -c "import rookie_cookies" >/dev/null 2>&1; then
    echo "  ✓ Found 'rookie-cookies' (1-second browser session import ready, zero Playwright sign-in)"
else
    if [[ "${CHECK_ONLY}" -eq 0 ]]; then
        echo "  → Installing 'notebooklm-py[cookies]' into ${PLUGIN_DIR}/.venv..."
        if command -v uv >/dev/null 2>&1; then
            uv pip install --python "${VENV_PY}" "notebooklm-py[cookies]>=0.8.5"
        elif [[ -x "${HOME}/.local/bin/uv" ]]; then
            "${HOME}/.local/bin/uv" pip install --python "${VENV_PY}" "notebooklm-py[cookies]>=0.8.5"
        else
            "${VENV_PY}" -m pip install "notebooklm-py[cookies]>=0.8.5"
        fi
        echo "  ✓ Browser session importer ready"
    else
        echo "  ! 'rookie-cookies' not found (run: .venv/bin/pip install 'notebooklm-py[cookies]')"
    fi
fi
echo ""

# -----------------------------------------------------------------------------
# Step 3/5: Antigravity 2 Plugin Registration & Live Enablement
# -----------------------------------------------------------------------------
echo "[Step 3/5] Registering plugin in Google Antigravity 2..."
mkdir -p "${AGY_PLUGINS_DIR}"
if [[ -L "${AGY_PLUGIN_LINK}" || -d "${AGY_PLUGIN_LINK}" ]]; then
    echo "  ✓ Plugin link present at ${AGY_PLUGIN_LINK}"
else
    ln -s "${PLUGIN_DIR}" "${AGY_PLUGIN_LINK}"
    echo "  ✓ Created symlink: ${AGY_PLUGIN_LINK} -> ${PLUGIN_DIR}"
fi

if [[ -n "${ANTIGRAVITY_LS_ADDRESS:-}" && -n "${ANTIGRAVITY_CSRF_TOKEN:-}" ]]; then
    curl -sS -X POST \
        "http://${ANTIGRAVITY_LS_ADDRESS}/exa.language_server_pb.LanguageServerService/JetboxWriteState" \
        -H "Content-Type: application/json" \
        -H "x-codeium-csrf-token: ${ANTIGRAVITY_CSRF_TOKEN}" \
        -d '{"userConfig":{"plugins":{"gemini-notebook":{"enabled":true}}}}' >/dev/null 2>&1 || true
    echo "  ✓ Enabled 'gemini-notebook' (Gemini Notebook by Chryzalide) via Antigravity 2 Language Server"
fi
echo ""

# -----------------------------------------------------------------------------
# Step 4/5: Authentication Check (Engine 1 GCP REST / Engine 2 RPC Bridge)
# -----------------------------------------------------------------------------
echo "[Step 4/5] Verifying Gemini Notebook authentication..."
SETUP_READY="$("${VENV_PY}" -c '
import asyncio
from agy_gemini_notebook.mcp_server import notebook_status
st = asyncio.run(notebook_status())
print("1" if st.get("setup_ready") else "0")
')"

if [[ "${SETUP_READY}" == "1" && "${RUN_LOGIN}" -eq 0 ]]; then
    echo "  ✓ Authentication already configured and ready!"
else
    echo "  ⚠️  Compliance & Terms of Service Notice (Tri-Engine Official-First):"
    echo "     • Engine 1a (Official Consumer API v1): Uses 'gcloud auth application-default login'"
    echo "       + 'GCP_PROJECT_ID' against notebook.googleapis.com/v1 (personal Google Accounts)."
    echo "     • Engine 1b (Official Enterprise v1alpha): Uses 'gcloud auth login' + 'GCP_PROJECT_NUMBER'"
    echo "       against discoveryengine.googleapis.com/v1alpha (Google Workspace / Enterprise)."
    echo "     • Engine 2 (Complementary RPC Bridge): Imports your local browser session (--browser-cookies)"
    echo "       only for features missing from the official APIs (Q&A, Deep Research, Studio)."
    echo "       Set NOTEBOOK_STRICT_OFFICIAL_ONLY=1 to disable Engine 2 fallback completely."
    echo ""
    if [[ "${OFFICIAL_API}" -eq 1 ]]; then
        echo "  → Authenticating Official Gemini Notebook API v1 (ADC)..."
        if [[ -n "${GCP_PROJ_ARG}" ]]; then
            "${VENV_CLI}" login --official-api --project "${GCP_PROJ_ARG}"
        else
            "${VENV_CLI}" login --official-api
        fi
    elif [[ "${RUN_LOGIN}" -eq 1 ]]; then
        echo "  → Importing active notebooklm.google.com session from your installed browser..."
        "${VENV_CLI}" login --browser-cookies auto
    elif [[ "${CHECK_ONLY}" -eq 0 && -t 0 ]]; then
        echo "  ! No active Gemini Notebook session found yet."
        echo "    Choose an authentication method:"
        echo "      [1] Official Consumer API v1 (Recommended — 100% Official ADC, Personal Google Account)"
        echo "      [2] Connect Browser Session (Engine 2 — enables Q&A, Deep Research & Studio)"
        echo "      [3] Official Google Cloud Enterprise OAuth (Engine 1b — Workspace + GCP_PROJECT_NUMBER)"
        echo "      [4] Skip for now (connect later from the Sidecar UI or CLI)"
        read -r -p "    Select [1/2/3/4] (default: 1): " AUTH_CHOICE
        AUTH_CHOICE="${AUTH_CHOICE:-1}"
        if [[ "${AUTH_CHOICE}" == "1" ]]; then
            read -r -p "    Google Cloud Project ID (optional, enables notebook.googleapis.com): " INPUT_PROJ
            if [[ -n "${INPUT_PROJ}" ]]; then
                "${VENV_CLI}" login --official-api --project "${INPUT_PROJ}"
            else
                "${VENV_CLI}" login --official-api
            fi
        elif [[ "${AUTH_CHOICE}" == "2" ]]; then
            "${VENV_CLI}" login --browser-cookies auto
        elif [[ "${AUTH_CHOICE}" == "3" ]]; then
            "${VENV_CLI}" login --gcloud
        else
            echo "    Skipped authentication (run './scripts/setup.sh --official-api' or '.venv/bin/agy-gemini-notebook login' anytime)."
        fi
    else
        echo "  ! Authentication not yet completed."
        echo "    For Official Consumer API v1, run:"
        echo "      ${VENV_CLI} login --official-api --project <PROJECT_ID>"
        echo "    Or to enable Q&A / Deep Research via browser session, run:"
        echo "      ${VENV_CLI} login"
    fi
fi
echo ""

# -----------------------------------------------------------------------------
# Step 5/5: Final Diagnostic Status & Next Steps
# -----------------------------------------------------------------------------
echo "[Step 5/5] Current Plugin & Workspace Status:"
"${VENV_CLI}" status
echo ""
echo "======================================================================"
echo " ✅ Setup workflow finished!"
echo " 👉 Next Steps in Antigravity 2:"
echo "    1. Reload or restart Antigravity 2 once so the Sidecar UI server"
echo "       ('Gemini Notebook by Chryzalide') and MCP server reload."
echo "    2. Open 'Overview -> Plugins -> Gemini Notebook by Chryzalide'"
echo "       (or click the sidecar pill link in chat)."
echo "    3. If not connected yet, click '🔗 Connect Session from Browser'"
echo "       or run: .venv/bin/agy-gemini-notebook login"
echo "    4. To configure VS Code, Cursor, Claude Code, or Codex too, run:"
echo "       .venv/bin/agy-gemini-notebook setup --target all --scope user --dry-run"
echo "======================================================================"
