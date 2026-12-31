"""Release metadata parity verification and changelog note extraction helpers.

Pure standard-library module invoked by CI, release workflows, and regression tests
to keep `src/agy_gemini_notebook/__init__.py` as the single source of package version
truth while checking parity across repository manifests and documentation surfaces.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

_VERSION_RE = re.compile(r'__version__\s*=\s*"([^"]+)"')
_VALID_TAG_VERSION_RE = re.compile(r"^\d+\.\d+(?:\.\d+)?(?:[-+][A-Za-z0-9._-]+)?$")
_SETUP_SH_RE = re.compile(r"Setup Workflow \(v([0-9]+\.[0-9]+\.[0-9]+[^)]*)\)")
_UI_HTML_RE = re.compile(r"Tri-Engine v([0-9]+\.[0-9]+\.[0-9]+[^<]*)")
_README_BADGE_RE = re.compile(
    r"https://img\.shields\.io/badge/version-v([0-9]+\.[0-9]+\.[0-9]+[^-)]*)-blue"
)
_SECTION_BOUNDARY_RE = re.compile(r"^(?:### `v|## |---\s*$)", re.MULTILINE)


def _normalize_tag_version(tag_or_version: str) -> str:
    raw = tag_or_version.strip()
    if raw.startswith("refs/tags/"):
        raw = raw.removeprefix("refs/tags/")
    if raw.startswith("v"):
        raw = raw.removeprefix("v")
    if not raw or not _VALID_TAG_VERSION_RE.fullmatch(raw):
        raise ValueError(f"Invalid version or tag value: {tag_or_version!r}.")
    return raw


def _read_version_from_python_file(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    match = _VERSION_RE.search(text)
    if match is None:
        raise ValueError(f"Could not find __version__ assignment in {path}.")
    return match.group(1).strip()


def read_package_version(repo_root: Path) -> str:
    """Read the canonical package version from `src/agy_gemini_notebook/__init__.py`."""
    return _read_version_from_python_file(repo_root / "src" / "agy_gemini_notebook" / "__init__.py")


def verify_uv_lock_coherence(repo_root: Path, canonical_version: str) -> str | None:
    """Validate `uv.lock` schema and metadata coherence with `pyproject.toml`.

    When `pyproject.toml` uses `dynamic = ["version"]`, `uv` omits `version` on the editable
    root `[[package]]` entry. If `version` is present, return it so callers enforce exact
    parity with `canonical_version`; otherwise return `None`.
    """
    _ = canonical_version
    lock_path = repo_root / "uv.lock"
    if not lock_path.is_file():
        raise ValueError(f"Missing lockfile: {lock_path}.")
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject.get("project")
    if not isinstance(project, dict):
        raise TypeError("Missing [project] table in pyproject.toml.")
    project_name = str(project.get("name") or "")
    expected_requires_python = project.get("requires-python")

    lock_data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    if lock_data.get("requires-python") != expected_requires_python:
        raise ValueError(
            "uv.lock requires-python does not match pyproject.toml "
            f"({lock_data.get('requires-python')!r} != {expected_requires_python!r})."
        )

    packages = lock_data.get("package")
    if not isinstance(packages, list):
        raise TypeError("Invalid uv.lock schema: missing [[package]] array.")

    root_pkg: dict[str, Any] | None = None
    for pkg in packages:
        if not isinstance(pkg, dict):
            continue
        if pkg.get("name") != project_name:
            continue
        if pkg.get("source") in ({"editable": "."}, {"virtual": "."}):
            root_pkg = pkg
            break
    if root_pkg is None:
        raise ValueError(
            f"Could not locate editable/virtual root package {project_name!r} in uv.lock."
        )

    metadata = root_pkg.get("metadata")
    if not isinstance(metadata, dict):
        raise TypeError(f"uv.lock root package entry {project_name!r} lacks [package.metadata].")

    raw_opt_deps = project.get("optional-dependencies")
    expected_extras = sorted(raw_opt_deps.keys()) if isinstance(raw_opt_deps, dict) else []
    locked_extras = sorted(str(item) for item in (metadata.get("provides-extras") or []))
    if locked_extras != expected_extras:
        raise ValueError(
            "uv.lock provides-extras out of sync with pyproject.toml "
            f"({locked_extras} != {expected_extras})."
        )

    locked_req_names = {
        str(item.get("name")).strip().lower()
        for item in (metadata.get("requires-dist") or [])
        if isinstance(item, dict) and item.get("name")
    }
    raw_deps = project.get("dependencies")
    base_deps = raw_deps if isinstance(raw_deps, list) else []
    missing_deps: list[str] = []
    for dep in base_deps:
        dep_name = re.split(r"[<>=!~;\[\s]", str(dep), maxsplit=1)[0].strip().lower()
        if dep_name and dep_name not in locked_req_names:
            missing_deps.append(dep_name)
    if missing_deps:
        raise ValueError(
            f"uv.lock requires-dist out of sync with pyproject.toml (missing: {missing_deps})."
        )

    raw_ver = root_pkg.get("version")
    if raw_ver is not None:
        if not isinstance(raw_ver, str) or not raw_ver.strip():
            raise ValueError(
                f"uv.lock package entry for {project_name!r} has an invalid version value."
            )
        return raw_ver.strip()
    return None


def _read_pyproject_dynamic_target_version(repo_root: Path) -> str:
    pyproject_path = repo_root / "pyproject.toml"
    pyproject = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project = pyproject.get("project")
    if not isinstance(project, dict):
        raise TypeError("Missing [project] table in pyproject.toml.")
    if "version" in project:
        raise ValueError(
            "pyproject.toml must not define a static [project].version when using dynamic Hatch versioning."
        )
    dynamic = project.get("dynamic")
    if not isinstance(dynamic, list) or "version" not in dynamic:
        raise ValueError("pyproject.toml must include 'version' in [project].dynamic.")

    tool: Any = pyproject.get("tool")
    hatch = tool.get("hatch") if isinstance(tool, dict) else None
    hatch_version = hatch.get("version") if isinstance(hatch, dict) else None
    version_path_raw = hatch_version.get("path") if isinstance(hatch_version, dict) else None
    if not isinstance(version_path_raw, str) or not version_path_raw.strip():
        raise ValueError("pyproject.toml must define [tool.hatch.version].path.")

    target_path = (repo_root / version_path_raw).resolve()
    if not target_path.is_file():
        raise ValueError(f"Dynamic version target file does not exist: {target_path}.")
    return _read_version_from_python_file(target_path)


def read_version_surfaces(repo_root: Path) -> dict[str, str]:
    """Read and return versions from every tracked release surface."""
    root = repo_root.resolve()
    plugin_data = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    plugin_version = plugin_data.get("version")
    if not isinstance(plugin_version, str) or not plugin_version.strip():
        raise ValueError("Missing or empty 'version' in plugin.json.")

    setup_text = (root / "scripts" / "setup.sh").read_text(encoding="utf-8")
    setup_match = _SETUP_SH_RE.search(setup_text)
    if setup_match is None:
        raise ValueError("Could not find 'Setup Workflow (vX.Y.Z)' banner in scripts/setup.sh.")

    ui_text = (root / "sidecars" / "notebook_context_panel" / "ui.html").read_text(encoding="utf-8")
    ui_match = _UI_HTML_RE.search(ui_text)
    if ui_match is None:
        raise ValueError(
            "Could not find 'Tri-Engine vX.Y.Z' badge in sidecars/notebook_context_panel/ui.html."
        )

    readme_text = (root / "README.md").read_text(encoding="utf-8")
    readme_match = _README_BADGE_RE.search(readme_text)
    if readme_match is None:
        raise ValueError("Could not find version badge URL in README.md.")

    surfaces: dict[str, str] = {
        "init": read_package_version(root),
        "pyproject_dynamic_target": _read_pyproject_dynamic_target_version(root),
        "plugin_json": plugin_version.strip(),
        "setup_sh": setup_match.group(1).strip(),
        "sidecar_ui_html": ui_match.group(1).strip(),
        "readme_badge": readme_match.group(1).strip(),
    }
    lock_ver = verify_uv_lock_coherence(root, surfaces["init"])
    if lock_ver is not None:
        surfaces["uv_lock"] = lock_ver
    return surfaces


def extract_release_notes(readme_text: str, tag_or_version: str) -> str:
    """Extract the `### `vX.Y.Z`` changelog section from README.md."""
    version = _normalize_tag_version(tag_or_version)
    heading_re = re.compile(rf"^### `v{re.escape(version)}`[^\n]*$", re.MULTILINE)
    heading_match = heading_re.search(readme_text)
    if heading_match is None:
        raise ValueError(f"Could not find changelog heading for v{version} in README.md.")

    start = heading_match.start()
    body_start = heading_match.end()
    boundary_match = _SECTION_BOUNDARY_RE.search(readme_text, pos=body_start)
    end = boundary_match.start() if boundary_match is not None else len(readme_text)
    section = readme_text[start:end].rstrip()
    body = section.partition("\n")[2].strip()
    if not body:
        raise ValueError(f"Changelog section for v{version} in README.md has an empty body.")
    return section


def verify_version_parity(
    repo_root: Path,
    *,
    expected_tag: str | None = None,
) -> dict[str, str]:
    """Verify parity across all release version surfaces, README changelog, and optional git tag."""
    root = repo_root.resolve()
    surfaces = read_version_surfaces(root)
    canonical = surfaces["init"]

    mismatches = {name: val for name, val in surfaces.items() if val != canonical}
    if mismatches:
        details = ", ".join(f"{name}={val!r}" for name, val in sorted(mismatches.items()))
        raise ValueError(
            f"Version mismatch against src/agy_gemini_notebook/__init__.py ({canonical!r}): {details}."
        )

    readme_text = (root / "README.md").read_text(encoding="utf-8")
    extract_release_notes(readme_text, canonical)

    if expected_tag and expected_tag.strip():
        raw_tag = expected_tag.strip()
        if raw_tag.startswith(("refs/tags/v", "v")):
            tag_version = _normalize_tag_version(raw_tag)
            if tag_version != canonical:
                raise ValueError(
                    f"Git tag {raw_tag!r} ({tag_version}) does not match package version {canonical!r}."
                )
        elif not raw_tag.startswith("refs/"):
            tag_version = _normalize_tag_version(raw_tag)
            if tag_version != canonical:
                raise ValueError(
                    f"Tag {raw_tag!r} ({tag_version}) does not match package version {canonical!r}."
                )

    return surfaces


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agy_gemini_notebook._release",
        description="Release version parity checker and README changelog extractor.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_verify = sub.add_parser(
        "verify-parity",
        help="Verify version parity across __init__.py, pyproject.toml, manifests, docs, and uv.lock.",
    )
    p_verify.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory (default: current directory).",
    )
    p_verify.add_argument(
        "--tag",
        default="",
        help="Optional git tag or ref (e.g. v1.10.0 or refs/tags/v1.10.0) to validate.",
    )

    p_notes = sub.add_parser(
        "release-notes",
        help="Extract a version's changelog section from README.md.",
    )
    p_notes.add_argument(
        "--tag",
        required=True,
        help="Tag or version to extract (e.g. v1.10.0).",
    )
    p_notes.add_argument(
        "--readme",
        default="README.md",
        help="Path to README.md (default: README.md).",
    )
    p_notes.add_argument(
        "--output",
        default="",
        help="Optional file path to write extracted release notes.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for release parity checks and changelog extraction."""
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "verify-parity":
            surfaces = verify_version_parity(
                Path(args.repo_root),
                expected_tag=args.tag or None,
            )
            print(f"Verified version parity ({surfaces['init']}): {json.dumps(surfaces, sort_keys=True)}")
            return 0

        if args.command == "release-notes":
            readme_text = Path(args.readme).read_text(encoding="utf-8")
            notes = extract_release_notes(readme_text, args.tag)
            if args.output:
                out_path = Path(args.output)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(notes + "\n", encoding="utf-8")
            else:
                print(notes)
            return 0
    except Exception as exc:  # noqa: BLE001
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
