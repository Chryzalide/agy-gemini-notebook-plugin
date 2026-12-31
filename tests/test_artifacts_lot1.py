"""Unit tests for Lot 1 (v1.2.0): Studio Artifact lifecycle, secure workspace downloads, export, slide revision, and style options."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agy_gemini_notebook.cli import _dispatch, build_parser
from agy_gemini_notebook.config import (
    WorkspaceNotebookBinding,
    clear_adc_token_cache,
    save_workspace_binding,
    validate_workspace_output_path,
)
from agy_gemini_notebook.engines.router import (
    OperationCapability,
    resolve_engine_for_capability,
)
from agy_gemini_notebook.engines.rpc_bridge import NotebookRpcBridge
from agy_gemini_notebook.mcp_server import (
    notebook_artifacts,
    notebook_generate_artifact,
)


@dataclass
class FakeArtifact:
    id: str
    title: str
    kind: str
    status_str: str = "completed"
    url: str | None = "https://notebooklm.google.com/artifact/1"
    report_kind: str | None = None
    duration_seconds: float | None = None
    created_at: datetime | None = None
    last_modified_at: datetime | None = None


@dataclass
class FakeStatus:
    task_id: str
    status: str = "completed"
    url: str | None = "https://notebooklm.google.com/task/1"
    error: str | None = None


def _make_fake_artifacts_client() -> MagicMock:
    client = MagicMock()
    client.artifacts = MagicMock()
    client.artifacts.list = AsyncMock(
        return_value=[
            FakeArtifact(
                id="art-audio-1",
                title="Architecture Deep Dive",
                kind="audio",
                duration_seconds=420.5,
                created_at=datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
            ),
            FakeArtifact(
                id="art-slides-1",
                title="Executive Deck",
                kind="slide_deck",
            ),
        ]
    )
    client.artifacts.download_audio = AsyncMock(side_effect=lambda nid, out, **kw: out)
    client.artifacts.download_video = AsyncMock(side_effect=lambda nid, out, **kw: out)
    client.artifacts.download_report = AsyncMock(side_effect=lambda nid, out, **kw: out)
    client.artifacts.download_slide_deck = AsyncMock(side_effect=lambda nid, out, **kw: out)
    client.artifacts.download_data_table = AsyncMock(side_effect=lambda nid, out, **kw: out)
    client.artifacts.download_infographic = AsyncMock(side_effect=lambda nid, out, **kw: out)
    client.artifacts.download_mind_map = AsyncMock(side_effect=lambda nid, out, **kw: out)
    client.artifacts.download_quiz = AsyncMock(side_effect=lambda nid, out, **kw: out)
    client.artifacts.download_flashcards = AsyncMock(side_effect=lambda nid, out, **kw: out)

    client.artifacts.export_report = AsyncMock(
        return_value={"url": "https://docs.google.com/document/d/doc-1", "docId": "doc-1"}
    )
    client.artifacts.export_data_table = AsyncMock(
        return_value={"url": "https://docs.google.com/spreadsheets/d/sheet-1", "sheetId": "sheet-1"}
    )
    client.artifacts.revise_slide = AsyncMock(
        return_value=FakeStatus(task_id="rev-task-1", status="in_progress")
    )
    client.artifacts.wait_for_completion = AsyncMock(
        return_value=FakeStatus(task_id="rev-task-1", status="completed")
    )
    client.artifacts.delete = AsyncMock(return_value=None)

    client.artifacts.generate_video = AsyncMock(return_value=FakeStatus(task_id="gen-vid-1"))
    client.artifacts.generate_infographic = AsyncMock(return_value=FakeStatus(task_id="gen-inf-1"))
    client.artifacts.generate_slide_deck = AsyncMock(return_value=FakeStatus(task_id="gen-sld-1"))
    client.artifacts.generate_quiz = AsyncMock(return_value=FakeStatus(task_id="gen-qiz-1"))
    client.artifacts.generate_flashcards = AsyncMock(return_value=FakeStatus(task_id="gen-fls-1"))
    return client


@pytest.fixture()
def mock_artifacts_rpc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> MagicMock:
    fake_client = _make_fake_artifacts_client()

    @asynccontextmanager
    async def _fake_open_client(self: NotebookRpcBridge):
        yield fake_client

    monkeypatch.setattr(NotebookRpcBridge, "_open_client", _fake_open_client)
    monkeypatch.setattr(NotebookRpcBridge, "is_available", staticmethod(lambda: True))
    clear_adc_token_cache()
    for env_key in (
        "GCP_PROJECT_NUMBER",
        "GCP_PROJECT_ID",
        "GOOGLE_CLOUD_PROJECT",
        "NOTEBOOK_API_PROJECT_ID",
        "NOTEBOOK_API_ACCESS_TOKEN",
        "NOTEBOOK_STRICT_OFFICIAL_ONLY",
    ):
        monkeypatch.delenv(env_key, raising=False)

    save_workspace_binding(
        WorkspaceNotebookBinding(notebook_id="nb-lot1", title="Lot 1 Notebook"),
        workspace_dir=tmp_path,
    )
    return fake_client


def test_validate_workspace_output_path_containment_and_blocklist(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    # Valid nested relative path creates parent dirs safely inside workspace
    ok = validate_workspace_output_path("docs/artifacts/slides.pdf", workspace_dir=ws)
    assert ok == (ws / "docs" / "artifacts" / "slides.pdf").resolve()
    assert ok.parent.is_dir()

    # Valid absolute path inside workspace
    ok_abs = validate_workspace_output_path(str(ws / "out.mp3"), workspace_dir=ws)
    assert ok_abs == (ws / "out.mp3").resolve()

    # Reject empty/blank, workspace root, and existing directory
    with pytest.raises(ValueError):
        validate_workspace_output_path("   ", workspace_dir=ws)
    with pytest.raises(ValueError):
        validate_workspace_output_path(".", workspace_dir=ws)
    existing_dir = ws / "subdir"
    existing_dir.mkdir()
    with pytest.raises(ValueError):
        validate_workspace_output_path("subdir", workspace_dir=ws)

    # Reject traversal and outside absolute paths
    with pytest.raises(ValueError, match="outside the active workspace"):
        validate_workspace_output_path("../escape.pdf", workspace_dir=ws)
    with pytest.raises(ValueError, match="outside the active workspace"):
        validate_workspace_output_path(str(outside / "secret.pdf"), workspace_dir=ws)

    # Reject symlink inside workspace pointing outside workspace (when symlinks are supported)
    evil_link = ws / "link_out"
    try:
        evil_link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pass
    else:
        with pytest.raises(ValueError, match="outside the active workspace"):
            validate_workspace_output_path("link_out/pwned.txt", workspace_dir=ws)

    # Reject protected files and directories
    for forbidden in (
        ".env",
        ".env.production",
        ".git/config",
        ".agents/notebook.json",
        ".ssh/id_rsa",
        ".notebooklm/storage_state.json",
        "server_info.json",
        "session.cookies.json",
    ):
        with pytest.raises(ValueError, match="protected or sensitive"):
            validate_workspace_output_path(forbidden, workspace_dir=ws)


def test_router_artifact_capabilities_official_first(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    caps = (
        OperationCapability.LIST_ARTIFACTS,
        OperationCapability.DOWNLOAD_ARTIFACT,
        OperationCapability.EXPORT_ARTIFACT,
        OperationCapability.REVISE_ARTIFACT,
        OperationCapability.DELETE_ARTIFACT,
    )
    monkeypatch.setenv("GCP_PROJECT_ID", "my-personal-proj")
    monkeypatch.delenv("NOTEBOOK_STRICT_OFFICIAL_ONLY", raising=False)
    for cap in caps:
        selected, _ = resolve_engine_for_capability(cap, engine="auto", workspace_dir=tmp_path)
        assert selected == "rpc_bridge"
        official_only, _ = resolve_engine_for_capability(cap, engine="official", workspace_dir=tmp_path)
        assert official_only == "official_v1_unsupported"

    monkeypatch.setenv("NOTEBOOK_STRICT_OFFICIAL_ONLY", "1")
    for cap in caps:
        blocked, _ = resolve_engine_for_capability(cap, engine="auto", workspace_dir=tmp_path)
        assert blocked == "strict_official_blocked"


@pytest.mark.asyncio
async def test_notebook_artifacts_list_and_strict_block(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mock_artifacts_rpc: MagicMock,
) -> None:
    res = await notebook_artifacts(action="list", workspace_dir=str(tmp_path))
    assert res["engine"] == "rpc_bridge"
    assert res["count"] == 2
    assert res["artifacts"][0]["artifactId"] == "art-audio-1"
    assert res["artifacts"][0]["durationSeconds"] == 420.5
    mock_artifacts_rpc.artifacts.list.assert_awaited_once_with("nb-lot1")

    filtered = await notebook_artifacts(
        action="list",
        artifact_type="slides",
        workspace_dir=str(tmp_path),
    )
    assert filtered["count"] == 2
    from notebooklm._types.artifacts import ArtifactType

    mock_artifacts_rpc.artifacts.list.assert_awaited_with(
        "nb-lot1",
        artifact_type=ArtifactType.SLIDE_DECK,
    )

    monkeypatch.setenv("NOTEBOOK_STRICT_OFFICIAL_ONLY", "1")
    blocked = await notebook_artifacts(action="list", workspace_dir=str(tmp_path))
    assert blocked["status"] == "official_api_limitation"
    assert blocked["capability"] == "list_artifacts"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("artifact_type", "rel_path", "method_name", "output_format", "expected_kwargs"),
    [
        ("audio", "out/podcast.mp3", "download_audio", None, {"artifact_id": "art-1"}),
        ("video", "out/explainer.mp4", "download_video", None, {"artifact_id": "art-1"}),
        ("report", "out/brief.md", "download_report", None, {"artifact_id": "art-1"}),
        (
            "slide_deck",
            "out/deck.pptx",
            "download_slide_deck",
            "pptx",
            {"artifact_id": "art-1", "output_format": "pptx"},
        ),
        ("data_table", "out/table.csv", "download_data_table", None, {"artifact_id": "art-1"}),
        ("infographic", "out/info.png", "download_infographic", None, {"artifact_id": "art-1"}),
        ("mind_map", "out/map.json", "download_mind_map", None, {"artifact_id": "art-1"}),
        (
            "quiz",
            "out/quiz.md",
            "download_quiz",
            "markdown",
            {"artifact_id": "art-1", "output_format": "markdown"},
        ),
        (
            "flashcards",
            "out/cards.html",
            "download_flashcards",
            "html",
            {"artifact_id": "art-1", "output_format": "html"},
        ),
    ],
)
async def test_notebook_artifacts_download_all_types(
    tmp_path: Path,
    mock_artifacts_rpc: MagicMock,
    artifact_type: str,
    rel_path: str,
    method_name: str,
    output_format: str | None,
    expected_kwargs: dict[str, Any],
) -> None:
    res = await notebook_artifacts(
        action="download",
        artifact_type=artifact_type,
        artifact_id="art-1",
        output_path=rel_path,
        output_format=output_format,
        workspace_dir=str(tmp_path),
    )
    expected_dest = str((tmp_path / rel_path).resolve())
    assert res["status"] == "downloaded"
    assert res["outputPath"] == expected_dest
    getattr(mock_artifacts_rpc.artifacts, method_name).assert_awaited_once_with(
        "nb-lot1",
        expected_dest,
        **expected_kwargs,
    )


@pytest.mark.asyncio
async def test_notebook_artifacts_download_blocks_traversal(
    tmp_path: Path,
    mock_artifacts_rpc: MagicMock,
) -> None:
    with pytest.raises(ValueError, match="outside the active workspace"):
        await notebook_artifacts(
            action="download",
            artifact_type="report",
            output_path="../outside.md",
            workspace_dir=str(tmp_path),
        )
    mock_artifacts_rpc.artifacts.download_report.assert_not_awaited()


@pytest.mark.asyncio
async def test_notebook_artifacts_export_revise_and_delete_confirm(
    tmp_path: Path,
    mock_artifacts_rpc: MagicMock,
) -> None:
    # Export to Google Docs and Google Sheets
    doc_res = await notebook_artifacts(
        action="export",
        artifact_id="art-rep-1",
        export_type="docs",
        title="Architecture Brief",
        workspace_dir=str(tmp_path),
    )
    assert doc_res["status"] == "exported"
    assert doc_res["exportType"] == "docs"
    mock_artifacts_rpc.artifacts.export_report.assert_awaited_once_with(
        "nb-lot1",
        "art-rep-1",
        title="Architecture Brief",
    )

    sheet_res = await notebook_artifacts(
        action="export",
        artifact_id="art-tbl-1",
        export_type="sheets",
        title="Benchmark Matrix",
        workspace_dir=str(tmp_path),
    )
    assert sheet_res["status"] == "exported"
    assert sheet_res["exportType"] == "sheets"
    mock_artifacts_rpc.artifacts.export_data_table.assert_awaited_once_with(
        "nb-lot1",
        "art-tbl-1",
        title="Benchmark Matrix",
    )

    with pytest.raises(ValueError, match="Unsupported export_type"):
        await notebook_artifacts(
            action="export",
            artifact_id="art-tbl-1",
            export_type="pdf",
            workspace_dir=str(tmp_path),
        )

    # Revise slide (wait=False and wait=True)
    rev_nowait = await notebook_artifacts(
        action="revise_slide",
        artifact_id="art-slides-1",
        slide_index=0,
        prompt="Use a dark gradient background",
        wait=False,
        workspace_dir=str(tmp_path),
    )
    assert rev_nowait["taskId"] == "rev-task-1"
    assert rev_nowait["status"] == "in_progress"
    mock_artifacts_rpc.artifacts.wait_for_completion.assert_not_awaited()

    rev_wait = await notebook_artifacts(
        action="revise_slide",
        artifact_id="art-slides-1",
        slide_index=2,
        prompt="Add latency chart",
        wait=True,
        workspace_dir=str(tmp_path),
    )
    assert rev_wait["status"] == "completed"
    assert rev_wait["slideIndex"] == 2
    mock_artifacts_rpc.artifacts.wait_for_completion.assert_awaited_once_with(
        "nb-lot1",
        "rev-task-1",
        timeout=300.0,
    )

    with pytest.raises(ValueError, match="non-negative integer"):
        await notebook_artifacts(
            action="revise_slide",
            artifact_id="art-slides-1",
            slide_index=-1,
            prompt="Fix title",
            workspace_dir=str(tmp_path),
        )

    # Delete guardrail: confirm=False blocks deletion
    unconfirmed = await notebook_artifacts(
        action="delete",
        artifact_id="art-slides-1",
        workspace_dir=str(tmp_path),
    )
    assert unconfirmed["status"] == "confirmation_required"
    mock_artifacts_rpc.artifacts.delete.assert_not_awaited()

    # Delete with confirm=True deletes
    confirmed = await notebook_artifacts(
        action="delete",
        artifact_id="art-slides-1",
        confirm=True,
        workspace_dir=str(tmp_path),
    )
    assert confirmed["status"] == "deleted"
    assert confirmed["deletedArtifactId"] == "art-slides-1"
    mock_artifacts_rpc.artifacts.delete.assert_awaited_once_with("nb-lot1", "art-slides-1")


@pytest.mark.asyncio
async def test_generate_artifact_with_style_options(
    tmp_path: Path,
    mock_artifacts_rpc: MagicMock,
) -> None:
    from notebooklm._types.enums import (
        InfographicDetail,
        InfographicOrientation,
        InfographicStyle,
        QuizDifficulty,
        QuizQuantity,
        SlideDeckFormat,
        SlideDeckLength,
        VideoFormat,
        VideoStyle,
    )

    await notebook_generate_artifact(
        artifact_type="video",
        instructions="Explain the Tri-Engine router",
        options={
            "video_format": "explainer",
            "video_style": "whiteboard",
            "style_prompt": "clean technical blueprint",
        },
        workspace_dir=str(tmp_path),
    )
    mock_artifacts_rpc.artifacts.generate_video.assert_awaited_once_with(
        "nb-lot1",
        source_ids=None,
        language="en",
        instructions="Explain the Tri-Engine router",
        video_format=VideoFormat.EXPLAINER,
        video_style=VideoStyle.WHITEBOARD,
        style_prompt="clean technical blueprint",
    )

    await notebook_generate_artifact(
        artifact_type="infographic",
        options={
            "orientation": "landscape",
            "detail_level": "detailed",
            "style": "scientific",
        },
        workspace_dir=str(tmp_path),
    )
    mock_artifacts_rpc.artifacts.generate_infographic.assert_awaited_once_with(
        "nb-lot1",
        source_ids=None,
        language="en",
        instructions=None,
        orientation=InfographicOrientation.LANDSCAPE,
        detail_level=InfographicDetail.DETAILED,
        style=InfographicStyle.SCIENTIFIC,
    )

    await notebook_generate_artifact(
        artifact_type="slide_deck",
        options={"slide_format": "presenter_slides", "slide_length": "short"},
        workspace_dir=str(tmp_path),
    )
    mock_artifacts_rpc.artifacts.generate_slide_deck.assert_awaited_once_with(
        "nb-lot1",
        source_ids=None,
        language="en",
        instructions=None,
        slide_format=SlideDeckFormat.PRESENTER_SLIDES,
        slide_length=SlideDeckLength.SHORT,
    )

    await notebook_generate_artifact(
        artifact_type="quiz",
        options={"quantity": "more", "difficulty": "hard"},
        workspace_dir=str(tmp_path),
    )
    mock_artifacts_rpc.artifacts.generate_quiz.assert_awaited_once_with(
        "nb-lot1",
        source_ids=None,
        instructions=None,
        quantity=QuizQuantity.MORE,
        difficulty=QuizDifficulty.HARD,
    )

    with pytest.raises(ValueError, match="Invalid `video_style`"):
        await notebook_generate_artifact(
            artifact_type="video",
            options={"video_style": "nonexistent_style"},
            workspace_dir=str(tmp_path),
        )


@pytest.mark.asyncio
async def test_cli_artifacts_and_generate_options_dispatch(
    tmp_path: Path,
    mock_artifacts_rpc: MagicMock,
) -> None:
    parser = build_parser()

    args_list = parser.parse_args(["-w", str(tmp_path), "artifacts", "list", "--type", "audio"])
    out_list = await _dispatch(args_list)
    assert out_list["count"] == 2

    args_dl = parser.parse_args(
        [
            "-w",
            str(tmp_path),
            "artifacts",
            "download",
            "slide_deck",
            "docs/deck.pdf",
            "--artifact-id",
            "art-slides-1",
            "--format",
            "pdf",
        ]
    )
    out_dl = await _dispatch(args_dl)
    assert out_dl["status"] == "downloaded"

    args_exp = parser.parse_args(
        [
            "-w",
            str(tmp_path),
            "artifacts",
            "export",
            "art-tbl-1",
            "--export-type",
            "sheets",
            "-t",
            "Metrics",
        ]
    )
    out_exp = await _dispatch(args_exp)
    assert out_exp["exportType"] == "sheets"

    args_rev = parser.parse_args(
        [
            "-w",
            str(tmp_path),
            "artifacts",
            "revise-slide",
            "art-slides-1",
            "--slide-index",
            "1",
            "--prompt",
            "Simplify diagram",
        ]
    )
    out_rev = await _dispatch(args_rev)
    assert out_rev["slideIndex"] == 1

    args_del_no = parser.parse_args(
        ["-w", str(tmp_path), "artifacts", "delete", "art-slides-1"]
    )
    out_del_no = await _dispatch(args_del_no)
    assert out_del_no["status"] == "confirmation_required"

    args_del_yes = parser.parse_args(
        ["-w", str(tmp_path), "artifacts", "delete", "art-slides-1", "--confirm"]
    )
    out_del_yes = await _dispatch(args_del_yes)
    assert out_del_yes["status"] == "deleted"

    args_gen = parser.parse_args(
        [
            "-w",
            str(tmp_path),
            "generate",
            "video",
            "--options",
            '{"video_style": "anime"}',
        ]
    )
    out_gen = await _dispatch(args_gen)
    assert out_gen["artifactType"] == "video"
