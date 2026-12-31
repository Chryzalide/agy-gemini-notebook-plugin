"""Regression tests for Lot 9 (v1.9.0): MCP ToolAnnotations, progress notifications, output size limits & Enterprise interactSources (v1alpha)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from mcp import Client

import agy_gemini_notebook.engines.gcp_enterprise_rest as gcp_mod
import agy_gemini_notebook.mcp_server as mcp_mod
from agy_gemini_notebook.cli import _dispatch, build_parser
from agy_gemini_notebook.config import (
    NotebookNotFoundError,
    PluginConfig,
    WorkspaceNotebookBinding,
    save_workspace_binding,
)
from agy_gemini_notebook.engines.gcp_enterprise_rest import GcpNotebookEnterpriseClient
from agy_gemini_notebook.engines.rpc_bridge import NotebookRpcBridge
from agy_gemini_notebook.mcp_server import (
    DEFAULT_CHAT_MAX_CHARS,
    DEFAULT_RESEARCH_REPORT_MAX_CHARS,
    DEFAULT_SEARCH_SOURCES_MAX_CHARS,
    DEFAULT_SOURCE_TEXT_MAX_CHARS,
    _emit_progress,
    notebook_artifacts,
    notebook_attach,
    notebook_chat,
    notebook_create_audio,
    notebook_generate_artifact,
    notebook_get_source_text,
    notebook_query,
    notebook_research,
    notebook_research_status,
    notebook_search_sources,
    notebook_sync_drive,
    notebook_sync_files,
)

EXPECTED_TOOL_ANNOTATIONS: dict[str, tuple[bool, bool, bool, bool]] = {
    # (readOnlyHint, destructiveHint, idempotentHint, openWorldHint)
    "notebook_status": (True, False, True, False),
    "notebook_login": (False, False, False, True),
    "notebook_attach": (False, False, True, False),
    "notebook_invoke": (False, False, False, True),
    "notebook_list": (True, False, True, True),
    "notebook_get": (True, False, True, True),
    "notebook_create": (False, False, False, True),
    "notebook_delete": (False, True, False, True),
    "notebook_rename": (False, False, True, True),
    "notebook_share": (False, True, True, True),
    "notebook_sync_files": (False, False, True, True),
    "notebook_add_source": (False, False, False, True),
    "notebook_delete_sources": (False, True, False, True),
    "notebook_search_sources": (True, False, True, True),
    "notebook_get_source_text": (True, False, True, True),
    "notebook_query": (False, False, False, True),
    "notebook_research": (False, False, False, True),
    "notebook_research_status": (False, False, False, True),
    "notebook_create_audio": (False, False, False, True),
    "notebook_generate_artifact": (False, False, False, True),
    "notebook_artifacts": (False, True, False, True),
    "notebook_notes": (False, True, False, True),
    "notebook_chat": (False, True, False, True),
    "notebook_sync_drive": (False, False, True, True),
}


@dataclass
class _FakeSource:
    id: str
    title: str
    kind: Any = field(default_factory=lambda: SimpleNamespace(value="google_docs"))
    status: Any = field(default_factory=lambda: SimpleNamespace(name="READY"))
    url: str | None = None
    drive_document_id: str | None = "drv-1"
    word_count: int = 120
    created_at: str | None = None


@dataclass
class _FakeResearchSource:
    title: str
    url: str
    research_task_id: str = "rep-1"
    report_markdown: str = ""
    hint: str = ""
    result_type: Any = field(default_factory=lambda: SimpleNamespace(name="WEB"))


@dataclass
class _FakeResearchTask:
    task_id: str
    query: str
    summary: str = ""
    report: str = ""
    status: Any = field(default_factory=lambda: SimpleNamespace(name="COMPLETED"))
    sources: tuple[_FakeResearchSource, ...] = ()


@dataclass
class _FakeGenerationStatus:
    task_id: str
    status: Any = field(default_factory=lambda: SimpleNamespace(name="COMPLETED"))
    url: str | None = "https://example.com/artifact"
    error: str | None = None


def _build_fake_rpc_client() -> MagicMock:
    client = MagicMock()
    client.sources.add_file = AsyncMock(
        side_effect=lambda nid, path, **kw: _FakeSource(
            id=f"src-{Path(path).stem}",
            title=Path(path).name,
            kind=SimpleNamespace(value="markdown"),
            drive_document_id=None,
        )
    )
    client.sources.list = AsyncMock(
        return_value=[
            _FakeSource(id="drv-src-1", title="Spec Doc", drive_document_id="doc-1"),
            _FakeSource(id="drv-src-2", title="Roadmap Sheet", drive_document_id="doc-2"),
        ]
    )
    client.sources.check_freshness = AsyncMock(side_effect=[False, True])
    client.sources.refresh = AsyncMock(return_value=True)
    client.sources.search = AsyncMock(return_value=[])
    client.sources.get_fulltext = AsyncMock()
    client.sources.get_guide = AsyncMock()

    client.research.start = AsyncMock(
        return_value=SimpleNamespace(task_id="sess-1", report_id="rep-poll-1")
    )
    client.research.discover = AsyncMock(
        return_value=_FakeResearchTask(
            task_id="disc-1",
            query="topic",
            summary="Discovery summary",
            report="Discovery report",
            sources=(_FakeResearchSource(title="S1", url="https://example.com/1"),),
        )
    )
    client.research.wait_for_completion = AsyncMock(
        return_value=_FakeResearchTask(
            task_id="rep-poll-1",
            query="topic",
            summary="Deep summary",
            report="# Deep Report",
            sources=(_FakeResearchSource(title="S1", url="https://example.com/1"),),
        )
    )
    client.research.poll = AsyncMock(
        return_value=_FakeResearchTask(
            task_id="rep-poll-1",
            query="topic",
            summary="Polled summary",
            report="# Polled Report",
            sources=(_FakeResearchSource(title="S1", url="https://example.com/1"),),
        )
    )
    client.research.import_sources_with_verification = AsyncMock(
        return_value=[{"id": "imp-1", "title": "S1"}]
    )

    client.artifacts.generate_audio = AsyncMock(
        return_value=_FakeGenerationStatus(task_id="aud-task-1")
    )
    client.artifacts.generate_report = AsyncMock(
        return_value=_FakeGenerationStatus(task_id="rep-art-1")
    )
    client.artifacts.wait_for_completion = AsyncMock(
        return_value=_FakeGenerationStatus(task_id="done-1")
    )
    client.artifacts.download_report = AsyncMock(
        side_effect=lambda nid, dest, artifact_id=None: dest
    )
    client.artifacts.revise_slide = AsyncMock(
        return_value=_FakeGenerationStatus(task_id="slide-rev-1")
    )

    client.chat.get_conversation_id = AsyncMock(return_value="conv-1")
    client.chat.get_history = AsyncMock(return_value=[])
    client.notebooks.get = AsyncMock(return_value=SimpleNamespace(id="nb-lot9", title="Lot 9 NB"))
    return client


@pytest.fixture()
def fake_rpc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> MagicMock:
    client = _build_fake_rpc_client()

    @asynccontextmanager
    async def _open_client(self: NotebookRpcBridge):
        yield client

    monkeypatch.setattr(NotebookRpcBridge, "_open_client", _open_client)
    monkeypatch.setattr(NotebookRpcBridge, "is_available", staticmethod(lambda: True))
    monkeypatch.setattr(NotebookRpcBridge, "has_saved_session", lambda self: True)
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    monkeypatch.delenv("GCP_PROJECT_NUMBER", raising=False)
    monkeypatch.delenv("GCP_ENGINE_ID", raising=False)
    monkeypatch.delenv("GCP_ENABLE_INTERACT_SOURCES", raising=False)
    monkeypatch.delenv("NOTEBOOK_STRICT_OFFICIAL_ONLY", raising=False)
    save_workspace_binding(
        WorkspaceNotebookBinding(notebook_id="nb-lot9", title="Lot 9 NB"),
        workspace_dir=str(tmp_path),
    )
    return client


def _assert_strictly_increasing_progress(
    events: list[tuple[float, float | None, str | None]],
) -> None:
    assert len(events) >= 2, f"Expected >=2 progress events, got {events}"
    prev = -1.0
    for progress, total, message in events:
        assert progress > prev, f"Progress not strictly increasing: {events}"
        if total is not None:
            assert progress <= total, f"Progress exceeds total: {events}"
        assert isinstance(message, str) and message.strip(), f"Missing message in {events}"
        prev = progress


# -----------------------------------------------------------------------------
# 1. MCP ToolAnnotations across all 24 tools
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_all_24_mcp_tools_expose_expected_annotations_and_hide_ctx() -> None:
    async with Client(mcp_mod.mcp) as client:
        tools_result = await client.list_tools()

    tools = tools_result.tools
    assert len(tools) == 24
    actual_names = {t.name for t in tools}
    assert actual_names == set(EXPECTED_TOOL_ANNOTATIONS.keys())

    for tool in tools:
        schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", {})
        assert "ctx" not in schema.get("properties", {}), f"ctx leaked in {tool.name}"
        assert tool.annotations is not None, f"Missing annotations on {tool.name}"
        dumped = tool.annotations.model_dump(by_alias=True)
        assert isinstance(dumped.get("title"), str) and dumped["title"].strip()
        expected = EXPECTED_TOOL_ANNOTATIONS[tool.name]
        actual = (
            bool(dumped["readOnlyHint"]),
            bool(dumped["destructiveHint"]),
            bool(dumped["idempotentHint"]),
            bool(dumped["openWorldHint"]),
        )
        assert actual == expected, f"Annotation mismatch for {tool.name}: {actual} != {expected}"


# -----------------------------------------------------------------------------
# 2. MCP progress notifications & direct Python / CLI compatibility
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_progress_notifications_across_long_running_tools(
    tmp_path: Path,
    fake_rpc: MagicMock,
) -> None:
    file_a = tmp_path / "alpha.md"
    file_b = tmp_path / "beta.md"
    file_a.write_text("# Alpha\n", encoding="utf-8")
    file_b.write_text("# Beta\n", encoding="utf-8")

    # Seed alpha.md in ledger so sync exercises both skipped and uploaded progress events.
    await notebook_sync_files(file_paths=[str(file_a)], workspace_dir=str(tmp_path))

    async with Client(mcp_mod.mcp) as client:
        def _recorder() -> tuple[list[tuple[float, float | None, str | None]], Any]:
            events: list[tuple[float, float | None, str | None]] = []

            async def _on_progress(
                progress: float,
                total: float | None,
                message: str | None,
            ) -> None:
                events.append((progress, total, message))

            return events, _on_progress

        # 1. notebook_sync_files (skipped + uploaded)
        ev_sync, cb_sync = _recorder()
        r_sync = await client.call_tool(
            "notebook_sync_files",
            {"file_paths": [str(file_a), str(file_b)], "workspace_dir": str(tmp_path)},
            progress_callback=cb_sync,
        )
        assert not r_sync.is_error
        _assert_strictly_increasing_progress(ev_sync)
        assert ev_sync[-1][0] == 2.0 and ev_sync[-1][1] == 2.0
        assert any("Skipped" in (m or "") for _, _, m in ev_sync)
        assert any("Uploaded" in (m or "") for _, _, m in ev_sync)

        # 2. notebook_sync_drive (multiple sources + 0-source edge case)
        ev_drv, cb_drv = _recorder()
        r_drv = await client.call_tool(
            "notebook_sync_drive",
            {"apply": True, "workspace_dir": str(tmp_path)},
            progress_callback=cb_drv,
        )
        assert not r_drv.is_error
        _assert_strictly_increasing_progress(ev_drv)
        assert ev_drv[-1][0] == 2.0 and ev_drv[-1][1] == 2.0

        fake_rpc.sources.list = AsyncMock(return_value=[])
        ev_drv0, cb_drv0 = _recorder()
        r_drv0 = await client.call_tool(
            "notebook_sync_drive",
            {"apply": False, "workspace_dir": str(tmp_path)},
            progress_callback=cb_drv0,
        )
        assert not r_drv0.is_error
        _assert_strictly_increasing_progress(ev_drv0)
        assert ev_drv0[-1][0] == 1.0 and ev_drv0[-1][1] == 1.0

        # 3. notebook_research (deep, wait=True, import_sources=True)
        ev_res, cb_res = _recorder()
        r_res = await client.call_tool(
            "notebook_research",
            {
                "query": "MCP progress",
                "mode": "deep",
                "wait": True,
                "import_sources": True,
                "workspace_dir": str(tmp_path),
            },
            progress_callback=cb_res,
        )
        assert not r_res.is_error
        _assert_strictly_increasing_progress(ev_res)
        assert ev_res[-1][0] == 100.0

        # 4. notebook_research_status (wait=True, import_sources=True)
        ev_rstat, cb_rstat = _recorder()
        r_rstat = await client.call_tool(
            "notebook_research_status",
            {
                "task_id": "rep-poll-1",
                "wait": True,
                "import_sources": True,
                "workspace_dir": str(tmp_path),
            },
            progress_callback=cb_rstat,
        )
        assert not r_rstat.is_error
        _assert_strictly_increasing_progress(ev_rstat)
        assert ev_rstat[-1][0] == 100.0

        # 5. notebook_generate_artifact (report, wait=True)
        ev_gen, cb_gen = _recorder()
        r_gen = await client.call_tool(
            "notebook_generate_artifact",
            {"artifact_type": "report", "wait": True, "workspace_dir": str(tmp_path)},
            progress_callback=cb_gen,
        )
        assert not r_gen.is_error
        _assert_strictly_increasing_progress(ev_gen)
        assert ev_gen[-1][0] == 100.0

        # 6. notebook_create_audio (wait=True)
        ev_aud, cb_aud = _recorder()
        r_aud = await client.call_tool(
            "notebook_create_audio",
            {"episode_focus": "Summary", "wait": True, "workspace_dir": str(tmp_path)},
            progress_callback=cb_aud,
        )
        assert not r_aud.is_error
        _assert_strictly_increasing_progress(ev_aud)
        assert ev_aud[-1][0] == 100.0

        # 7. notebook_artifacts (action="download")
        ev_dl, cb_dl = _recorder()
        r_dl = await client.call_tool(
            "notebook_artifacts",
            {
                "action": "download",
                "artifact_type": "report",
                "output_path": "docs/out-report.md",
                "workspace_dir": str(tmp_path),
            },
            progress_callback=cb_dl,
        )
        assert not r_dl.is_error
        _assert_strictly_increasing_progress(ev_dl)
        assert ev_dl[-1][0] == 100.0


@pytest.mark.asyncio
async def test_direct_python_and_cli_calls_and_emit_progress_compatibility(
    tmp_path: Path,
    fake_rpc: MagicMock,
) -> None:
    doc = tmp_path / "notes.md"
    doc.write_text("# Direct call\n", encoding="utf-8")

    assert (await notebook_sync_files([str(doc)], workspace_dir=str(tmp_path)))["uploaded_count"] == 1
    assert (await notebook_sync_drive(apply=True, workspace_dir=str(tmp_path)))["checkedCount"] == 2
    assert (await notebook_research("topic", mode="deep", wait=True, workspace_dir=str(tmp_path)))["status"] == "completed"
    assert (await notebook_research_status(task_id="rep-poll-1", wait=True, workspace_dir=str(tmp_path)))["status"] == "completed"
    assert (await notebook_generate_artifact("report", wait=True, workspace_dir=str(tmp_path)))["status"] == "completed"
    assert (await notebook_create_audio(wait=True, workspace_dir=str(tmp_path)))["status"] == "completed"
    assert (
        await notebook_artifacts(
            action="download",
            artifact_type="report",
            output_path="docs/direct.md",
            workspace_dir=str(tmp_path),
        )
    )["status"] == "downloaded"

    # CLI dispatch without Context
    fake_rpc.sources.check_freshness = AsyncMock(side_effect=[False, True])
    parser = build_parser()
    args = parser.parse_args(["-w", str(tmp_path), "sync-drive", "--apply"])
    cli_res = await _dispatch(args)
    assert cli_res["status"] == "synced"

    # 2-arg report_progress context compatibility
    two_arg_events: list[tuple[float, float | None]] = []

    class _TwoArgCtx:
        async def report_progress(self, progress: float, total: float | None = None) -> None:
            two_arg_events.append((progress, total))

    await _emit_progress(_TwoArgCtx(), 25.0, 100.0, "ignored message")  # type: ignore[arg-type]
    assert two_arg_events == [(25.0, 100.0)]

    # Raising report_progress must never crash tool execution
    class _BrokenCtx:
        async def report_progress(
            self,
            progress: float,
            total: float | None = None,
            message: str | None = None,
        ) -> None:
            raise RuntimeError("transport closed")

    await _emit_progress(_BrokenCtx(), 50.0, 100.0, "boom")  # type: ignore[arg-type]


# -----------------------------------------------------------------------------
# 3. Safe output size limits & untruncated workspace disk exports
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_source_text_default_limit_pagination_and_validation(
    tmp_path: Path,
    fake_rpc: MagicMock,
) -> None:
    full_text = "".join(f"[{i:05d}]abcdefghij\n" for i in range(4_000))  # 72,000 chars
    fake_rpc.sources.get_fulltext = AsyncMock(
        return_value=SimpleNamespace(
            title="Large Spec",
            url="https://example.com/spec",
            content=full_text,
            char_count=len(full_text),
        )
    )

    default_res = await notebook_get_source_text("src-1", workspace_dir=str(tmp_path))
    assert default_res["truncated"] is True
    assert default_res["total_chars"] == len(full_text)
    assert default_res["returned_chars"] == DEFAULT_SOURCE_TEXT_MAX_CHARS
    assert default_res["offset"] == 0
    assert default_res["next_offset"] == DEFAULT_SOURCE_TEXT_MAX_CHARS
    assert f"offset={DEFAULT_SOURCE_TEXT_MAX_CHARS}" in default_res["truncation_notice"]

    # Reassemble byte-for-byte with custom max_chars and offset pagination
    chunks: list[str] = []
    offset = 0
    while True:
        page = await notebook_get_source_text(
            "src-1",
            max_chars=15_000,
            offset=offset,
            workspace_dir=str(tmp_path),
        )
        chunks.append(page["content"])
        if not page["truncated"]:
            assert "next_offset" not in page
            assert "truncation_notice" not in page
            break
        offset = page["next_offset"]
    assert "".join(chunks) == full_text

    # Invalid parameters rejected before RPC
    for bad in (0, -5, True):
        with pytest.raises(ValueError, match="max_chars"):
            await notebook_get_source_text("src-1", max_chars=bad, workspace_dir=str(tmp_path))  # type: ignore[arg-type]
    for bad_offset in (-1, True):
        with pytest.raises(ValueError, match="offset"):
            await notebook_get_source_text("src-1", offset=bad_offset, workspace_dir=str(tmp_path))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_search_sources_default_and_custom_max_chars(
    tmp_path: Path,
    fake_rpc: MagicMock,
) -> None:
    fake_rpc.sources.search = AsyncMock(
        return_value=[
            SimpleNamespace(source_id="s1", text="A" * 20_000, rank=1, start=0, end=20_000),
            SimpleNamespace(source_id="s2", text="B" * 20_000, rank=2, start=0, end=20_000),
        ]
    )

    default_res = await notebook_search_sources("query", workspace_dir=str(tmp_path))
    assert default_res["truncated"] is True
    assert default_res["total_chars"] == 40_000
    assert default_res["returned_chars"] == DEFAULT_SEARCH_SOURCES_MAX_CHARS
    assert default_res["total_matches"] == 2
    assert default_res["count"] == 2
    assert default_res["matches"][1]["match_truncated"] is True
    assert "truncation_notice" in default_res

    # Single oversized chunk capped cleanly
    fake_rpc.sources.search = AsyncMock(
        return_value=[
            SimpleNamespace(source_id="s1", text="Z" * 1_000, rank=1, start=0, end=1_000),
        ]
    )
    single_res = await notebook_search_sources("query", max_chars=120, workspace_dir=str(tmp_path))
    assert single_res["truncated"] is True
    assert single_res["returned_chars"] == 120
    assert len(single_res["matches"][0]["text"]) == 120
    assert single_res["matches"][0]["match_truncated"] is True


@pytest.mark.asyncio
async def test_chat_history_and_export_limits_never_truncate_disk_file(
    tmp_path: Path,
    fake_rpc: MagicMock,
) -> None:
    big_pairs = [
        (f"Question {i}: " + ("Q" * 400), f"Answer {i}: " + ("A" * 19_600))
        for i in range(4)
    ]  # ~80,000+ chars
    fake_rpc.chat.get_history = AsyncMock(return_value=big_pairs)

    # 1. History default cap
    hist_default = await notebook_chat(action="history", workspace_dir=str(tmp_path))
    assert hist_default["truncated"] is True
    assert hist_default["returned_chars"] == DEFAULT_CHAT_MAX_CHARS
    assert hist_default["total_turns"] == 4
    assert hist_default["returned_turns"] < 4
    assert "truncation_notice" in hist_default

    # 2. History single huge turn cap
    hist_small = await notebook_chat(action="history", max_chars=250, workspace_dir=str(tmp_path))
    assert hist_small["truncated"] is True
    assert hist_small["returned_chars"] == 250
    assert hist_small["turns"][0]["turn_truncated"] is True

    # 3. Export inline (no output_path) is truncated
    exp_inline = await notebook_chat(action="export", max_chars=300, workspace_dir=str(tmp_path))
    assert exp_inline["truncated"] is True
    assert exp_inline["returned_chars"] == 300
    assert exp_inline["total_chars"] > 60_000
    assert len(exp_inline["markdown"]) == 300
    assert "output_path" in exp_inline["truncation_notice"]

    # 4. Export to workspace file: disk file MUST be 100% untruncated while inline preview is capped
    exp_file = await notebook_chat(
        action="export",
        output_path="docs/chats/full.md",
        max_chars=250,
        workspace_dir=str(tmp_path),
    )
    assert exp_file["status"] == "exported"
    assert exp_file["truncated"] is True
    assert exp_file["returned_chars"] == 250
    assert len(exp_file["markdown"]) == 250
    assert exp_file["file_truncated"] is False
    disk_path = Path(exp_file["outputPath"])
    disk_text = disk_path.read_text(encoding="utf-8")
    assert len(disk_text) == exp_file["saved_chars"] == exp_file["total_chars"]
    assert len(disk_text) > 60_000
    assert "Question 3:" in disk_text
    assert str(disk_path) in exp_file["truncation_notice"]


@pytest.mark.asyncio
async def test_research_and_research_status_limits_and_cli_max_chars(
    tmp_path: Path,
    fake_rpc: MagicMock,
) -> None:
    long_summary = "S" * 10_000
    long_report = "R" * 45_000
    long_src_md = "M" * 10_000
    big_task = _FakeResearchTask(
        task_id="rep-big",
        query="deep",
        summary=long_summary,
        report=long_report,
        sources=(
            _FakeResearchSource(
                title="Long source",
                url="https://example.com/long",
                report_markdown=long_src_md,
            ),
        ),
    )
    fake_rpc.research.wait_for_completion = AsyncMock(return_value=big_task)
    fake_rpc.research.poll = AsyncMock(return_value=big_task)

    res = await notebook_research(
        "deep",
        mode="deep",
        wait=True,
        import_sources=False,
        workspace_dir=str(tmp_path),
    )
    assert res["truncated"] is True
    assert res["total_chars"] == 65_000
    assert res["returned_chars"] == DEFAULT_RESEARCH_REPORT_MAX_CHARS
    assert len(res["summary"]) == 10_000
    assert len(res["report"]) == 40_000
    assert res["sources"][0]["report_markdown"] == ""
    assert "truncation_notice" in res

    rstat = await notebook_research_status(
        task_id="rep-big",
        max_chars=12_000,
        workspace_dir=str(tmp_path),
    )
    assert rstat["truncated"] is True
    assert rstat["returned_chars"] == 12_000
    assert len(rstat["summary"]) == 10_000
    assert len(rstat["report"]) == 2_000

    # CLI --max-chars forwarding
    parser = build_parser()
    for argv in (
        ["-w", str(tmp_path), "research", "deep", "--max-chars", "500"],
        ["-w", str(tmp_path), "research-status", "--task-id", "rep-big", "--max-chars", "500"],
    ):
        cli_out = await _dispatch(parser.parse_args(argv))
        assert cli_out["truncated"] is True
        assert cli_out["returned_chars"] == 500

    fake_rpc.sources.search = AsyncMock(
        return_value=[SimpleNamespace(source_id="s1", text="X" * 1000, rank=1, start=0, end=1000)]
    )
    cli_search = await _dispatch(
        parser.parse_args(["-w", str(tmp_path), "search", "X", "--max-chars", "200"])
    )
    assert cli_search["truncated"] is True
    assert cli_search["returned_chars"] == 200

    fake_rpc.chat.get_history = AsyncMock(return_value=[("Q" * 400, "A" * 400)])
    cli_hist = await _dispatch(
        parser.parse_args(["-w", str(tmp_path), "chat", "history", "--max-chars", "150"])
    )
    assert cli_hist["truncated"] is True
    assert cli_hist["returned_chars"] == 150

    cli_exp = await _dispatch(
        parser.parse_args(["-w", str(tmp_path), "chat", "export", "--max-chars", "120"])
    )
    assert cli_exp["truncated"] is True
    assert cli_exp["returned_chars"] == 120


# -----------------------------------------------------------------------------
# 4. Enterprise v1alpha `notebooks:interactSources` client & opt-in routing
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enterprise_interact_sources_client_payload_retries_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    monkeypatch.setattr(gcp_mod.asyncio, "sleep", AsyncMock())
    requests_seen: list[httpx.Request] = []
    call_count = {"interact": 0}
    token_calls: list[bool] = []

    class _DynamicTokenConfig(PluginConfig):
        def get_gcloud_token(self, force_refresh: bool = False) -> str:
            token_calls.append(force_refresh)
            return "fresh-token" if force_refresh else "initial-token"

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        if request.method == "GET" and request.url.path.endswith("/notebooks/nb-ent-1"):
            return httpx.Response(
                200,
                json={
                    "notebookId": "nb-ent-1",
                    "sources": [
                        {"sourceId": {"id": "src-auto-1"}},
                        {"name": "projects/123456789/locations/global/notebooks/nb-ent-1/sources/src-auto-2"},
                    ],
                },
            )
        if request.method == "POST" and request.url.path.endswith("/notebooks/nb-ent-1:interactSources"):
            call_count["interact"] += 1
            if call_count["interact"] == 1:
                return httpx.Response(401, json={"error": "expired"})
            if call_count["interact"] == 2:
                return httpx.Response(429, headers={"Retry-After": "1"}, json={"error": "quota"})
            return httpx.Response(
                200,
                json={
                    "response": {"response": "Notebook-scoped answer [1]."},
                    "citations": [
                        {
                            "text": "Cited excerpt text.",
                            "score": 0.91,
                            "objectId": {"id": "obj-42"},
                            "sourceAttribution": {
                                "ingestedSource": {
                                    "source": {"id": "src-auto-1"},
                                    "revisionId": "rev-7",
                                }
                            },
                        }
                    ],
                },
            )
        if request.method == "POST" and request.url.path.endswith("/notebooks/missing-nb:interactSources"):
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(404, json={"error": request.url.path})

    client = GcpNotebookEnterpriseClient(
        config=_DynamicTokenConfig(gcp_project_number="123456789"),
        enable_interact_sources=True,
        transport=httpx.MockTransport(handler),
    )

    # Auto-resolved source IDs + 401 refresh + 429 retry
    res = await client.interact_sources("nb-ent-1", "What is the SLA?")
    assert res["status"] == "ok"
    assert res["engine"] == "gcp_enterprise_rest"
    assert res["compliance_status"] == "official_google_cloud_api"
    assert res["answer_scope"] == "notebook_sources"
    assert res["source_ids"] == ["src-auto-1", "src-auto-2"]
    assert res["answer"] == "Notebook-scoped answer [1]."
    assert res["citations"] == [
        {
            "source_id": "src-auto-1",
            "revision_id": "rev-7",
            "cited_text": "Cited excerpt text.",
            "text": "Cited excerpt text.",
            "score": 0.91,
            "object_id": "obj-42",
        }
    ]
    assert True in token_calls
    post_body = json.loads(requests_seen[-1].content.decode("utf-8"))
    assert post_body == {
        "inputSources": [
            {"sourceId": {"id": "src-auto-1"}},
            {"sourceId": {"id": "src-auto-2"}},
        ],
        "freeFormAction": {"userQuery": "What is the SLA?"},
    }

    # Explicit source IDs and validation checks
    res_exp = await client.interact_sources("nb-ent-1", "Check", source_ids=["src-1", "src-1"])
    assert res_exp["source_ids"] == ["src-1"]

    with pytest.raises(ValueError, match="notebook_id"):
        await client.interact_sources("../evil", "Check", source_ids=["src-1"])
    with pytest.raises(ValueError, match="non-empty"):
        await client.interact_sources("nb-ent-1", "   ", source_ids=["src-1"])
    with pytest.raises(ValueError, match="at least one source ID"):
        await client.interact_sources("nb-ent-1", "Check", source_ids=[])

    # 404 -> NotebookNotFoundError
    with pytest.raises(NotebookNotFoundError):
        await client.interact_sources("missing-nb", "Check", source_ids=["src-1"])


@pytest.mark.asyncio
async def test_notebook_query_opt_in_interact_sources_and_euc_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mode = {"interact_status": 200}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith(":interactSources"):
            if mode["interact_status"] == 403:
                return httpx.Response(403, json={"error": "EUC side channel required"})
            return httpx.Response(
                200,
                json={"response": {"response": "Scoped Enterprise Answer"}, "citations": []},
            )
        if request.method == "POST" and request.url.path.endswith(":answer"):
            return httpx.Response(
                200,
                json={"answer": {"answerText": "App-wide Answer", "citations": []}},
            )
        return httpx.Response(404)

    mock_transport = httpx.MockTransport(handler)
    orig_init = GcpNotebookEnterpriseClient.__init__

    def _patched_init(self: GcpNotebookEnterpriseClient, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("transport", mock_transport)
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(mcp_mod.GcpNotebookEnterpriseClient, "__init__", _patched_init)
    monkeypatch.setenv("GCP_PROJECT_NUMBER", "123456789")
    monkeypatch.setenv("GCP_ACCESS_TOKEN", "mock-token")
    monkeypatch.setenv("GCP_ENGINE_ID", "ent-app-1")
    monkeypatch.delenv("GCP_ENABLE_INTERACT_SOURCES", raising=False)

    await notebook_attach(
        notebook_id="nb-ent-q",
        active_source_ids=["src-pinned"],
        workspace_dir=str(tmp_path),
    )

    # 1. Default (opt-in unset) keeps servingConfigs:answer
    default_qa = await notebook_query("Hello?", workspace_dir=str(tmp_path))
    assert default_qa["answer"] == "App-wide Answer"
    assert default_qa["answer_scope"] == "discovery_engine_app"

    # 2. Opt-in via env var routes to interactSources under strict official-only mode (even without GCP_ENGINE_ID)
    monkeypatch.setenv("GCP_ENABLE_INTERACT_SOURCES", "1")
    monkeypatch.setenv("NOTEBOOK_STRICT_OFFICIAL_ONLY", "1")
    monkeypatch.delenv("GCP_ENGINE_ID", raising=False)
    scoped_qa = await notebook_query(
        "Hello?",
        conversation_id="conv-ignored",
        workspace_dir=str(tmp_path),
    )
    assert scoped_qa["answer"] == "Scoped Enterprise Answer"
    assert scoped_qa["answer_scope"] == "notebook_sources"
    assert scoped_qa["source_ids"] == ["src-pinned"]
    assert scoped_qa["ignored_parameters"] == ["conversation_id"]

    # 3. HTTP 403 EUC rejection without GCP_ENGINE_ID returns structured remediation
    mode["interact_status"] = 403
    err_qa = await notebook_query("Hello?", workspace_dir=str(tmp_path))
    assert err_qa["status"] == "official_api_error"
    assert err_qa["http_status"] == 403
    assert "EUC" in err_qa["remediation"]

    # 4. HTTP 403 EUC rejection with GCP_ENGINE_ID falls back to servingConfigs:answer
    monkeypatch.setenv("GCP_ENGINE_ID", "ent-app-1")
    fb_qa = await notebook_query("Hello?", workspace_dir=str(tmp_path))
    assert fb_qa["answer"] == "App-wide Answer"
    assert fb_qa["answer_scope"] == "discovery_engine_app"
    assert "interact_sources_error" in fb_qa
