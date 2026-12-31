"""Regression tests for Lot 10 (v1.10.0): uv.lock, typing, coverage, cross-OS CI, single version source & GitHub Releases."""

from __future__ import annotations

import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

import agy_gemini_notebook._release as release_mod
import agy_gemini_notebook.doctor as doctor_mod
from agy_gemini_notebook import __version__, auth_store

REPO_ROOT = Path(__file__).resolve().parent.parent


def _copy_version_surfaces(dest: Path) -> None:
    """Copy the minimal set of files inspected by `verify_version_parity()`."""
    for rel in (
        "src/agy_gemini_notebook/__init__.py",
        "pyproject.toml",
        "plugin.json",
        "scripts/setup.sh",
        "sidecars/notebook_context_panel/ui.html",
        "README.md",
        "uv.lock",
    ):
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / rel, target)


# -----------------------------------------------------------------------------
# 1. uv.lock presence, schema, bounds, and hygiene
# -----------------------------------------------------------------------------


def test_uv_lock_valid_version_synced_and_no_local_paths() -> None:
    lock_path = REPO_ROOT / "uv.lock"
    assert lock_path.is_file(), "uv.lock must exist and be tracked by Git"

    raw_text = lock_path.read_text(encoding="utf-8")
    assert "/home/" not in raw_text
    assert "/Users/" not in raw_text
    assert "C:\\Users\\" not in raw_text
    assert "file://" not in raw_text

    lock_data = tomllib.loads(raw_text)
    assert isinstance(lock_data.get("version"), int)
    assert lock_data.get("requires-python") == ">=3.11"

    packages = lock_data.get("package")
    assert isinstance(packages, list) and len(packages) > 10

    root_entries = [
        pkg
        for pkg in packages
        if isinstance(pkg, dict)
        and pkg.get("name") == "agy-gemini-notebook-plugin"
        and pkg.get("source") in ({"editable": "."}, {"virtual": "."})
    ]
    assert len(root_entries) == 1
    assert root_entries[0].get("version") in (None, __version__)
    assert root_entries[0]["metadata"]["provides-extras"] == ["all", "dev", "keyring", "rpc"]
    assert release_mod.verify_uv_lock_coherence(REPO_ROOT, __version__) in (None, __version__)
    assert importlib.metadata.version("agy-gemini-notebook-plugin") == __version__

    pkg_names = {pkg["name"] for pkg in packages if isinstance(pkg, dict) and "name" in pkg}
    for required_pkg in (
        "mcp",
        "httpx",
        "pydantic",
        "notebooklm-py",
        "rookie-cookies",
        "keyring",
        "mypy",
        "pytest",
        "pytest-asyncio",
        "pytest-cov",
        "ruff",
    ):
        assert required_pkg in pkg_names, f"Missing {required_pkg!r} in uv.lock"


def test_pyproject_bounds_typing_coverage_and_py_typed() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "hatchling>=1.25.0" in pyproject["build-system"]["requires"]

    project = pyproject["project"]
    assert project["dynamic"] == ["version"]
    assert "version" not in project
    assert pyproject["tool"]["hatch"]["version"]["path"] == "src/agy_gemini_notebook/__init__.py"

    deps = set(project["dependencies"])
    assert {"mcp>=1.8.0", "httpx>=0.28.0", "pydantic>=2.11.0"}.issubset(deps)

    opt = project["optional-dependencies"]
    assert "notebooklm-py[cookies]>=0.8.5" in opt["rpc"]
    assert "keyring>=25.6.0" in opt["keyring"]
    assert "notebooklm-py[cookies]>=0.8.5" in opt["all"]
    assert "keyring>=25.6.0" in opt["all"]
    for dev_dep in (
        "mypy>=1.15.0",
        "pytest>=8.3.0",
        "pytest-asyncio>=0.25.0",
        "pytest-cov>=6.0.0",
        "ruff>=0.11.0",
    ):
        assert dev_dep in opt["dev"]

    sdist_include = pyproject["tool"]["hatch"]["build"]["targets"]["sdist"]["include"]
    assert "/uv.lock" in sdist_include

    mypy_cfg = pyproject["tool"]["mypy"]
    assert mypy_cfg["python_version"] == "3.11"
    assert mypy_cfg["disallow_untyped_defs"] is True
    assert mypy_cfg["strict_equality"] is True
    assert mypy_cfg["warn_unused_ignores"] is True
    assert "src/agy_gemini_notebook" in mypy_cfg["files"]
    assert "sidecars/notebook_context_panel/server.py" in mypy_cfg["files"]
    assert not mypy_cfg.get("warn_unreachable", False)

    cov_run = pyproject["tool"]["coverage"]["run"]
    cov_report = pyproject["tool"]["coverage"]["report"]
    assert cov_run["source"] == ["agy_gemini_notebook"]
    assert cov_report["fail_under"] >= 85

    assert (REPO_ROOT / "src" / "agy_gemini_notebook" / "py.typed").is_file()
    assert importlib.metadata.version("agy-gemini-notebook-plugin") == __version__


# -----------------------------------------------------------------------------
# 2. Single version source parity & mismatch detection
# -----------------------------------------------------------------------------


def test_verify_version_parity_repo_and_tag() -> None:
    surfaces = release_mod.verify_version_parity(
        REPO_ROOT,
        expected_tag=f"refs/tags/v{__version__}",
    )
    assert set(surfaces.keys()) == {
        "init",
        "pyproject_dynamic_target",
        "plugin_json",
        "setup_sh",
        "sidecar_ui_html",
        "readme_badge",
    }
    assert set(surfaces.values()) == {__version__}

    with pytest.raises(ValueError, match="does not match package version"):
        release_mod.verify_version_parity(REPO_ROOT, expected_tag="refs/tags/v9.9.9")


@pytest.mark.parametrize(
    ("rel_path", "mutator", "expected_label"),
    [
        (
            "plugin.json",
            lambda txt: json.dumps({**json.loads(txt), "version": "9.9.9"}, indent=2),
            "plugin_json",
        ),
        (
            "scripts/setup.sh",
            lambda txt: re.sub(r"Setup Workflow \(v[^)]+\)", "Setup Workflow (v9.9.9)", txt),
            "setup_sh",
        ),
        (
            "sidecars/notebook_context_panel/ui.html",
            lambda txt: re.sub(r"Tri-Engine v[0-9.]+", "Tri-Engine v9.9.9", txt),
            "sidecar_ui_html",
        ),
        (
            "README.md",
            lambda txt: re.sub(r"version-v[0-9.]+-blue", "version-v9.9.9-blue", txt),
            "readme_badge",
        ),
        (
            "uv.lock",
            lambda txt: txt.replace(
                'name = "agy-gemini-notebook-plugin"\n',
                'name = "agy-gemini-notebook-plugin"\nversion = "9.9.9"\n',
                1,
            ),
            "uv_lock",
        ),
        (
            "uv.lock",
            lambda txt: txt.replace('requires-python = ">=3.11"', 'requires-python = ">=3.99"', 1),
            "requires-python",
        ),
    ],
)
def test_verify_version_parity_detects_surface_mismatch(
    tmp_path: Path,
    rel_path: str,
    mutator: Any,
    expected_label: str,
) -> None:
    _copy_version_surfaces(tmp_path)
    target = tmp_path / rel_path
    target.write_text(mutator(target.read_text(encoding="utf-8")), encoding="utf-8")

    with pytest.raises(ValueError, match=expected_label):
        release_mod.verify_version_parity(tmp_path)


def test_verify_version_parity_rejects_static_pyproject_version(tmp_path: Path) -> None:
    _copy_version_surfaces(tmp_path)
    pp = tmp_path / "pyproject.toml"
    text = pp.read_text(encoding="utf-8").replace('dynamic = ["version"]', 'version = "1.10.0"')
    pp.write_text(text, encoding="utf-8")

    with pytest.raises(ValueError, match="static \\[project\\]\\.version"):
        release_mod.verify_version_parity(tmp_path)


# -----------------------------------------------------------------------------
# 3. Release notes extractor & CLI
# -----------------------------------------------------------------------------


def test_extract_release_notes_variants_and_errors(tmp_path: Path) -> None:
    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    for tag in (f"v{__version__}", __version__, f"refs/tags/v{__version__}"):
        notes = release_mod.extract_release_notes(readme_text, tag)
        assert notes.startswith(f"### `v{__version__}`")
        assert "### `v1.9.0`" not in notes
        assert len(notes) > 200

    v190_notes = release_mod.extract_release_notes(readme_text, "v1.9.0")
    assert v190_notes.startswith("### `v1.9.0`")
    assert "### `v1.8.0`" not in v190_notes

    # Final historical entry must stop before `---` / Author section
    v10_notes = release_mod.extract_release_notes(readme_text, "v1.0")
    assert v10_notes.startswith("### `v1.0`")
    assert "## 👤 Author" not in v10_notes
    assert not v10_notes.rstrip().endswith("---")

    with pytest.raises(ValueError, match="Could not find changelog heading"):
        release_mod.extract_release_notes(readme_text, "v99.99.99")

    with pytest.raises(ValueError, match="empty body"):
        release_mod.extract_release_notes(
            "### `v2.0.0` (2027-01-01) — Empty\n\n### `v1.9.0` — Prev\nBody\n",
            "v2.0.0",
        )

    with pytest.raises(ValueError, match="Invalid version or tag"):
        release_mod.extract_release_notes(readme_text, "not-a-version")

    # CLI invocations
    out_file = tmp_path / "release_notes.md"
    rc_notes = release_mod.main(
        ["release-notes", "--tag", f"v{__version__}", "--readme", str(REPO_ROOT / "README.md"), "--output", str(out_file)]
    )
    assert rc_notes == 0
    assert out_file.read_text(encoding="utf-8").startswith(f"### `v{__version__}`")

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "agy_gemini_notebook._release",
            "verify-parity",
            "--repo-root",
            str(REPO_ROOT),
            "--tag",
            f"refs/tags/v{__version__}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert f"Verified version parity ({__version__})" in proc.stdout


# -----------------------------------------------------------------------------
# 4. Cross-OS CI matrix & automated GitHub Release workflow contracts
# -----------------------------------------------------------------------------


def test_ci_and_release_workflows_lot10_contracts() -> None:
    ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    for expected in (
        "ubuntu-latest",
        "macos-latest",
        "windows-latest",
        '"3.11"',
        '"3.12"',
        '"3.13"',
        "actions/setup-node@v6",
        'node-version: "24"',
        'cache-dependency-glob: "uv.lock"',
        "uv sync --locked --all-extras",
        "uv run ruff check .",
        "uv run mypy src sidecars/notebook_context_panel/server.py",
        "uv run pytest --cov=agy_gemini_notebook --cov-report=term-missing",
        "python3 -m agy_gemini_notebook._release verify-parity",
        "agy_gemini_notebook/py.typed",
        "/uv.lock",
    ):
        assert expected in ci_text, f"Missing {expected!r} in ci.yml"

    release_text = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    for expected in (
        "actions/setup-node@v6",
        'cache-dependency-glob: "uv.lock"',
        "uv sync --locked --all-extras",
        "uv run mypy src sidecars/notebook_context_panel/server.py",
        "uv run pytest --cov=agy_gemini_notebook --cov-report=term-missing",
        'python3 -m agy_gemini_notebook._release verify-parity --tag "${GITHUB_REF:-}"',
        "agy_gemini_notebook/py.typed",
        "/uv.lock",
        "github-release:",
        "needs: [build-and-audit, publish-pypi]",
        "contents: write",
        'python3 -m agy_gemini_notebook._release release-notes --tag "${GITHUB_REF_NAME}"',
        "gh release create",
        "gh release edit",
        "gh release upload",
        "dist/*.whl",
        "dist/*.tar.gz",
    ):
        assert expected in release_text, f"Missing {expected!r} in release.yml"


# -----------------------------------------------------------------------------
# 5. Simulated Windows portability checks (ntfs_acl & PID liveness)
# -----------------------------------------------------------------------------


def test_simulated_windows_ntfs_permissions_and_pid_liveness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage_file = tmp_path / "storage_state.json"
    storage_file.write_text('{"cookies": []}', encoding="utf-8")

    monkeypatch.setattr(auth_store.os, "name", "nt")
    # secure_storage_permissions must be a no-op on Windows (never calls os.chmod)
    called_chmod: list[Any] = []
    monkeypatch.setattr(auth_store.os, "chmod", lambda *args: called_chmod.append(args))
    auth_store.secure_storage_permissions(storage_file, base_dir=tmp_path)
    assert called_chmod == []

    perm_report = auth_store.check_storage_permissions(storage_file)
    assert perm_report["exists"] is True
    assert perm_report["file_mode"] == "ntfs_acl"
    assert perm_report["dir_mode"] == "ntfs_acl"
    assert perm_report["posix_permissions_supported"] is False
    assert perm_report["ok"] is True
    assert perm_report["issues"] == []

    # doctor._is_pid_alive must never call os.kill(pid, 0) on Windows
    monkeypatch.setattr(doctor_mod.os, "name", "nt")
    monkeypatch.setattr(
        doctor_mod.os,
        "kill",
        lambda *_args: (_ for _ in ()).throw(AssertionError("os.kill must not be called on Windows")),
    )
    assert doctor_mod._is_pid_alive(os.getpid()) is True
    assert doctor_mod._is_pid_alive(True) is None
    assert doctor_mod._is_pid_alive(0) is None
    assert doctor_mod._is_pid_alive(-1) is None

    class _FakeKernel32:
        def __init__(self, handle: int, exit_code: int, last_error: int = 0) -> None:
            self._handle = handle
            self._exit_code = exit_code
            self._last_error = last_error
            self.closed = False

        def OpenProcess(self, _access: int, _inherit: bool, _pid: int) -> int:
            return self._handle

        def GetLastError(self) -> int:
            return self._last_error

        def GetExitCodeProcess(self, _handle: int, out_ptr: Any) -> int:
            out_ptr._obj.value = self._exit_code
            return 1

        def CloseHandle(self, _handle: int) -> int:
            self.closed = True
            return 1

    class _FakeWinDLL:
        def __init__(self, k32: _FakeKernel32) -> None:
            self.kernel32 = k32

    k32_alive = _FakeKernel32(handle=42, exit_code=259)
    monkeypatch.setattr(doctor_mod.ctypes, "windll", _FakeWinDLL(k32_alive), raising=False)
    monkeypatch.setattr(doctor_mod.ctypes, "get_last_error", lambda: 0, raising=False)
    assert doctor_mod._is_pid_alive(999999) is True
    assert k32_alive.closed is True

    k32_dead = _FakeKernel32(handle=43, exit_code=0)
    monkeypatch.setattr(doctor_mod.ctypes, "windll", _FakeWinDLL(k32_dead), raising=False)
    assert doctor_mod._is_pid_alive(999999) is False
    assert k32_dead.closed is True

    k32_denied = _FakeKernel32(handle=0, exit_code=0, last_error=5)
    monkeypatch.setattr(doctor_mod.ctypes, "windll", _FakeWinDLL(k32_denied), raising=False)
    assert doctor_mod._is_pid_alive(999999) is True
