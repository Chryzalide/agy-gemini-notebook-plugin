"""Engine 2 Auth Storage Management (File `0600` & Optional OS Keyring Backend).

Supports two storage backends controlled via `NOTEBOOKLM_STORAGE_BACKEND`:
- `file` (default): Owner-only (`0o600`) `storage_state.json` inside `0o700` directories.
- `keyring` (optional extra `keyring>=25.0.0`): Stores session JSON inside the OS
  credential store (`service="agy-gemini-notebook"`, `username="profile:<name>"`)
  and materializes it into an ephemeral `0o600` file inside a `0o700` temp directory
  strictly for the lifetime of each `NotebookLMClient` session without mutating
  process-wide environment variables.
"""

from __future__ import annotations

import importlib
import json
import math
import os
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agy_gemini_notebook.config import extract_and_validate_resource_id

PLUGIN_ROOT = Path(__file__).resolve().parent.parent.parent


def default_user_auth_dir() -> Path:
    """Return the dedicated per-user directory for Engine 2 session storage."""
    explicit_home = os.environ.get("NOTEBOOKLM_HOME", "").strip()
    if explicit_home:
        return Path(explicit_home).expanduser()
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        base = (
            Path(local_app_data).expanduser()
            if local_app_data
            else (Path.home() / "AppData" / "Local")
        )
        return base / "agy-gemini-notebook" / "notebooklm-auth"
    if sys.platform == "darwin" and not os.environ.get("XDG_CONFIG_HOME", "").strip():
        return Path.home() / "Library" / "Application Support" / "agy-gemini-notebook" / "notebooklm-auth"
    xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg_config).expanduser() if xdg_config else (Path.home() / ".config")
    return base / "agy-gemini-notebook" / "notebooklm-auth"


_INITIAL_DEFAULT_FALLBACK_AUTH_DIR = default_user_auth_dir()
DEFAULT_FALLBACK_AUTH_DIR = _INITIAL_DEFAULT_FALLBACK_AUTH_DIR


def resolve_fallback_auth_dir(explicit: Path | None = None) -> Path:
    """Resolve the active fallback auth directory, honoring explicit paths and test patches."""
    if explicit is not None:
        return explicit
    if DEFAULT_FALLBACK_AUTH_DIR != _INITIAL_DEFAULT_FALLBACK_AUTH_DIR:
        return DEFAULT_FALLBACK_AUTH_DIR
    return default_user_auth_dir()
KEYRING_SERVICE_NAME = "agy-gemini-notebook"
STORAGE_BACKEND_ENV_VAR = "NOTEBOOKLM_STORAGE_BACKEND"
DEFAULT_STORAGE_BACKEND = "file"
ALLOWED_STORAGE_BACKENDS: frozenset[str] = frozenset({"file", "keyring"})
_CRITICAL_AUTH_COOKIES: frozenset[str] = frozenset(
    {
        "SID",
        "HSID",
        "SSID",
        "APISID",
        "SAPISID",
        "__Secure-1PSID",
        "__Secure-3PSID",
        "__Secure-1PSIDTS",
        "__Secure-3PSIDTS",
        "OSID",
        "LSID",
    }
)
# Rescale implausibly large epochs (e.g. Firefox 142+ ms or µs cookie stores) to seconds.
_MAX_PLAUSIBLE_EXPIRY_SECONDS = 32_503_680_000  # 3000-01-01T00:00:00Z
_MAX_PLAUSIBLE_EXPIRY_MILLISECONDS = 32_503_680_000_000
_MAX_PLAUSIBLE_EXPIRY_MICROSECONDS = 32_503_680_000_000_000


def normalize_profile_name(profile: str | None = None) -> str:
    """Validate and normalize a NotebookLM profile name (defaults to `'default'`)."""
    raw = (profile or "").strip() or "default"
    return extract_and_validate_resource_id(raw, "profile")


def keyring_username(profile: str | None = None) -> str:
    """Return the canonical OS keyring username (`profile:<name>`) for a profile."""
    return f"profile:{normalize_profile_name(profile)}"


def resolve_storage_backend(explicit: str | None = None) -> str:
    """Resolve and validate the active Engine 2 storage backend (`file` or `keyring`)."""
    raw = (
        explicit
        if explicit is not None
        else os.environ.get(STORAGE_BACKEND_ENV_VAR, DEFAULT_STORAGE_BACKEND)
    )
    cleaned = (raw or "").strip().lower() or DEFAULT_STORAGE_BACKEND
    if cleaned not in ALLOWED_STORAGE_BACKENDS:
        raise ValueError(
            f"Invalid {STORAGE_BACKEND_ENV_VAR} value {raw!r}. "
            f"Expected one of: {sorted(ALLOWED_STORAGE_BACKENDS)}."
        )
    return cleaned


def is_keyring_installed() -> bool:
    """Return True if the optional `keyring` package is importable."""
    try:
        importlib.import_module("keyring")
        return True
    except ImportError:
        return False


def _get_keyring_module() -> Any:
    """Import and return the `keyring` module or raise an actionable installation error."""
    try:
        return importlib.import_module("keyring")
    except ImportError as exc:
        raise RuntimeError(
            "Optional dependency `keyring` is not installed. "
            "Install it with `pip install -e '.[keyring]'` (or `uv sync --extra keyring`)."
        ) from exc


def describe_keyring_backend() -> dict[str, Any]:
    """Inspect whether `keyring` is installed and backed by a usable OS credential store."""
    if not is_keyring_installed():
        return {
            "installed": False,
            "available": False,
            "backend": None,
            "error": (
                "Optional dependency `keyring` is not installed. "
                "Install with `pip install -e '.[keyring]'`."
            ),
        }

    try:
        kr_mod = _get_keyring_module()
        if hasattr(kr_mod, "get_keyring"):
            backend_obj = kr_mod.get_keyring()
            backend_cls = type(backend_obj)
            backend_name = f"{backend_cls.__module__}.{backend_cls.__qualname__}"
            mod_lower = backend_cls.__module__.lower()
            cls_lower = backend_cls.__name__.lower()
            is_unusable = (
                "keyring.backends.fail" in mod_lower
                or "keyring.backends.null" in mod_lower
                or cls_lower in {"failkeyring", "nullkeyring"}
            )
            if is_unusable:
                return {
                    "installed": True,
                    "available": False,
                    "backend": backend_name,
                    "error": (
                        f"No usable OS keyring backend detected ({backend_name}). "
                        "Configure a system secret service (macOS Keychain, Windows Credential Locker, "
                        "or Linux SecretService/KWallet) or use `NOTEBOOKLM_STORAGE_BACKEND=file`."
                    ),
                }
            return {
                "installed": True,
                "available": True,
                "backend": backend_name,
                "error": None,
            }
        return {
            "installed": True,
            "available": True,
            "backend": "keyring.custom",
            "error": None,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "installed": True,
            "available": False,
            "backend": None,
            "error": str(exc),
        }


def validate_storage_state_json(raw_json: str) -> str:
    """Ensure a `storage_state.json` secret payload is a non-empty valid JSON object."""
    text = (raw_json or "").strip()
    if not text:
        raise ValueError("Storage state payload must not be empty.")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Storage state payload is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise TypeError("Storage state payload must be a JSON object.")
    return text


def _normalize_cookie_expiry_seconds(raw_expiry: Any) -> float | None:
    """Return a positive epoch expiry in seconds, or None for session/missing/invalid values."""
    if raw_expiry is None or isinstance(raw_expiry, bool):
        return None
    if isinstance(raw_expiry, str) and not raw_expiry.strip():
        return None
    if not isinstance(raw_expiry, (int, float, str)):
        return None
    try:
        numeric = float(raw_expiry)
    except ValueError:
        return None
    if not math.isfinite(numeric) or numeric <= 0:
        return None
    if _MAX_PLAUSIBLE_EXPIRY_MILLISECONDS < numeric <= _MAX_PLAUSIBLE_EXPIRY_MICROSECONDS:
        numeric /= 1_000_000.0
    elif _MAX_PLAUSIBLE_EXPIRY_SECONDS < numeric <= _MAX_PLAUSIBLE_EXPIRY_MILLISECONDS:
        numeric /= 1_000.0
    return numeric


def inspect_session_expiry(
    raw_payload: str | dict[str, Any],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Inspect Engine 2 `storage_state.json` cookie expiration timestamps without exposing values."""
    if isinstance(raw_payload, str):
        try:
            parsed = json.loads(raw_payload)
        except json.JSONDecodeError:
            return {
                "valid_json": False,
                "expired": False,
                "cookie_count": 0,
                "dated_cookie_count": 0,
                "expired_cookies": [],
                "expires_at": None,
                "error": "Invalid storage_state JSON payload.",
            }
    elif isinstance(raw_payload, dict):
        parsed = raw_payload
    else:
        return {
            "valid_json": False,
            "expired": False,
            "cookie_count": 0,
            "dated_cookie_count": 0,
            "expired_cookies": [],
            "expires_at": None,
            "error": "Invalid storage_state JSON payload.",
        }

    if not isinstance(parsed, dict):
        return {
            "valid_json": False,
            "expired": False,
            "cookie_count": 0,
            "dated_cookie_count": 0,
            "expired_cookies": [],
            "expires_at": None,
            "error": "Invalid storage_state JSON payload.",
        }

    cookies = parsed.get("cookies", [])
    if not isinstance(cookies, list):
        return {
            "valid_json": False,
            "expired": False,
            "cookie_count": 0,
            "dated_cookie_count": 0,
            "expired_cookies": [],
            "expires_at": None,
            "error": "Invalid storage_state JSON payload.",
        }

    now_ts = time.time() if now is None else now
    valid_rows = 0
    dated_cookie_count = 0
    session_cookie_count = 0
    dated_by_name: dict[str, list[float]] = {}
    session_names: set[str] = set()

    for entry in cookies:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        valid_rows += 1
        raw_exp = entry.get("expires", entry.get("expirationDate", entry.get("expiry")))
        exp_sec = _normalize_cookie_expiry_seconds(raw_exp)
        if exp_sec is None:
            session_cookie_count += 1
            session_names.add(name)
        else:
            dated_cookie_count += 1
            dated_by_name.setdefault(name, []).append(exp_sec)

    expired_by_name: dict[str, float] = {}
    future_by_name: dict[str, float] = {}
    for name, timestamps in dated_by_name.items():
        if name in session_names:
            continue
        max_ts = max(timestamps)
        if max_ts <= now_ts:
            expired_by_name[name] = max_ts
        else:
            future_by_name[name] = max_ts

    expired_critical = sorted(name for name in expired_by_name if name in _CRITICAL_AUTH_COOKIES)
    all_dated_expired = bool(
        dated_cookie_count > 0
        and session_cookie_count == 0
        and len(expired_by_name) == len(dated_by_name)
    )
    expired = bool(expired_critical or all_dated_expired)
    expired_cookies = (
        expired_critical
        if expired_critical
        else (sorted(expired_by_name) if all_dated_expired else [])
    )

    expires_at: str | None = None
    if expired and expired_cookies:
        earliest_expired = min(expired_by_name[name] for name in expired_cookies)
        expires_at = datetime.fromtimestamp(earliest_expired, tz=UTC).isoformat()
    elif future_by_name:
        future_critical = [
            ts for name, ts in future_by_name.items() if name in _CRITICAL_AUTH_COOKIES
        ]
        target_ts = min(future_critical) if future_critical else min(future_by_name.values())
        expires_at = datetime.fromtimestamp(target_ts, tz=UTC).isoformat()

    return {
        "valid_json": True,
        "expired": expired,
        "cookie_count": valid_rows,
        "dated_cookie_count": dated_cookie_count,
        "expired_cookies": expired_cookies,
        "expires_at": expires_at,
        "error": None,
    }


def secure_storage_permissions(storage_file: Path, base_dir: Path | None = None) -> None:
    """Enforce owner-only directory (`0o700`) and file (`0o600`) permissions on session cookie storage."""
    if os.name == "nt":
        return
    home = Path.home().resolve()
    dirs_to_secure: list[Path] = []
    if base_dir is not None:
        dirs_to_secure.extend([base_dir, base_dir / "profiles"])
    dirs_to_secure.append(storage_file.parent)

    for d in dirs_to_secure:
        with suppress(OSError):
            resolved = d.resolve()
            if resolved in (home, Path(resolved.anchor)):
                continue
            if d.is_dir():
                os.chmod(d, 0o700)
    with suppress(OSError):
        if storage_file.is_file():
            os.chmod(storage_file, 0o600)


def check_storage_permissions(storage_file: Path) -> dict[str, Any]:
    """Audit POSIX permissions of a session storage file (`0600`) and its parent directory (`0700`)."""
    resolved = storage_file.expanduser().resolve()
    if not resolved.is_file():
        return {
            "path": str(resolved),
            "exists": False,
            "file_mode": None,
            "file_secure": False,
            "dir_mode": None,
            "dir_secure": False,
            "posix_permissions_supported": os.name != "nt",
            "ok": False,
            "issues": [f"Storage file does not exist: {resolved}"],
        }

    if os.name == "nt":
        return {
            "path": str(resolved),
            "exists": True,
            "file_mode": "ntfs_acl",
            "file_secure": True,
            "dir_mode": "ntfs_acl",
            "dir_secure": True,
            "posix_permissions_supported": False,
            "ok": True,
            "issues": [],
        }

    issues: list[str] = []
    file_mode_int = stat.S_IMODE(resolved.stat().st_mode)
    file_mode_str = f"{file_mode_int:04o}"
    file_secure = (file_mode_int & 0o077) == 0
    if not file_secure:
        issues.append(
            f"File {resolved} has overly permissive mode {file_mode_str} (expected 0600)."
        )

    parent = resolved.parent
    home = Path.home().resolve()
    if parent in (home, Path(parent.anchor)):
        dir_mode_str = f"{stat.S_IMODE(parent.stat().st_mode):04o}"
        dir_secure = True
    else:
        dir_mode_int = stat.S_IMODE(parent.stat().st_mode)
        dir_mode_str = f"{dir_mode_int:04o}"
        dir_secure = (dir_mode_int & 0o077) == 0
        if not dir_secure:
            issues.append(
                f"Parent directory {parent} has overly permissive mode {dir_mode_str} (expected 0700)."
            )

    return {
        "path": str(resolved),
        "exists": True,
        "file_mode": file_mode_str,
        "file_secure": file_secure,
        "dir_mode": dir_mode_str,
        "dir_secure": dir_secure,
        "posix_permissions_supported": True,
        "ok": file_secure and dir_secure,
        "issues": issues,
    }


def discover_storage_files(
    profile: str | None = None,
    storage_path: str | None = None,
    *,
    fallback_dir: Path | None = None,
    include_notebooklm_paths: bool = True,
) -> list[Path]:
    """Return deduplicated existing `storage_state.json` files for `profile` in priority order."""
    prof = normalize_profile_name(profile)
    candidates: list[Path] = []

    if storage_path:
        candidates.append(Path(storage_path).expanduser())

    if include_notebooklm_paths:
        with suppress(Exception):
            from notebooklm.paths import get_storage_path

            p = get_storage_path(profile=profile) if profile else get_storage_path()
            candidates.append(Path(p))

    default_home = Path(os.environ.get("NOTEBOOKLM_HOME", "~/.notebooklm")).expanduser()
    eff_fallback = resolve_fallback_auth_dir(fallback_dir)
    candidates.extend(
        [
            eff_fallback / "profiles" / prof / "storage_state.json",
            eff_fallback / "storage_state.json",
            default_home / "profiles" / prof / "storage_state.json",
            default_home / "storage_state.json",
        ]
    )

    found: list[Path] = []
    seen: set[Path] = set()
    for cand in candidates:
        with suppress(OSError):
            if cand.is_file():
                resolved = cand.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(cand)
    return found


def default_user_storage_file(
    profile: str | None = None,
    storage_path: str | None = None,
) -> Path:
    """Return the canonical target file path when writing or migrating session state to disk."""
    if storage_path:
        return Path(storage_path).expanduser()
    prof = normalize_profile_name(profile)
    explicit_home = os.environ.get("NOTEBOOKLM_HOME", "").strip()
    if explicit_home:
        return Path(explicit_home).expanduser() / "profiles" / prof / "storage_state.json"
    return resolve_fallback_auth_dir() / "profiles" / prof / "storage_state.json"


def write_storage_file_atomic(
    target: Path,
    payload: str,
    *,
    base_dir: Path | None = None,
) -> Path:
    """Atomically write a validated storage JSON payload to `target` with `0o600`/`0o700` permissions."""
    cleaned = validate_storage_state_json(payload)
    target = target.expanduser()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    secure_storage_permissions(target, base_dir=base_dir)

    fd, tmp_name = tempfile.mkstemp(prefix=".storage_state.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(cleaned)
            fh.flush()
            with suppress(OSError):
                os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
    except Exception:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise

    secure_storage_permissions(target, base_dir=base_dir)
    return target


def secure_unlink_file(path: Path) -> bool:
    """Best-effort overwrite with zeros and unlink a sensitive session file."""
    target = path.expanduser()
    if not target.is_file():
        return False
    with suppress(OSError):
        size = target.stat().st_size
        if size > 0:
            with target.open("r+b") as fh:
                fh.write(b"\x00" * size)
                fh.flush()
                with suppress(OSError):
                    os.fsync(fh.fileno())
    target.unlink(missing_ok=True)
    return True


def read_keyring_secret(profile: str | None = None) -> str | None:
    """Read the serialized `storage_state.json` string from OS keyring for `profile`."""
    kr_mod = _get_keyring_module()
    backend_info = describe_keyring_backend()
    if not backend_info.get("available"):
        raise RuntimeError(
            backend_info.get("error") or "No usable OS keyring backend is available."
        )
    secret = kr_mod.get_password(KEYRING_SERVICE_NAME, keyring_username(profile))
    if secret is None:
        return None
    cleaned = str(secret).strip()
    return cleaned or None


def write_keyring_secret(payload: str, profile: str | None = None) -> dict[str, Any]:
    """Validate and store a serialized `storage_state.json` string in the OS keyring."""
    cleaned = validate_storage_state_json(payload)
    kr_mod = _get_keyring_module()
    backend_info = describe_keyring_backend()
    if not backend_info.get("available"):
        raise RuntimeError(
            backend_info.get("error") or "No usable OS keyring backend is available."
        )
    prof = normalize_profile_name(profile)
    user = keyring_username(prof)
    kr_mod.set_password(KEYRING_SERVICE_NAME, user, cleaned)
    return {
        "service": KEYRING_SERVICE_NAME,
        "username": user,
        "profile": prof,
        "backend": backend_info.get("backend"),
        "bytes": len(cleaned.encode("utf-8")),
    }


def delete_keyring_secret(profile: str | None = None) -> bool:
    """Delete the stored session secret from the OS keyring if present."""
    kr_mod = _get_keyring_module()
    backend_info = describe_keyring_backend()
    if not backend_info.get("available"):
        raise RuntimeError(
            backend_info.get("error") or "No usable OS keyring backend is available."
        )
    user = keyring_username(profile)
    existing = kr_mod.get_password(KEYRING_SERVICE_NAME, user)
    if existing is None:
        return False
    try:
        kr_mod.delete_password(KEYRING_SERVICE_NAME, user)
    except Exception as exc:
        if "not found" in str(exc).lower() or type(exc).__name__ == "PasswordDeleteError":
            return False
        raise
    return True


def has_keyring_secret(profile: str | None = None) -> bool:
    """Return True if a usable OS keyring holds a non-empty secret for `profile`."""
    try:
        return bool(read_keyring_secret(profile))
    except Exception:  # noqa: BLE001
        return False


@contextmanager
def ephemeral_storage_file(secret_payload: str) -> Iterator[Path]:
    """Materialize a keyring secret into an ephemeral `0o600` file inside a `0o700` temp directory.

    Each invocation creates an isolated directory via `tempfile.mkdtemp`, making concurrent
    async usage across multiple profiles completely safe without mutating process env vars.
    The file is overwritten and removed together with its directory in `finally`.
    """
    cleaned = validate_storage_state_json(secret_payload)
    tmp_dir = Path(tempfile.mkdtemp(prefix="agy-nb-auth-"))
    storage_file = tmp_dir / "storage_state.json"
    try:
        os.chmod(tmp_dir, 0o700)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(storage_file, flags, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(cleaned)
                fh.flush()
        except Exception:
            with suppress(OSError):
                os.close(fd)
            raise
        os.chmod(storage_file, 0o600)
        yield storage_file
    finally:
        with suppress(OSError):
            secure_unlink_file(storage_file)
        shutil.rmtree(tmp_dir, ignore_errors=True)


def get_auth_storage_status(
    profile: str | None = None,
    storage_path: str | None = None,
    *,
    backend: str | None = None,
    fallback_dir: Path | None = None,
) -> dict[str, Any]:
    """Return a structured status report for Engine 2 credential storage (file vs keyring)."""
    prof = normalize_profile_name(profile)
    active_backend = resolve_storage_backend(backend)
    kr_info = describe_keyring_backend()
    kr_secret: str | None = None
    if kr_info.get("available"):
        with suppress(Exception):
            kr_secret = read_keyring_secret(prof)
    kr_has_secret = bool(kr_secret)

    existing_files = discover_storage_files(
        profile=prof,
        storage_path=storage_path,
        fallback_dir=fallback_dir,
    )
    primary_file = existing_files[0] if existing_files else None
    file_audits = [check_storage_permissions(p) for p in existing_files]
    env_auth_raw = os.environ.get("NOTEBOOKLM_AUTH_JSON")
    env_auth_set = bool(env_auth_raw)

    if env_auth_set:
        effective_source = "env:NOTEBOOKLM_AUTH_JSON"
    elif active_backend == "keyring":
        effective_source = "keyring" if kr_has_secret else "none"
    else:
        effective_source = "file" if primary_file is not None else "none"

    expiry_info: dict[str, Any] | None = None
    if effective_source == "env:NOTEBOOKLM_AUTH_JSON" and env_auth_raw is not None:
        expiry_info = inspect_session_expiry(env_auth_raw)
    elif effective_source == "keyring" and kr_secret is not None:
        expiry_info = inspect_session_expiry(kr_secret)
    elif effective_source == "file" and primary_file is not None:
        try:
            expiry_info = inspect_session_expiry(primary_file.read_text(encoding="utf-8"))
        except OSError as exc:
            expiry_info = {
                "valid_json": False,
                "expired": False,
                "cookie_count": 0,
                "dated_cookie_count": 0,
                "expired_cookies": [],
                "expires_at": None,
                "error": f"Failed to read session storage file: {exc}",
            }

    session_expired = bool(expiry_info and expiry_info["expired"])
    session_valid = bool(
        effective_source != "none"
        and expiry_info is not None
        and expiry_info["valid_json"]
        and not expiry_info["expired"]
    )

    warnings: list[str] = []
    if active_backend == "keyring":
        if not kr_info.get("available"):
            warnings.append(
                kr_info.get("error")
                or "NOTEBOOKLM_STORAGE_BACKEND=keyring is set, but no usable OS keyring is available."
            )
        if existing_files:
            warnings.append(
                f"{len(existing_files)} plaintext storage_state.json file(s) still exist on disk while "
                "keyring mode is active; run `agy-gemini-notebook auth-storage migrate-to-keyring` "
                "or remove old files once verified."
            )
    if expiry_info is not None:
        if expiry_info["expired"]:
            expired_list = ", ".join(expiry_info["expired_cookies"])
            warnings.append(
                f"Engine 2 session cookies appear expired ({expired_list}); "
                "refresh with `agy-gemini-notebook login --browser-cookies auto`."
            )
        elif not expiry_info["valid_json"]:
            warnings.append(
                expiry_info.get("error")
                or "Engine 2 session payload is not valid JSON; re-run `agy-gemini-notebook login`."
            )
    for audit in file_audits:
        if not audit.get("ok"):
            warnings.extend(audit.get("issues") or [])

    return {
        "status": "ok",
        "active_backend": active_backend,
        "env_var": os.environ.get(STORAGE_BACKEND_ENV_VAR),
        "profile": prof,
        "effective_source": effective_source,
        "env_auth_json_set": env_auth_set,
        "session_expiry": expiry_info,
        "session_expired": session_expired,
        "session_valid": session_valid,
        "keyring": {
            **kr_info,
            "service": KEYRING_SERVICE_NAME,
            "username": keyring_username(prof),
            "has_secret": kr_has_secret,
        },
        "file": {
            "primary_path": str(primary_file) if primary_file else None,
            "existing_paths": [str(p) for p in existing_files],
            "has_file": primary_file is not None,
            "permissions": file_audits[0] if file_audits else None,
            "all_permissions": file_audits,
        },
        "warnings": warnings,
    }


def migrate_to_keyring(
    profile: str | None = None,
    storage_path: str | None = None,
    *,
    keep_files: bool = False,
    fallback_dir: Path | None = None,
) -> dict[str, Any]:
    """Migrate Engine 2 `storage_state.json` from disk into the OS keyring."""
    prof = normalize_profile_name(profile)
    kr_info = describe_keyring_backend()
    if not kr_info.get("available"):
        raise RuntimeError(
            kr_info.get("error")
            or "Cannot migrate to keyring: no usable OS keyring backend is available."
        )

    existing_files = discover_storage_files(
        profile=prof,
        storage_path=storage_path,
        fallback_dir=fallback_dir,
    )
    if not existing_files:
        raise FileNotFoundError(
            f"No existing storage_state.json file found for profile {prof!r}. "
            "Run `agy-gemini-notebook login` first."
        )

    primary = existing_files[0]
    raw_payload = primary.read_text(encoding="utf-8")
    cleaned = validate_storage_state_json(raw_payload)
    written_meta = write_keyring_secret(cleaned, profile=prof)

    # Verify read-back before removing any plaintext file on disk
    readback = read_keyring_secret(prof)
    if readback != cleaned:
        raise RuntimeError(
            "OS keyring read-back verification failed; plaintext storage files were NOT removed."
        )

    removed_files: list[str] = []
    kept_files: list[str] = []
    for path in existing_files:
        if keep_files:
            kept_files.append(str(path))
        else:
            if secure_unlink_file(path):
                removed_files.append(str(path))

    return {
        "status": "migrated",
        "backend": "keyring",
        "profile": prof,
        "service": written_meta["service"],
        "username": written_meta["username"],
        "keyring_backend": written_meta["backend"],
        "bytes": written_meta["bytes"],
        "source_file": str(primary),
        "removed_files": removed_files,
        "kept_files": kept_files,
        "next_step": (
            "Export `NOTEBOOKLM_STORAGE_BACKEND=keyring` in your shell or MCP server environment "
            "to load Engine 2 sessions from the OS keyring."
        ),
    }


def migrate_to_file(
    profile: str | None = None,
    storage_path: str | None = None,
    *,
    remove_keyring: bool = True,
) -> dict[str, Any]:
    """Migrate an Engine 2 session secret from the OS keyring back to a `0o600` file on disk."""
    prof = normalize_profile_name(profile)
    secret = read_keyring_secret(prof)
    if not secret:
        raise FileNotFoundError(
            f"No session secret found in OS keyring for service={KEYRING_SERVICE_NAME!r}, "
            f"username={keyring_username(prof)!r}."
        )

    cleaned = validate_storage_state_json(secret)
    target = default_user_storage_file(profile=prof, storage_path=storage_path)
    base_dir = target.parent.parent.parent if storage_path is None else None
    written_path = write_storage_file_atomic(target, cleaned, base_dir=base_dir)

    # Verify written file before deleting keyring entry
    on_disk = written_path.read_text(encoding="utf-8")
    if on_disk != cleaned:
        raise RuntimeError(
            "File read-back verification failed; OS keyring entry was NOT removed."
        )

    removed = False
    if remove_keyring:
        removed = delete_keyring_secret(prof)

    perm_check = check_storage_permissions(written_path)
    return {
        "status": "migrated",
        "backend": "file",
        "profile": prof,
        "storage_path": str(written_path),
        "file_mode": perm_check.get("file_mode"),
        "dir_mode": perm_check.get("dir_mode"),
        "permissions_ok": perm_check.get("ok"),
        "keyring_entry_removed": removed,
        "next_step": (
            "Unset `NOTEBOOKLM_STORAGE_BACKEND` or set `NOTEBOOKLM_STORAGE_BACKEND=file` "
            "to load Engine 2 sessions from disk."
        ),
    }
