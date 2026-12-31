"""Multi-harness installer for Gemini Notebook by Chryzalide (`setup --target`).

Supports non-destructive MCP configuration merging and `SKILL.md` installation
across Google Antigravity 2, T3 Code, VS Code, Cursor, Claude Code, and OpenAI Codex
in both `user` (global) and `workspace` (repository) scopes, whether running
from a local source checkout or an installed PyPI wheel.
"""

from __future__ import annotations

import importlib.resources
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from agy_gemini_notebook.config import resolve_workspace_dir

SUPPORTED_TARGETS: tuple[str, ...] = (
    "antigravity",
    "vscode",
    "cursor",
    "claude",
    "codex",
    "t3code",
)
TARGET_ALIASES: dict[str, str] = {"t3": "t3code", "t3-code": "t3code"}
VALID_SCOPES: tuple[str, ...] = ("user", "workspace")
MCP_SERVER_NAME = "gemini_notebook_mcp"
ALLOWED_ASSETS: frozenset[str] = frozenset({"SKILL.md", "AGENTS.md"})


def normalize_target_name(target: str) -> str:
    """Normalize target harness aliases (e.g. `t3` / `t3-code` -> `t3code`)."""
    cleaned = str(target).strip().lower()
    return TARGET_ALIASES.get(cleaned, cleaned)


def _is_live_t3code_agent_session() -> bool:
    """Return True when running inside a live T3 Code agent environment."""
    return bool(
        os.environ.get("T3_ACP_MCP_NODE", "").strip()
        or os.environ.get("T3_ACP_MCP_CALL", "").strip()
    )


def _t3code_user_settings_path(home: Path, *, explicit_home: bool = False) -> Path:
    """Resolve T3 Code's user-scoped `userdata/settings.json` path."""
    if not explicit_home:
        for env_key in ("T3CODE_HOME", "T3_HOME"):
            raw = os.environ.get(env_key, "").strip()
            if raw:
                return Path(raw).expanduser().resolve() / "userdata" / "settings.json"
    return home / ".t3" / "userdata" / "settings.json"

_SOURCE_ASSET_MAP: dict[str, tuple[str, ...]] = {
    "SKILL.md": ("skills", "gemini-notebook", "SKILL.md"),
    "AGENTS.md": ("rules", "AGENTS.md"),
}


def detect_plugin_checkout_root(repo_root: Path | None = None) -> Path | None:
    """Return the source checkout root if running from a repository checkout, else ``None``."""
    candidate = (
        Path(repo_root).expanduser().resolve()
        if repo_root is not None
        else Path(__file__).resolve().parent.parent.parent
    )
    if (candidate / "plugin.json").is_file():
        return candidate
    return None


def load_bundled_asset(
    asset_name: str,
    repo_root: Path | None = None,
) -> tuple[str, str]:
    """Load a bundled plugin asset (`SKILL.md` or `AGENTS.md`) from wheel or checkout.

    Returns ``(content, source_kind)`` where ``source_kind`` is ``"wheel_asset"``
    or ``"source_checkout"``.
    """
    if asset_name not in ALLOWED_ASSETS:
        raise ValueError(
            f"Unsupported bundled asset {asset_name!r}. Allowed: {sorted(ALLOWED_ASSETS)}."
        )

    try:
        pkg_assets = importlib.resources.files("agy_gemini_notebook").joinpath("_assets", asset_name)
        if pkg_assets.is_file():
            return pkg_assets.read_text(encoding="utf-8"), "wheel_asset"
    except (FileNotFoundError, ModuleNotFoundError, OSError):
        pass

    checkout_root = (
        Path(repo_root).expanduser().resolve()
        if repo_root is not None
        else Path(__file__).resolve().parent.parent.parent
    )
    rel_parts = _SOURCE_ASSET_MAP[asset_name]
    source_path = checkout_root.joinpath(*rel_parts)
    if source_path.is_file():
        return source_path.read_text(encoding="utf-8"), "source_checkout"

    raise FileNotFoundError(
        f"Could not locate bundled asset {asset_name!r} in wheel `_assets/` or source checkout ({source_path})."
    )


def resolve_mcp_server_entry(
    target: str,
    scope: str,
    *,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Resolve the portable MCP server command and entry schema for ``target`` and ``scope``."""
    target = normalize_target_name(target)
    if target not in SUPPORTED_TARGETS:
        raise ValueError(f"Unsupported target {target!r}. Expected one of {SUPPORTED_TARGETS}.")
    if scope not in VALID_SCOPES:
        raise ValueError(f"Unsupported scope {scope!r}. Expected one of {VALID_SCOPES}.")

    command: str
    args: list[str]

    checkout = detect_plugin_checkout_root(repo_root)
    run_mcp = (checkout / "scripts" / "run_mcp.sh") if checkout is not None else None
    if run_mcp is not None and os.name != "nt" and run_mcp.is_file():
        if os.access(run_mcp, os.X_OK):
            command = str(run_mcp)
            args = []
        else:
            command = "bash"
            args = [str(run_mcp)]
    else:
        exe_name = "agy-gemini-notebook-mcp.exe" if os.name == "nt" else "agy-gemini-notebook-mcp"
        sibling = Path(sys.executable).resolve().parent / exe_name
        if sibling.is_file():
            command = str(sibling)
            args = []
        else:
            which_cmd = shutil.which("agy-gemini-notebook-mcp")
            if which_cmd:
                command = str(Path(which_cmd).resolve())
                args = []
            else:
                command = sys.executable
                args = ["-m", "agy_gemini_notebook.mcp_server"]

    if target == "vscode":
        entry: dict[str, Any] = {"type": "stdio", "command": command, "args": args}
        if scope == "workspace":
            entry["env"] = {"AGY_WORKSPACE_DIR": "${workspaceFolder}"}
        return entry

    if target == "cursor":
        entry = {"command": command, "args": args}
        if scope == "workspace":
            entry["env"] = {"AGY_WORKSPACE_DIR": "${workspaceFolder}"}
        return entry

    if target == "claude":
        return {"type": "stdio", "command": command, "args": args}

    # antigravity, codex, and t3code
    return {"command": command, "args": args}


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text to ``path``, preserving existing permissions when present."""
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode: int | None = None
    if path.exists():
        existing_mode = stat.S_IMODE(path.stat().st_mode)

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(content)
            handle.flush()
        if existing_mode is not None:
            os.chmod(tmp_path, existing_mode)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError:
                pass
        raise


def strip_jsonc(raw_text: str) -> str:
    """Strip UTF-8 BOM, JSONC comments (`//`, `/* ... */`), and trailing commas outside strings."""
    text = raw_text.lstrip("\ufeff")
    length = len(text)

    # Pass 1: remove comments while preserving string literals and line numbers.
    no_comments: list[str] = []
    i = 0
    in_string = False
    while i < length:
        ch = text[i]
        if in_string:
            if ch == "\\" and i + 1 < length:
                no_comments.append(ch)
                no_comments.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            no_comments.append(ch)
            i += 1
            continue

        if ch == '"':
            in_string = True
            no_comments.append(ch)
            i += 1
            continue

        if ch == "/" and i + 1 < length:
            nxt = text[i + 1]
            if nxt == "/":
                i += 2
                while i < length and text[i] != "\n":
                    i += 1
                continue
            if nxt == "*":
                comment_start = i
                i += 2
                closed = False
                while i < length:
                    if text[i] == "\n":
                        no_comments.append("\n")
                        i += 1
                    elif text[i] == "*" and i + 1 < length and text[i + 1] == "/":
                        i += 2
                        closed = True
                        break
                    else:
                        i += 1
                if not closed:
                    raise json.JSONDecodeError(
                        "Unterminated JSONC block comment",
                        text,
                        comment_start,
                    )
                continue

        no_comments.append(ch)
        i += 1

    # Pass 2: remove trailing commas before `}` or `]` outside strings.
    cleaned = "".join(no_comments)
    out: list[str] = []
    in_string = False
    i = 0
    c_len = len(cleaned)
    while i < c_len:
        ch = cleaned[i]
        if in_string:
            if ch == "\\" and i + 1 < c_len:
                out.append(ch)
                out.append(cleaned[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            out.append(ch)
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue

        if ch == ",":
            j = i + 1
            while j < c_len and cleaned[j] in " \t\r\n":
                j += 1
            if j < c_len and cleaned[j] in "}]":
                i += 1
                continue

        out.append(ch)
        i += 1

    return "".join(out)


def loads_jsonc(raw_text: str) -> Any:
    """Parse JSON or JSONC (comments and trailing commas), returning `{}` if only comments/whitespace."""
    sanitized = strip_jsonc(raw_text)
    if not sanitized.strip():
        return {}
    return json.loads(sanitized)


def merge_mcp_json_file(
    config_path: Path,
    container_key: str,
    server_name: str,
    server_entry: dict[str, Any],
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Non-destructively merge ``server_entry`` into a JSON/JSONC MCP configuration file."""
    existed = config_path.exists()
    data: dict[str, Any] = {}

    if existed:
        raw_text = config_path.read_text(encoding="utf-8")
        if raw_text.strip():
            try:
                loaded = loads_jsonc(raw_text)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Existing JSON configuration at {config_path} is invalid JSON: {exc}"
                ) from exc
            if not isinstance(loaded, dict):
                raise ValueError(
                    f"Existing JSON configuration at {config_path} must have a JSON object at root."
                )
            data = loaded

    existing_container = data.get(container_key)
    if existing_container is not None and not isinstance(existing_container, dict):
        raise ValueError(
            f"Existing JSON configuration at {config_path} has non-object key {container_key!r}."
        )

    container: dict[str, Any] = dict(existing_container) if existing_container else {}
    if container.get(server_name) == server_entry:
        return {
            "path": str(config_path),
            "format": "json",
            "container_key": container_key,
            "action": "unchanged",
            "entry": server_entry,
        }

    base_action = "update" if existed else "create"
    if dry_run:
        return {
            "path": str(config_path),
            "format": "json",
            "container_key": container_key,
            "action": f"would_{base_action}",
            "entry": server_entry,
        }

    container[server_name] = server_entry
    data[container_key] = container
    rendered = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    _atomic_write_text(config_path, rendered)
    return {
        "path": str(config_path),
        "format": "json",
        "container_key": container_key,
        "action": "updated" if existed else "created",
        "entry": server_entry,
    }


def _format_codex_toml_block(server_name: str, server_entry: dict[str, Any]) -> str:
    """Format a Codex ``[mcp_servers.<server_name>]`` TOML section cleanly."""
    command = str(server_entry["command"])
    args = [str(item) for item in server_entry.get("args", [])]
    lines = [
        f"[mcp_servers.{server_name}]",
        f"command = {json.dumps(command)}",
        f"args = {json.dumps(args)}",
    ]
    return "\n".join(lines)


def merge_codex_toml_file(
    config_path: Path,
    server_name: str,
    server_entry: dict[str, Any],
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Non-destructively merge ``[mcp_servers.<server_name>]`` into Codex ``config.toml``."""
    existed = config_path.exists()
    block = _format_codex_toml_block(server_name, server_entry)
    expected_cmd = str(server_entry["command"])
    expected_args = [str(item) for item in server_entry.get("args", [])]

    if existed:
        existing_text = config_path.read_text(encoding="utf-8")
        try:
            parsed = tomllib.loads(existing_text)
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(
                f"Existing TOML configuration at {config_path} is invalid TOML: {exc}"
            ) from exc

        mcp_servers = parsed.get("mcp_servers")
        if isinstance(mcp_servers, dict):
            existing_entry = mcp_servers.get(server_name)
            if isinstance(existing_entry, dict) and (
                existing_entry.get("command") == expected_cmd
                and existing_entry.get("args", []) == expected_args
            ):
                return {
                    "path": str(config_path),
                    "format": "toml",
                    "action": "unchanged",
                    "entry": server_entry,
                }

        header_re = re.compile(
            rf"(?m)^\[mcp_servers\.{re.escape(server_name)}\]\s*(?:#.*)?$"
        )
        match = header_re.search(existing_text)
        if match is not None:
            start = match.start()
            after_header = match.end()
            next_table = re.search(r"(?m)^\[", existing_text[after_header:])
            end = after_header + next_table.start() if next_table is not None else len(existing_text)

            prefix = existing_text[:start]
            suffix = existing_text[end:]
            if suffix and not suffix.startswith("\n"):
                merged_text = f"{prefix}{block}\n\n{suffix.lstrip()}"
            elif suffix:
                merged_text = f"{prefix}{block}\n{suffix}"
            else:
                merged_text = f"{prefix}{block}\n"
        else:
            if isinstance(mcp_servers, dict) and server_name in mcp_servers:
                raise ValueError(
                    f"Existing TOML at {config_path} already defines `mcp_servers.{server_name}` "
                    "without a standard `[mcp_servers.<name>]` table header (e.g. inline table). "
                    "Please convert it to a standard `[mcp_servers.<name>]` table before merging."
                )
            stripped = existing_text.rstrip()
            if stripped:
                merged_text = f"{stripped}\n\n{block}\n"
            else:
                merged_text = f"{block}\n"
    else:
        merged_text = f"{block}\n"

    try:
        tomllib.loads(merged_text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(
            f"Merged TOML validation failed for {config_path}: {exc}"
        ) from exc

    base_action = "update" if existed else "create"
    if dry_run:
        return {
            "path": str(config_path),
            "format": "toml",
            "action": f"would_{base_action}",
            "entry": server_entry,
            "preview": block,
        }

    _atomic_write_text(config_path, merged_text)
    return {
        "path": str(config_path),
        "format": "toml",
        "action": "updated" if existed else "created",
        "entry": server_entry,
    }


def install_skill_file(
    target_path: Path,
    *,
    repo_root: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Install the bundled ``SKILL.md`` to ``target_path`` idempotently."""
    content, source_kind = load_bundled_asset("SKILL.md", repo_root=repo_root)
    existed = target_path.exists()

    if target_path.is_file():
        existing_content = target_path.read_text(encoding="utf-8")
        if existing_content == content:
            return {
                "path": str(target_path),
                "source": source_kind,
                "action": "unchanged",
            }

    base_action = "update" if existed else "create"
    if dry_run:
        return {
            "path": str(target_path),
            "source": source_kind,
            "action": f"would_{base_action}",
        }

    _atomic_write_text(target_path, content)
    return {
        "path": str(target_path),
        "source": source_kind,
        "action": "updated" if existed else "created",
    }


def _vscode_user_mcp_path(home: Path) -> Path:
    """Resolve VS Code's user-scoped ``mcp.json`` path across macOS, Windows, and Linux."""
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Code" / "User" / "mcp.json"
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata).expanduser() if appdata else (home / "AppData" / "Roaming")
        return base / "Code" / "User" / "mcp.json"
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg_config).expanduser() if xdg_config else (home / ".config")
    return base / "Code" / "User" / "mcp.json"


def _ensure_workspace_contained(path: Path, ws_root: Path) -> Path:
    """Ensure every workspace-scoped write stays strictly inside ``ws_root``."""
    resolved = path.resolve(strict=False)
    if not resolved.is_relative_to(ws_root):
        raise ValueError(
            f"Workspace target path {str(path)!r} resolves outside workspace {ws_root}."
        )
    return resolved


def _install_antigravity_user_symlink(
    home: Path,
    checkout_root: Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Ensure ``~/.gemini/config/plugins/gemini-notebook`` links to ``checkout_root``."""
    plugins_dir = home / ".gemini" / "config" / "plugins"
    plugin_link = plugins_dir / "gemini-notebook"

    if plugin_link.is_symlink():
        try:
            current_target = plugin_link.resolve(strict=False)
        except OSError:
            current_target = None
        if current_target == checkout_root.resolve():
            return {
                "path": str(plugin_link),
                "target": str(checkout_root),
                "action": "already_present",
            }
        return {
            "path": str(plugin_link),
            "target": str(checkout_root),
            "existing_target": str(current_target) if current_target else None,
            "action": "skipped_existing_target",
        }

    if plugin_link.exists():
        return {
            "path": str(plugin_link),
            "target": str(checkout_root),
            "action": "skipped_existing_target",
        }

    if dry_run:
        return {
            "path": str(plugin_link),
            "target": str(checkout_root),
            "action": "would_create",
        }

    try:
        plugins_dir.mkdir(parents=True, exist_ok=True)
        plugin_link.symlink_to(checkout_root, target_is_directory=True)
        action = "created"
    except OSError as exc:
        action = f"skipped ({exc})"

    return {
        "path": str(plugin_link),
        "target": str(checkout_root),
        "action": action,
    }


def _install_single_target(
    target: str,
    *,
    scope: str,
    ws_root: Path | None,
    home: Path,
    repo_root: Path | None,
    dry_run: bool,
    explicit_home: bool = False,
) -> dict[str, Any]:
    """Install MCP configuration and `SKILL.md` for a single harness target."""
    checkout_root = detect_plugin_checkout_root(repo_root)
    server_entry = resolve_mcp_server_entry(target, scope, repo_root=repo_root)

    if target == "antigravity":
        if scope == "user":
            if checkout_root is not None:
                plugin_link_res = _install_antigravity_user_symlink(
                    home, checkout_root, dry_run=dry_run
                )
                return {
                    "target": target,
                    "scope": scope,
                    "install_mode": "source_checkout",
                    "plugin_link": plugin_link_res,
                    "mcp_config": {
                        "action": "provided_by_plugin_symlink",
                        "path": str(checkout_root / "mcp_config.json"),
                    },
                    "skill": {
                        "action": "provided_by_plugin_symlink",
                        "path": str(checkout_root / "skills" / "gemini-notebook" / "SKILL.md"),
                    },
                }

            mcp_path = home / ".gemini" / "antigravity" / "mcp_config.json"
            skill_path = (
                home / ".gemini" / "antigravity" / "skills" / "gemini-notebook" / "SKILL.md"
            )
            return {
                "target": target,
                "scope": scope,
                "install_mode": "wheel",
                "mcp_config": merge_mcp_json_file(
                    mcp_path, "mcpServers", MCP_SERVER_NAME, server_entry, dry_run=dry_run
                ),
                "skill": install_skill_file(skill_path, repo_root=repo_root, dry_run=dry_run),
            }

        # scope == "workspace"
        assert ws_root is not None
        skill_path = _ensure_workspace_contained(
            ws_root / ".agents" / "skills" / "gemini-notebook" / "SKILL.md", ws_root
        )
        return {
            "target": target,
            "scope": scope,
            "mcp_config": {
                "action": "skipped_user_scoped",
                "note": (
                    "Antigravity MCP configuration is user-scoped; run with `--scope user` "
                    "to register the MCP server globally."
                ),
            },
            "skill": install_skill_file(skill_path, repo_root=repo_root, dry_run=dry_run),
        }

    if target == "vscode":
        if scope == "user":
            mcp_path = _vscode_user_mcp_path(home)
            skill_path = home / ".copilot" / "skills" / "gemini-notebook" / "SKILL.md"
        else:
            assert ws_root is not None
            mcp_path = _ensure_workspace_contained(ws_root / ".vscode" / "mcp.json", ws_root)
            skill_path = _ensure_workspace_contained(
                ws_root / ".github" / "skills" / "gemini-notebook" / "SKILL.md", ws_root
            )
        return {
            "target": target,
            "scope": scope,
            "mcp_config": merge_mcp_json_file(
                mcp_path, "servers", MCP_SERVER_NAME, server_entry, dry_run=dry_run
            ),
            "skill": install_skill_file(skill_path, repo_root=repo_root, dry_run=dry_run),
        }

    if target == "cursor":
        if scope == "user":
            mcp_path = home / ".cursor" / "mcp.json"
            skill_path = home / ".cursor" / "skills" / "gemini-notebook" / "SKILL.md"
        else:
            assert ws_root is not None
            mcp_path = _ensure_workspace_contained(ws_root / ".cursor" / "mcp.json", ws_root)
            skill_path = _ensure_workspace_contained(
                ws_root / ".cursor" / "skills" / "gemini-notebook" / "SKILL.md", ws_root
            )
        return {
            "target": target,
            "scope": scope,
            "mcp_config": merge_mcp_json_file(
                mcp_path, "mcpServers", MCP_SERVER_NAME, server_entry, dry_run=dry_run
            ),
            "skill": install_skill_file(skill_path, repo_root=repo_root, dry_run=dry_run),
        }

    if target == "claude":
        if scope == "user":
            mcp_path = home / ".claude.json"
            skill_path = home / ".claude" / "skills" / "gemini-notebook" / "SKILL.md"
        else:
            assert ws_root is not None
            mcp_path = _ensure_workspace_contained(ws_root / ".mcp.json", ws_root)
            skill_path = _ensure_workspace_contained(
                ws_root / ".claude" / "skills" / "gemini-notebook" / "SKILL.md", ws_root
            )
        return {
            "target": target,
            "scope": scope,
            "mcp_config": merge_mcp_json_file(
                mcp_path, "mcpServers", MCP_SERVER_NAME, server_entry, dry_run=dry_run
            ),
            "skill": install_skill_file(skill_path, repo_root=repo_root, dry_run=dry_run),
        }

    if target == "codex":
        if scope == "user":
            mcp_path = home / ".codex" / "config.toml"
            skill_path = home / ".codex" / "skills" / "gemini-notebook" / "SKILL.md"
        else:
            assert ws_root is not None
            mcp_path = _ensure_workspace_contained(ws_root / ".codex" / "config.toml", ws_root)
            skill_path = _ensure_workspace_contained(
                ws_root / ".agents" / "skills" / "gemini-notebook" / "SKILL.md", ws_root
            )
        return {
            "target": target,
            "scope": scope,
            "mcp_config": merge_codex_toml_file(
                mcp_path, MCP_SERVER_NAME, server_entry, dry_run=dry_run
            ),
            "skill": install_skill_file(skill_path, repo_root=repo_root, dry_run=dry_run),
        }

    if target == "t3code":
        if scope == "user":
            mcp_path = _t3code_user_settings_path(home, explicit_home=explicit_home)
            skill_path = home / ".agents" / "skills" / "gemini-notebook" / "SKILL.md"
            skill_res = install_skill_file(skill_path, repo_root=repo_root, dry_run=dry_run)
            if _is_live_t3code_agent_session() and not explicit_home:
                mcp_res: dict[str, Any] = {
                    "action": "deferred_to_t3_mcp_server_update",
                    "path": str(mcp_path),
                    "format": "json",
                    "container_key": "mcpServers",
                    "entry": server_entry,
                    "t3_mcp_server_update": {
                        "name": MCP_SERVER_NAME,
                        "server": {"enabled": True, **server_entry},
                    },
                    "note": (
                        "Running inside a live T3 Code agent session: register "
                        f"{MCP_SERVER_NAME!r} via T3 Code's `t3_mcp_server_update` tool "
                        "instead of writing settings.json directly."
                    ),
                }
            else:
                mcp_res = merge_mcp_json_file(
                    mcp_path, "mcpServers", MCP_SERVER_NAME, server_entry, dry_run=dry_run
                )
            return {
                "target": "t3code",
                "scope": scope,
                "mcp_config": mcp_res,
                "skill": skill_res,
            }

        assert ws_root is not None
        skill_path = _ensure_workspace_contained(
            ws_root / ".agents" / "skills" / "gemini-notebook" / "SKILL.md", ws_root
        )
        return {
            "target": "t3code",
            "scope": scope,
            "mcp_config": {
                "action": "skipped_user_scoped",
                "entry": server_entry,
                "note": (
                    "T3 Code manages MCP servers in its control plane (`~/.t3/userdata/settings.json`, "
                    "Settings -> Tools, or `t3_mcp_server_update`); run with `--scope user` outside T3 Code "
                    "or call `t3_mcp_server_update` from a T3 Code thread."
                ),
            },
            "skill": install_skill_file(skill_path, repo_root=repo_root, dry_run=dry_run),
        }

    raise ValueError(f"Unsupported target {target!r}.")


def install_harness(
    target: str = "antigravity",
    *,
    scope: str = "user",
    workspace_dir: str | Path | None = None,
    dry_run: bool = False,
    home_dir: Path | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Install MCP server configuration and `SKILL.md` for one or all agent harnesses."""
    target = normalize_target_name(target)
    if target != "all" and target not in SUPPORTED_TARGETS:
        raise ValueError(
            f"Unsupported target {target!r}. Expected one of {(*SUPPORTED_TARGETS, 'all')}."
        )
    if scope not in VALID_SCOPES:
        raise ValueError(f"Unsupported scope {scope!r}. Expected one of {VALID_SCOPES}.")

    explicit_home = home_dir is not None
    home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home().resolve()
    ws_root: Path | None = None
    if scope == "workspace":
        ws_root = resolve_workspace_dir(workspace_dir)
        if ws_root == Path(ws_root.anchor):
            raise ValueError(f"Refusing to use filesystem root {str(ws_root)!r} as workspace directory.")

    if target == "all":
        results = [
            _install_single_target(
                t,
                scope=scope,
                ws_root=ws_root,
                home=home,
                repo_root=repo_root,
                dry_run=dry_run,
                explicit_home=explicit_home,
            )
            for t in SUPPORTED_TARGETS
        ]
        return {
            "status": "ok",
            "target": "all",
            "scope": scope,
            "dry_run": dry_run,
            "workspace_dir": str(ws_root) if ws_root is not None else None,
            "results": results,
        }

    single = _install_single_target(
        target,
        scope=scope,
        ws_root=ws_root,
        home=home,
        repo_root=repo_root,
        dry_run=dry_run,
        explicit_home=explicit_home,
    )
    return {
        "status": "ok",
        "dry_run": dry_run,
        "workspace_dir": str(ws_root) if ws_root is not None else None,
        **single,
    }
