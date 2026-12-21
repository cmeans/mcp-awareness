# mcp-awareness — ambient system awareness for AI agents
# Copyright (C) 2026 Chris Means
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Tests for the embedding provider abstraction and text composition."""

from __future__ import annotations

import json
import os
from http.client import IncompleteRead
from unittest.mock import MagicMock, patch

import pytest

from mcp_awareness.embeddings import (
    NullEmbedding,
    OllamaEmbedding,
    compose_embedding_text,
    create_provider,
    has_usable_length,
    should_embed,
    text_hash,
)
from mcp_awareness.schema import Entry, EntryType, now_utc


@pytest.mark.parametrize("value", [3e17, 1.0, -1.0, 1e-14])
def test_vectors_pgvector_can_score(value: float) -> None:
    assert has_usable_length([value] * 768)


@pytest.mark.parametrize("value", [1e19, 1e-23, 0.0, float("nan"), float("-inf")])
def test_vectors_pgvector_cannot_score(value: float) -> None:
    """Outside this range the squares overflow or vanish in 4-byte floats (#449)."""
    assert not has_usable_length([value] * 768)


# Check if Ollama is available (set by CI or local dev)
_OLLAMA_URL = os.environ.get("AWARENESS_OLLAMA_URL", "http://localhost:11434")
_ollama_available: bool | None = None


def _is_ollama_available() -> bool:
    global _ollama_available
    if _ollama_available is None:
        p = OllamaEmbedding(base_url=_OLLAMA_URL)
        _ollama_available = p.is_available()
    return _ollama_available


skip_no_ollama = pytest.mark.skipif(
    "not _is_ollama_available()",
    reason="Ollama not available",
)


def _make_entry(
    entry_type: EntryType = EntryType.NOTE,
    source: str = "test",
    tags: list[str] | None = None,
    data: dict | None = None,
) -> Entry:
    now = now_utc()
    return Entry(
        id="test-id",
        type=entry_type,
        source=source,
        tags=tags or [],
        created=now,
        expires=None,
        data=data or {},
    )


# ---------------------------------------------------------------------------
# compose_embedding_text
# ---------------------------------------------------------------------------


class TestComposeEmbeddingText:
    def test_note_with_description(self):
        entry = _make_entry(data={"description": "Personal retirement plan"})
        text = compose_embedding_text(entry)
        assert "source: test" in text
        assert "Personal retirement plan" in text

    def test_note_with_content(self):
        entry = _make_entry(
            data={"description": "Config snapshot", "content": "key=value\nfoo=bar"}
        )
        text = compose_embedding_text(entry)
        assert "Config snapshot" in text
        assert "key=value" in text

    def test_alert_uses_message(self):
        entry = _make_entry(
            entry_type=EntryType.ALERT,
            data={"message": "CPU high on NAS", "alert_id": "cpu-1"},
        )
        text = compose_embedding_text(entry)
        assert "CPU high on NAS" in text

    def test_intention_uses_goal(self):
        entry = _make_entry(
            entry_type=EntryType.INTENTION,
            data={"goal": "Buy groceries at Mariano's", "state": "pending"},
        )
        text = compose_embedding_text(entry)
        assert "Buy groceries" in text

    def test_pattern_uses_effect(self):
        entry = _make_entry(
            entry_type=EntryType.PATTERN,
            data={"description": "Maintenance window", "effect": "NAS goes offline Fridays"},
        )
        text = compose_embedding_text(entry)
        assert "effect: NAS goes offline Fridays" in text

    def test_tags_included(self):
        entry = _make_entry(tags=["infra", "nas"], data={"description": "test"})
        text = compose_embedding_text(entry)
        assert "tags: infra, nas" in text

    def test_empty_entry(self):
        entry = _make_entry()
        text = compose_embedding_text(entry)
        assert "source: test" in text

    def test_entry_type_included(self):
        """Entry type should be included to disambiguate note vs context."""
        note = _make_entry(data={"description": "same text"})
        context = _make_entry(entry_type=EntryType.CONTEXT, data={"description": "same text"})
        note_text = compose_embedding_text(note)
        context_text = compose_embedding_text(context)
        assert "type: note" in note_text
        assert "type: context" in context_text
        assert note_text != context_text

    def test_preference_includes_key_value_scope(self):
        """Preferences should embed key, value, and scope for richer text."""
        entry = _make_entry(
            entry_type=EntryType.PREFERENCE,
            data={"key": "theme", "value": "dark", "scope": "editor"},
        )
        text = compose_embedding_text(entry)
        assert "key: theme" in text
        assert "value: dark" in text
        assert "scope: editor" in text

    def test_preference_with_false_value(self):
        """Preference with falsy value (False, 0) should still include it."""
        entry = _make_entry(
            entry_type=EntryType.PREFERENCE,
            data={"key": "notifications", "value": False, "scope": "global"},
        )
        text = compose_embedding_text(entry)
        assert "key: notifications" in text
        assert "value: False" in text

    def test_status_includes_metrics(self):
        """Status entries should embed metrics keys and values."""
        entry = _make_entry(
            entry_type=EntryType.STATUS,
            source="nas",
            data={
                "description": "NAS health",
                "metrics": {"cpu_pct": 42, "mem_gb": 12.5, "disk_free_tb": 3.1},
            },
        )
        text = compose_embedding_text(entry)
        assert "NAS health" in text
        assert "metrics:" in text
        assert "cpu_pct=42" in text
        assert "mem_gb=12.5" in text
        assert "disk_free_tb=3.1" in text

    def test_status_includes_inventory(self):
        """Status entries should embed inventory list."""
        entry = _make_entry(
            entry_type=EntryType.STATUS,
            source="nas",
            data={
                "description": "NAS services",
                "inventory": ["plex", "syncthing", "docker"],
            },
        )
        text = compose_embedding_text(entry)
        assert "inventory: plex, syncthing, docker" in text

    def test_status_inventory_string(self):
        """Status with non-list inventory should still be included."""
        entry = _make_entry(
            entry_type=EntryType.STATUS,
            data={"inventory": "single-item"},
        )
        text = compose_embedding_text(entry)
        assert "inventory: single-item" in text

    def test_content_truncated_when_long(self):
        """Very long content should be truncated to avoid bloating embeddings."""
        long_content = "x" * 1000
        entry = _make_entry(data={"content": long_content})
        text = compose_embedding_text(entry)
        # Should be truncated to 500 chars + "..."
        assert len(text.split("\n")[-1]) == 503  # 500 + len("...")
        assert text.endswith("...")

    def test_content_not_truncated_when_short(self):
        """Short content should appear in full."""
        entry = _make_entry(data={"content": "short snippet"})
        text = compose_embedding_text(entry)
        assert "short snippet" in text
        assert "..." not in text


# ---------------------------------------------------------------------------
# text_hash
# ---------------------------------------------------------------------------


class TestTextHash:
    def test_deterministic(self):
        assert text_hash("hello") == text_hash("hello")

    def test_changes_on_content_change(self):
        assert text_hash("hello") != text_hash("world")


# ---------------------------------------------------------------------------
# should_embed
# ---------------------------------------------------------------------------


class TestShouldEmbed:
    def test_note(self):
        assert should_embed(_make_entry(EntryType.NOTE)) is True

    def test_pattern(self):
        assert should_embed(_make_entry(EntryType.PATTERN)) is True

    def test_alert(self):
        assert should_embed(_make_entry(EntryType.ALERT)) is True

    def test_intention(self):
        assert should_embed(_make_entry(EntryType.INTENTION)) is True

    def test_suppression_skipped(self):
        assert should_embed(_make_entry(EntryType.SUPPRESSION)) is False


# ---------------------------------------------------------------------------
# NullEmbedding
# ---------------------------------------------------------------------------


class TestNullEmbedding:
    def test_not_available(self):
        p = NullEmbedding()
        assert p.is_available() is False

    def test_embed_returns_empty(self):
        p = NullEmbedding()
        assert p.embed(["hello"]) == []

    def test_model_name_empty(self):
        p = NullEmbedding()
        assert p.model_name == ""

    def test_dimensions_zero(self):
        p = NullEmbedding()
        assert p.dimensions == 0


# ---------------------------------------------------------------------------
# OllamaEmbedding unit tests (no running Ollama needed)
# ---------------------------------------------------------------------------


class TestOllamaEmbeddingUnit:
    def test_unreachable_is_not_available(self):
        """is_available returns False when Ollama is unreachable."""
        p = OllamaEmbedding(base_url="http://localhost:19999")
        assert p.is_available() is False

    @pytest.mark.parametrize(
        "reply",
        [IncompleteRead(b""), b"<html>", b"[]", b'{"models": null}', b'{"models": [null]}'],
    )
    def test_malformed_reply_is_not_available(self, reply):
        """A half-working Ollama counts as unavailable instead of raising."""
        resp = MagicMock()
        resp.__enter__.return_value.read.configure_mock(
            **{"side_effect" if isinstance(reply, Exception) else "return_value": reply}
        )
        with patch("urllib.request.urlopen", return_value=resp):
            assert OllamaEmbedding().is_available() is False

    def test_partial_response_raises(self):
        """embed() raises ValueError when Ollama returns fewer embeddings than inputs."""
        p = OllamaEmbedding(base_url="http://localhost:19999")
        # Simulate Ollama returning only 1 embedding for 3 input texts
        partial_body = json.dumps({"embeddings": [[0.1] * 768]}).encode()
        mock_resp = MagicMock()
        mock_resp.read.return_value = partial_body
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with (
            patch("urllib.request.urlopen", return_value=mock_resp),
            pytest.raises(ValueError, match=r"1 embeddings for 3 input texts"),
        ):
            p.embed(["text one", "text two", "text three"])

    def test_correct_response_count_succeeds(self):
        """embed() returns normally when embedding count matches input count."""
        p = OllamaEmbedding(base_url="http://localhost:19999")
        good_body = json.dumps({"embeddings": [[0.1] * 768, [0.2] * 768]}).encode()
        mock_resp = MagicMock()
        mock_resp.read.return_value = good_body
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("urllib.request.urlopen", return_value=mock_resp):
            result = p.embed(["text one", "text two"])
        assert len(result) == 2


# ---------------------------------------------------------------------------
# create_provider
# ---------------------------------------------------------------------------


class TestCreateProvider:
    def test_empty_returns_null(self):
        p = create_provider(provider="")
        assert isinstance(p, NullEmbedding)

    def test_unknown_returns_null(self):
        p = create_provider(provider="nonexistent")
        assert isinstance(p, NullEmbedding)

    def test_ollama_creates_provider(self):
        p = create_provider(provider="ollama", ollama_url="http://localhost:11434")
        assert isinstance(p, OllamaEmbedding)
        assert p.model_name == "granite-embedding:278m"
        assert p.dimensions == 768


# ---------------------------------------------------------------------------
# OllamaEmbedding integration tests (require running Ollama with model)
# ---------------------------------------------------------------------------


class TestOllamaIntegration:
    @skip_no_ollama
    def test_is_available(self):
        p = OllamaEmbedding(base_url=_OLLAMA_URL)
        assert p.is_available() is True

    @skip_no_ollama
    def test_embed_single_text(self):
        p = OllamaEmbedding(base_url=_OLLAMA_URL)
        vectors = p.embed(["Hello world"])
        assert len(vectors) == 1
        assert len(vectors[0]) == 768
        assert all(isinstance(v, float) for v in vectors[0])

    @skip_no_ollama
    def test_embed_batch(self):
        p = OllamaEmbedding(base_url=_OLLAMA_URL)
        vectors = p.embed(["Hello world", "Goodbye world"])
        assert len(vectors) == 2
        assert len(vectors[0]) == 768
        assert len(vectors[1]) == 768

    @skip_no_ollama
    def test_similar_texts_closer_than_different(self):
        """Semantically similar texts should have higher cosine similarity."""
        p = OllamaEmbedding(base_url=_OLLAMA_URL)
        vectors = p.embed(
            [
                "retirement planning and 401k contributions",
                "pension fund investment strategy",
                "how to fix a leaking kitchen faucet",
            ]
        )

        def cosine_sim(a: list[float], b: list[float]) -> float:
            dot = sum(x * y for x, y in zip(a, b, strict=True))
            norm_a = sum(x * x for x in a) ** 0.5
            norm_b = sum(x * x for x in b) ** 0.5
            return dot / (norm_a * norm_b)

        sim_related = cosine_sim(vectors[0], vectors[1])
        sim_unrelated = cosine_sim(vectors[0], vectors[2])
        assert sim_related > sim_unrelated

    @skip_no_ollama
    def test_is_available_wrong_model(self):
        """is_available returns False when model isn't pulled."""
        p = OllamaEmbedding(base_url=_OLLAMA_URL, model="nonexistent-model-xyz")
        assert p.is_available() is False
