"""Errors from Ollama must be reported by their real cause in the server log."""
from unittest.mock import patch

import httpx
import pytest

from app.services.ollama import OllamaService


@pytest.fixture
def missing_model():
    async def body():
        yield b'{"error": "model not found"}'

    transport = httpx.MockTransport(lambda request: httpx.Response(404, content=body()))
    client = httpx.AsyncClient(transport=transport)
    with patch("app.services.ollama._get_http_client", return_value=client):
        yield OllamaService()


async def test_stream_error_names_the_missing_model(missing_model):
    with pytest.raises(Exception, match="ollama pull"):
        async for _ in missing_model.generate_stream("hello"):
            pass


async def test_error_names_the_missing_model(missing_model):
    with pytest.raises(Exception, match="ollama pull"):
        await missing_model.generate("hello")
