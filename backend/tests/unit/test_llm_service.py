"""
Chat uses the provider set by LLM_PROVIDER, with options that its model accepts.
"""
from unittest.mock import patch

import pytest
from langchain_core.language_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk

from app.services import llm
from app.services.ollama import OllamaService


class FakeModel(GenericFakeChatModel):
    """Answers with fixed messages and keeps the options of each request."""
    requests: list = []
    
    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        self.requests.append({"messages": messages, **kwargs})
        yield ChatGenerationChunk(message=AIMessageChunk(next(self.messages).content))


def hosted_service(provider, *answers, **profile):
    model = FakeModel(messages=iter(AIMessage(a) for a in answers), profile=profile, requests=[])
    with patch.object(llm, "get_llm", return_value=model), patch.object(llm.settings, "LLM_PROVIDER", provider):
        service = llm.get_llm_service()
    return service, model.requests


def test_ollama_is_called_directly():
    with patch.object(llm.settings, "LLM_PROVIDER", "ollama"):
        assert isinstance(llm.get_llm_service(), OllamaService)


async def test_hosted_model_gets_the_prompts_and_options():
    service, requests = hosted_service("openai", "We close at 4 pm")
    
    answer = await service.generate("When do you close?", "Be brief", temperature=0.2, max_tokens=300)
    
    assert answer == "We close at 4 pm"
    assert [m.content for m in requests[0]["messages"]] == ["Be brief", "When do you close?"]
    assert requests[0]["temperature"] == 0.2
    assert requests[0]["max_completion_tokens"] == 300


async def test_reasoning_model_gets_no_temperature_and_room_to_think():
    service, requests = hosted_service("anthropic", "Hello", reasoning_output=True)
    
    with patch.object(llm.settings, "LLM_PROVIDER", "anthropic"):
        await service.generate("Hi", temperature=0.2, max_tokens=300)
    
    assert "temperature" not in requests[0]
    assert requests[0]["max_tokens"] == 300 + llm.REASONING_TOKENS


async def test_answer_without_text_is_an_error():
    service, _ = hosted_service("openai", "")
    
    with pytest.raises(RuntimeError, match="no text"):
        await service.generate("Hi")


async def test_failed_health_check_hides_the_cause():
    service, _ = hosted_service("openai", "")
    
    assert await service.check_health() is False
