"""What anonymous chat visitors see when a chat request can't be answered."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.rag_engine import RAGEngine

INTERNAL = 'Model "llama" was not found at http://10.0.0.5:11434'


@pytest.fixture
def failing_llm(sample_site):
    """A real engine whose language model fails, with one known site."""
    async def fail_stream(*_, **__):
        raise RuntimeError(INTERNAL)
        yield

    async def find_one(query):
        return sample_site if query["site_id"] == sample_site["site_id"] else None

    llm = MagicMock(generate=AsyncMock(side_effect=RuntimeError(INTERNAL)), generate_stream=fail_stream)
    mongodb = MagicMock()
    mongodb.db.sites.find_one = find_one
    mongodb.get_conversation_history = AsyncMock(return_value=[])
    mongodb.get_qa_for_rag = AsyncMock(return_value=[])
    store = MagicMock()
    store.similarity_search_with_score.return_value = []

    with patch("app.services.rag_engine.get_ollama_service", return_value=llm), \
         patch("app.services.rag_engine.get_vector_store", return_value=store), \
         patch("app.services.rag_engine.get_mongodb", AsyncMock(return_value=mongodb)):
        engine = RAGEngine()
        with patch("app.routes.chat.get_rag_engine", return_value=engine):
            yield engine


def payload(site_id):
    return {"message": "hello", "session_id": "s", "site_id": site_id}


async def test_chat_hides_internal_error_details(client, failing_llm, sample_site):
    response = await client.post("/api/chat", json=payload(sample_site["site_id"]))

    assert response.status_code == 500
    assert "10.0.0.5" not in response.text
    assert "llama" not in response.text


async def test_stream_hides_internal_error_details(client, failing_llm, sample_site):
    response = await client.post("/api/chat/stream", json=payload(sample_site["site_id"]))

    assert "Error:" in response.text
    assert "10.0.0.5" not in response.text
    assert "llama" not in response.text


@pytest.mark.parametrize("path", ["/api/chat", "/api/chat/stream"])
async def test_unknown_site_is_not_found(client, failing_llm, path):
    response = await client.post(path, json=payload("nope"))

    assert response.status_code == 404
