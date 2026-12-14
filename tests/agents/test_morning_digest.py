"""Tests for MorningDigestAgent."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from ultron.agents._stubs import AgentResult
from ultron.core.registry import AgentRegistry
from ultron.core.types import ToolResult


def test_morning_digest_default_tts_is_local_piper():
    from ultron.agents.morning_digest import MorningDigestAgent

    agent = MorningDigestAgent(MagicMock(), "test-model", tools=[])

    assert agent._tts_backend == "piper"


def test_morning_digest_registered():
    from ultron.agents.morning_digest import MorningDigestAgent

    AgentRegistry.register_value("morning_digest", MorningDigestAgent)
    assert AgentRegistry.contains("morning_digest")


def test_morning_digest_run(tmp_path):
    from ultron.agents.morning_digest import MorningDigestAgent

    mock_engine = MagicMock()
    mock_engine.generate.return_value = {
        "content": "Good morning sir. AtlasDB 1.0 was released.",
        "finish_reason": "stop",
        "usage": {},
    }

    # Mock collect result
    mock_collect_result = ToolResult(
        tool_name="digest_collect",
        content="=== WORLD ===\n[hackernews] AtlasDB 1.0 Released — 241 points\n",
        success=True,
        metadata={"total_items": 2},
    )

    # Mock TTS result
    mock_tts_result = ToolResult(
        tool_name="text_to_speech",
        content=str(tmp_path / "digest.mp3"),
        success=True,
        metadata={"audio_path": str(tmp_path / "digest.mp3")},
    )

    agent = MorningDigestAgent(
        mock_engine,
        "test-model",
        tools=[],
        persona="ultron",
        sections=["world"],
        section_sources={"world": ["hackernews", "news_rss"]},
        digest_store_path=str(tmp_path / "digest.db"),
    )

    with patch.object(
        agent._executor,
        "execute",
        side_effect=[mock_collect_result, mock_tts_result],
    ):
        result = agent.run("Generate morning digest")

    assert isinstance(result, AgentResult)
    assert "Good morning" in result.content
    assert result.turns == 1
    assert len(result.tool_results) == 2
    assert set(result.metadata["sources_used"]) == {"hackernews", "news_rss"}
    prompt = "\n".join(
        message.text for message in mock_engine.generate.call_args.args[0]
    ).casefold()
    assert "world —" in prompt
    for forbidden in (
        "messages —|calendar —|health —|rebuttal|dinner at|group chat|"
        "slack|next meeting|readiness|hrv|weather"
    ).split("|"):
        assert forbidden not in prompt


def test_morning_digest_records_tts_failure(tmp_path):
    from ultron.agents.digest_store import DigestStore
    from ultron.agents.morning_digest import MorningDigestAgent

    mock_engine = MagicMock()
    mock_engine.generate.return_value = {
        "content": "Good morning sir. AtlasDB 1.0 was released.",
        "finish_reason": "stop",
        "usage": {},
    }
    collect = ToolResult(
        tool_name="digest_collect",
        content="=== WORLD ===\nAtlasDB 1.0 Released\n",
        success=True,
    )
    tts_failure = ToolResult(
        tool_name="text_to_speech",
        content=(
            "Cloud TTS backend 'openai_tts' is disabled. "
            "Set ULTRON_ALLOW_CLOUD_TTS=1."
        ),
        success=False,
    )
    db_path = str(tmp_path / "digest.db")
    agent = MorningDigestAgent(
        mock_engine,
        "test-model",
        tools=[],
        sections=["world"],
        section_sources={"world": ["hackernews"]},
        digest_store_path=db_path,
    )

    with patch.object(
        agent._executor, "execute", side_effect=[collect, tts_failure]
    ):
        result = agent.run("Generate morning digest")

    assert result.metadata["audio_path"] == ""
    assert "ULTRON_ALLOW_CLOUD_TTS" in result.metadata["audio_error"]
    store = DigestStore(db_path=db_path)
    artifact = store.get_latest()
    assert artifact is not None
    assert "ULTRON_ALLOW_CLOUD_TTS" in artifact.audio_error
    store.close()


def test_load_persona():
    from ultron.agents.morning_digest import _load_persona

    # Nonexistent persona returns empty string
    result = _load_persona("nonexistent_persona_xyz")
    assert result == ""
