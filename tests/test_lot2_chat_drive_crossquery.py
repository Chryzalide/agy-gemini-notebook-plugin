"""Unit tests for Lot 2 (v1.3.0): Multi-Notebook Cross-Query, Chat Management, Drive Freshness Sync, and Destructive Guardrails."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agy_gemini_notebook.cli import _dispatch, build_parser
from agy_gemini_notebook.config import (
    WorkspaceNotebookBinding,
    clear_adc_token_cache,
    save_workspace_binding,
)
from agy_gemini_notebook.engines.router import (
    OperationCapability,
    resolve_engine_for_capability,
)
from agy_gemini_notebook.engines.rpc_bridge import NotebookRpcBridge
from agy_gemini_notebook.mcp_server import (
    notebook_chat,
    notebook_delete,
    notebook_delete_sources,
    notebook_query,
    notebook_sync_drive,
)


@dataclass
class FakeChatSettings:
    goal: Any
    response_length: Any
    custom_prompt: str | None = None


@dataclass
class FakeReference:
    source_id: str
    citation_number: int = 1
    cited_text: str = "Cited snippet"


@dataclass
class FakeAskResult:
    answer: str
    conversation_id: str = "conv-1"
    turn_number: int = 1
    references: list[FakeReference] | None = None
    next_steps: list[Any] | None = None


@dataclass
class FakeSource:
    id: str
    title: str
    kind: str
    drive_document_id: str | None = None
    status: str = "ready"
    url: str | None = None
    word_count: int = 100


def _make_lot2_fake_client() -> MagicMock:
    from notebooklm import ChatGoal, ChatResponseLength

    client = MagicMock()
    client.notebooks = MagicMock()
    client.notebooks.get = AsyncMock(
        side_effect=lambda nid: MagicMock(id=nid, title=f"Notebook {nid}")
    )
    client.notebooks.delete = AsyncMock(return_value=None)

    client.chat = MagicMock()
    client.chat.get_settings = AsyncMock(
        return_value=FakeChatSettings(
            goal=ChatGoal.CUSTOM,
            response_length=ChatResponseLength.LONGER,
            custom_prompt="Existing persona",
        )
    )
    client.chat.configure = AsyncMock(return_value=None)
    client.chat.get_conversation_id = AsyncMock(return_value="conv-latest-99")
    client.chat.get_history = AsyncMock(
        return_value=[
            ("What is the SLA?", "Latency p99 is 45ms [1]."),
            ("How is auth handled?", "ADC OAuth2 first, RPC fallback [2]."),
        ]
    )
    client.chat.delete_conversation = AsyncMock(return_value=None)
    client.chat.ask = AsyncMock(
        side_effect=lambda nid, question, **kw: FakeAskResult(
            answer=f"Answer from {nid} for: {question}",
            conversation_id=f"conv-{nid}",
            references=[FakeReference(source_id=f"src-{nid}")],
        )
    )

    client.sources = MagicMock()
    client.sources.list = AsyncMock(
        return_value=[
            FakeSource(
                id="src-drv-stale",
                title="Architecture RFC (GDoc)",
                kind="google_docs",
                drive_document_id="doc-stale-1",
            ),
            FakeSource(
                id="src-drv-fresh",
                title="Metrics Sheet",
                kind="google_spreadsheet",
                drive_document_id="sheet-fresh-2",
            ),
            FakeSource(
                id="src-pdf-ignore",
                title="Static Whitepaper.pdf",
                kind="pdf",
                drive_document_id=None,
            ),
            FakeSource(
                id="src-web-ignore",
                title="External Blog",
                kind="web_page",
                url="https://example.com/blog",
            ),
        ]
    )

    async def _check_freshness(nid: str, sid: str) -> bool:
        return sid == "src-drv-fresh"

    client.sources.check_freshness = AsyncMock(side_effect=_check_freshness)
    client.sources.refresh = AsyncMock(return_value=None)
    client.sources.delete = AsyncMock(return_value=None)
    return client


@pytest.fixture()
def mock_lot2_rpc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> MagicMock:
    fake_client = _make_lot2_fake_client()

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
        WorkspaceNotebookBinding(
            notebook_id="nb-main",
            title="Main Architecture",
            active_source_ids=["src-active-main"],
            aliases={
                "main": "nb-main",
                "sec": "nb-sec",
                "perf": "nb-perf",
            },
        ),
        workspace_dir=tmp_path,
    )
    return fake_client


def test_router_lot2_capabilities_official_first(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    caps = (
        OperationCapability.MANAGE_CHAT,
        OperationCapability.SYNC_DRIVE_SOURCES,
    )
    monkeypatch.setenv("GCP_PROJECT_ID", "my-personal-proj")
    monkeypatch.delenv("NOTEBOOK_STRICT_OFFICIAL_ONLY", raising=False)
    for cap in caps:
        selected, _ = resolve_engine_for_capability(cap, engine="auto", workspace_dir=tmp_path)
        assert selected == "rpc_bridge"
        official_only, _ = resolve_engine_for_capability(
            cap, engine="official", workspace_dir=tmp_path
        )
        assert official_only == "official_v1_unsupported"

    monkeypatch.setenv("NOTEBOOK_STRICT_OFFICIAL_ONLY", "1")
    for cap in caps:
        blocked, _ = resolve_engine_for_capability(cap, engine="auto", workspace_dir=tmp_path)
        assert blocked == "strict_official_blocked"


@pytest.mark.asyncio
async def test_cross_notebook_query_aliases_concurrency_cap_and_isolation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mock_lot2_rpc: MagicMock,
) -> None:
    # 1. Cross-query using workspace aliases + raw ID (deduplicating "main" and "nb-main")
    res = await notebook_query(
        question="Compare auth and performance guidelines",
        notebook_ids=["main", "sec", "nb-raw-3", "nb-main"],
        workspace_dir=str(tmp_path),
    )
    assert res["status"] == "ok"
    assert res["mode"] == "cross_notebook"
    assert res["notebook_count"] == 3
    assert res["succeeded_count"] == 3
    assert res["failed_count"] == 0
    assert [item["notebook_id"] for item in res["results"]] == ["nb-main", "nb-sec", "nb-raw-3"]
    assert res["results"][0]["target"] == "main"
    assert "Answer from nb-main" in res["results"][0]["answer"]
    assert res["results"][1]["citations"][0]["source_id"] == "src-nb-sec"

    # Verify active_source_ids only applied to nb-main, not leaked to nb-sec
    ask_calls = mock_lot2_rpc.chat.ask.await_args_list
    assert ask_calls[0].kwargs.get("source_ids") == ["src-active-main"]
    assert "source_ids" not in ask_calls[1].kwargs

    # 2. Bounded concurrency verification (Semaphore(3) across 5 notebooks)
    in_flight = 0
    max_in_flight = 0

    async def _slow_ask(nid: str, question: str, **kw: Any) -> FakeAskResult:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.03)
        in_flight -= 1
        return FakeAskResult(answer=f"Concurrent {nid}", conversation_id=f"c-{nid}")

    mock_lot2_rpc.chat.ask = AsyncMock(side_effect=_slow_ask)
    five_res = await notebook_query(
        question="Concurrency check",
        notebook_ids=["nb-1", "nb-2", "nb-3", "nb-4", "nb-5"],
        workspace_dir=str(tmp_path),
    )
    assert five_res["status"] == "ok"
    assert five_res["notebook_count"] == 5
    assert 2 <= max_in_flight <= 3

    # 3. Cap enforcement (> 5 notebooks or empty list raises ValueError)
    with pytest.raises(ValueError, match="at most 5"):
        await notebook_query(
            question="Too many",
            notebook_ids=["nb-1", "nb-2", "nb-3", "nb-4", "nb-5", "nb-6"],
            workspace_dir=str(tmp_path),
        )
    with pytest.raises(ValueError, match="between 1 and 5"):
        await notebook_query(
            question="Empty",
            notebook_ids=[],
            workspace_dir=str(tmp_path),
        )

    # 4. Per-notebook error isolation -> status == "partial"
    async def _flaky_ask(nid: str, question: str, **kw: Any) -> FakeAskResult:
        if nid == "nb-sec":
            raise RuntimeError("Transient RPC timeout")
        return FakeAskResult(answer=f"OK {nid}")

    mock_lot2_rpc.chat.ask = AsyncMock(side_effect=_flaky_ask)
    partial_res = await notebook_query(
        question="Partial check",
        notebook_ids=["main", "sec", "perf"],
        workspace_dir=str(tmp_path),
    )
    assert partial_res["status"] == "partial"
    assert partial_res["succeeded_count"] == 2
    assert partial_res["failed_count"] == 1
    assert partial_res["results"][1]["status"] == "error"
    assert "Transient RPC timeout" in partial_res["results"][1]["error"]

    # 5. Strict official-only blocks cross-query
    monkeypatch.setenv("NOTEBOOK_STRICT_OFFICIAL_ONLY", "1")
    blocked = await notebook_query(
        question="Blocked",
        notebook_ids=["main", "sec"],
        workspace_dir=str(tmp_path),
    )
    assert blocked["status"] == "official_api_limitation"
    assert blocked["capability"] == "query_notebook"


@pytest.mark.asyncio
async def test_notebook_chat_settings_configure_history_export_and_delete(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mock_lot2_rpc: MagicMock,
) -> None:
    from notebooklm import ChatGoal, ChatResponseLength

    # 1. Settings
    st = await notebook_chat(action="settings", workspace_dir=str(tmp_path))
    assert st["settings"] == {
        "goal": "custom",
        "responseLength": "longer",
        "customPrompt": "Existing persona",
    }

    # 2. Configure complete block
    cfg_full = await notebook_chat(
        action="configure",
        goal="custom",
        response_length="shorter",
        custom_prompt="Respond with concise ADR bullets.",
        workspace_dir=str(tmp_path),
    )
    assert cfg_full["status"] == "configured"
    assert cfg_full["settings"] == {
        "goal": "custom",
        "responseLength": "shorter",
        "customPrompt": "Respond with concise ADR bullets.",
    }
    mock_lot2_rpc.chat.configure.assert_awaited_with(
        "nb-main",
        goal=ChatGoal.CUSTOM,
        response_length=ChatResponseLength.SHORTER,
        custom_prompt="Respond with concise ADR bullets.",
    )

    # 3. Partial configure (only response_length) preserves existing CUSTOM goal + prompt
    mock_lot2_rpc.chat.configure.reset_mock()
    cfg_partial_len = await notebook_chat(
        action="configure",
        response_length="default",
        workspace_dir=str(tmp_path),
    )
    assert cfg_partial_len["settings"] == {
        "goal": "custom",
        "responseLength": "default",
        "customPrompt": "Existing persona",
    }
    mock_lot2_rpc.chat.configure.assert_awaited_with(
        "nb-main",
        goal=ChatGoal.CUSTOM,
        response_length=ChatResponseLength.DEFAULT,
        custom_prompt="Existing persona",
    )

    # 4. Partial configure (only goal="learning_guide") preserves existing LONGER length
    mock_lot2_rpc.chat.configure.reset_mock()
    cfg_partial_goal = await notebook_chat(
        action="configure",
        goal="learning_guide",
        workspace_dir=str(tmp_path),
    )
    assert cfg_partial_goal["settings"] == {
        "goal": "learning_guide",
        "responseLength": "longer",
        "customPrompt": None,
    }
    mock_lot2_rpc.chat.configure.assert_awaited_with(
        "nb-main",
        goal=ChatGoal.LEARNING_GUIDE,
        response_length=ChatResponseLength.LONGER,
        custom_prompt=None,
    )

    # 5. Bare reset (neither goal, length, nor prompt) resets to defaults
    mock_lot2_rpc.chat.configure.reset_mock()
    cfg_reset = await notebook_chat(action="configure", workspace_dir=str(tmp_path))
    assert cfg_reset["settings"] == {
        "goal": "default",
        "responseLength": "default",
        "customPrompt": None,
    }

    # 6. Configure validation errors
    with pytest.raises(ValueError, match="custom_prompt"):
        await notebook_chat(action="configure", goal="custom", workspace_dir=str(tmp_path))
    with pytest.raises(ValueError, match="only supported when"):
        await notebook_chat(
            action="configure",
            goal="learning_guide",
            custom_prompt="Nope",
            workspace_dir=str(tmp_path),
        )
    with pytest.raises(ValueError, match="Invalid `goal`"):
        await notebook_chat(action="configure", goal="invalid_goal", workspace_dir=str(tmp_path))

    # 7. History
    hist = await notebook_chat(action="history", limit=50, workspace_dir=str(tmp_path))
    assert hist["conversationId"] == "conv-latest-99"
    assert hist["count"] == 2
    assert hist["turns"][0]["turn"] == 1
    assert hist["turns"][0]["question"] == "What is the SLA?"

    # 8. Export Markdown safely inside workspace + block traversal before RPC
    exp = await notebook_chat(
        action="export",
        output_path="docs/chats/session.md",
        title="Architecture Q&A",
        workspace_dir=str(tmp_path),
    )
    assert exp["status"] == "exported"
    written_file = Path(exp["outputPath"])
    assert written_file.is_file()
    md_text = written_file.read_text(encoding="utf-8")
    assert "# Architecture Q&A" in md_text
    assert "## Turn 1" in md_text
    assert "Latency p99 is 45ms [1]." in md_text

    mock_lot2_rpc.chat.get_history.reset_mock()
    with pytest.raises(ValueError, match="outside the active workspace"):
        await notebook_chat(
            action="export",
            output_path="../escape.md",
            workspace_dir=str(tmp_path),
        )
    with pytest.raises(ValueError, match="protected or sensitive"):
        await notebook_chat(
            action="export",
            output_path=".env",
            workspace_dir=str(tmp_path),
        )
    mock_lot2_rpc.chat.get_history.assert_not_awaited()

    # 9. Delete conversation confirm guardrail
    del_no = await notebook_chat(
        action="delete_conversation",
        conversation_id="conv-latest-99",
        workspace_dir=str(tmp_path),
    )
    assert del_no["status"] == "confirmation_required"
    assert del_no["targets"] == ["conv-latest-99"]
    mock_lot2_rpc.chat.delete_conversation.assert_not_awaited()

    del_yes = await notebook_chat(
        action="delete_conversation",
        conversation_id="conv-latest-99",
        confirm=True,
        workspace_dir=str(tmp_path),
    )
    assert del_yes["status"] == "deleted"
    assert del_yes["deletedConversationId"] == "conv-latest-99"
    mock_lot2_rpc.chat.delete_conversation.assert_awaited_once_with("nb-main", "conv-latest-99")

    # 10. Strict official-only blocking
    monkeypatch.setenv("NOTEBOOK_STRICT_OFFICIAL_ONLY", "1")
    blocked = await notebook_chat(action="settings", workspace_dir=str(tmp_path))
    assert blocked["status"] == "official_api_limitation"
    assert blocked["capability"] == "manage_chat"


@pytest.mark.asyncio
async def test_notebook_sync_drive_preview_apply_targeted_and_isolation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mock_lot2_rpc: MagicMock,
) -> None:
    # 1. Preview mode (apply=False): checks only Drive sources, does not refresh
    preview = await notebook_sync_drive(workspace_dir=str(tmp_path))
    assert preview["status"] == "preview"
    assert preview["mode"] == "preview"
    assert preview["checkedCount"] == 2
    assert preview["freshCount"] == 1
    assert preview["staleCount"] == 1
    assert preview["refreshedCount"] == 0
    assert preview["staleSourceIds"] == ["src-drv-stale"]
    mock_lot2_rpc.sources.refresh.assert_not_awaited()

    # 2. Apply mode (apply=True): refreshes only stale Drive source, skips fresh
    applied = await notebook_sync_drive(apply=True, workspace_dir=str(tmp_path))
    assert applied["status"] == "synced"
    assert applied["mode"] == "apply"
    assert applied["refreshedCount"] == 1
    assert applied["refreshedSourceIds"] == ["src-drv-stale"]
    mock_lot2_rpc.sources.refresh.assert_awaited_once_with("nb-main", "src-drv-stale")

    # 3. Targeted apply with missing ID + valid ID
    mock_lot2_rpc.sources.refresh.reset_mock()
    targeted = await notebook_sync_drive(
        apply=True,
        source_ids=["src-drv-stale", "src-missing"],
        workspace_dir=str(tmp_path),
    )
    assert targeted["status"] == "partial"
    assert targeted["refreshedCount"] == 1
    assert targeted["failedCount"] == 1
    assert targeted["sources"][1]["status"] == "not_found"
    mock_lot2_rpc.sources.refresh.assert_awaited_once_with("nb-main", "src-drv-stale")

    # 4. Refresh failure isolation
    mock_lot2_rpc.sources.refresh = AsyncMock(side_effect=RuntimeError("Drive 403"))
    err_res = await notebook_sync_drive(
        apply=True,
        source_ids=["src-drv-stale"],
        workspace_dir=str(tmp_path),
    )
    assert err_res["status"] == "error"
    assert err_res["failedCount"] == 1
    assert err_res["sources"][0]["status"] == "refresh_failed"
    assert "Drive 403" in err_res["sources"][0]["error"]

    # 5. Strict official-only blocking
    monkeypatch.setenv("NOTEBOOK_STRICT_OFFICIAL_ONLY", "1")
    blocked = await notebook_sync_drive(workspace_dir=str(tmp_path))
    assert blocked["status"] == "official_api_limitation"
    assert blocked["capability"] == "sync_drive_sources"


@pytest.mark.asyncio
async def test_cli_lot2_dispatch_and_confirm_guardrails(
    tmp_path: Path,
    mock_lot2_rpc: MagicMock,
) -> None:
    parser = build_parser()

    # 1. Cross-query via CLI --notebooks
    args_q = parser.parse_args(
        ["-w", str(tmp_path), "query", "What changed?", "--notebooks", "main,sec"]
    )
    out_q = await _dispatch(args_q)
    assert out_q["mode"] == "cross_notebook"
    assert out_q["notebook_count"] == 2

    # 2. Chat CLI subcommands
    assert (await _dispatch(parser.parse_args(["-w", str(tmp_path), "chat", "settings"])))[
        "settings"
    ]["goal"] == "custom"

    out_cfg = await _dispatch(
        parser.parse_args(
            [
                "-w",
                str(tmp_path),
                "chat",
                "configure",
                "--goal",
                "custom",
                "--response-length",
                "shorter",
                "--custom-prompt",
                "Be brief",
            ]
        )
    )
    assert out_cfg["status"] == "configured"

    out_hist = await _dispatch(
        parser.parse_args(["-w", str(tmp_path), "chat", "history", "--limit", "10"])
    )
    assert out_hist["count"] == 2

    out_exp = await _dispatch(
        parser.parse_args(
            [
                "-w",
                str(tmp_path),
                "chat",
                "export",
                "-o",
                "docs/cli-chat.md",
                "-t",
                "CLI Export",
            ]
        )
    )
    assert out_exp["status"] == "exported"
    assert (tmp_path / "docs" / "cli-chat.md").is_file()

    out_cdel_no = await _dispatch(
        parser.parse_args(["-w", str(tmp_path), "chat", "delete", "conv-latest-99"])
    )
    assert out_cdel_no["status"] == "confirmation_required"
    out_cdel_yes = await _dispatch(
        parser.parse_args(["-w", str(tmp_path), "chat", "delete", "conv-latest-99", "--confirm"])
    )
    assert out_cdel_yes["status"] == "deleted"

    # 3. sync-drive CLI subcommands
    out_drv_prev = await _dispatch(parser.parse_args(["-w", str(tmp_path), "sync-drive"]))
    assert out_drv_prev["status"] == "preview"
    out_drv_apply = await _dispatch(
        parser.parse_args(
            ["-w", str(tmp_path), "sync-drive", "--apply", "--source-id", "src-drv-stale"]
        )
    )
    assert out_drv_apply["status"] == "synced"

    # 4. Destructive delete & delete-sources CLI confirm guardrails
    out_del_src_no = await _dispatch(
        parser.parse_args(["-w", str(tmp_path), "delete-sources", "src-1"])
    )
    assert out_del_src_no["status"] == "confirmation_required"
    out_del_src_yes = await _dispatch(
        parser.parse_args(["-w", str(tmp_path), "delete-sources", "src-1", "--confirm"])
    )
    assert out_del_src_yes["deletedSourceIds"] == ["src-1"]

    out_del_nb_no = await _dispatch(
        parser.parse_args(["-w", str(tmp_path), "delete", "nb-sec"])
    )
    assert out_del_nb_no["status"] == "confirmation_required"
    out_del_nb_yes = await _dispatch(
        parser.parse_args(["-w", str(tmp_path), "delete", "nb-sec", "--confirm"])
    )
    assert out_del_nb_yes["deleted"] == ["nb-sec"]

    # 5. Direct MCP tool empty-list validation
    with pytest.raises(ValueError, match="at least one notebook"):
        await notebook_delete(notebook_ids=[], workspace_dir=str(tmp_path))
    with pytest.raises(ValueError, match="at least one source"):
        await notebook_delete_sources(source_ids=[], workspace_dir=str(tmp_path))
