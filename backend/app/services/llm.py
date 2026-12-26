"""
The language model that answers chats, as set by LLM_PROVIDER.
"""
from typing import Any, AsyncGenerator, Dict, List, Union

from langchain_core.messages import HumanMessage, SystemMessage
from loguru import logger

from app.config import settings
from app.providers.factory import get_llm
from app.services.ollama import OllamaService, get_ollama_service

# Models that think before they answer count those tokens in the limit too. Without extra
# room, a short answer limit can be used up before any text is written.
REASONING_TOKENS = 4000


class HostedLLMService:
    """OpenAI, Anthropic and Azure OpenAI, with the same methods as OllamaService."""
    
    def __init__(self):
        self.llm = get_llm()
    
    def _options(self, temperature: float, max_tokens: int) -> Dict[str, Any]:
        """Request options that this model accepts."""
        limit = "max_tokens" if settings.LLM_PROVIDER == "anthropic" else "max_completion_tokens"
        if (self.llm.profile or {}).get("reasoning_output"):
            # Most of these models refuse a temperature
            return {limit: max_tokens + REASONING_TOKENS}
        return {limit: max_tokens, "temperature": temperature}
    
    async def generate_stream(
        self,
        prompt: str,
        system_prompt: str = None,
        temperature: float = 0.7,
        max_tokens: int = 2000
    ) -> AsyncGenerator[str, None]:
        """Stream a response from the LLM."""
        messages = [SystemMessage(system_prompt)] if system_prompt else []
        messages.append(HumanMessage(prompt))
        
        answered = False
        metadata: Dict[str, Any] = {}
        async for chunk in self.llm.astream(messages, **self._options(temperature, max_tokens)):
            metadata.update(chunk.response_metadata)
            if chunk.text:
                answered = True
                yield str(chunk.text)
        
        if not answered:
            reason = metadata.get("stop_reason") or metadata.get("finish_reason")
            raise RuntimeError(f"{settings.LLM_PROVIDER} returned no text (stop reason: {reason})")
    
    async def generate(
        self,
        prompt: str,
        system_prompt: str = None,
        temperature: float = 0.7,
        max_tokens: int = 2000
    ) -> str:
        """Generate a response from the LLM."""
        chunks = self.generate_stream(prompt, system_prompt, temperature, max_tokens)
        return "".join([chunk async for chunk in chunks])
    
    async def list_models(self) -> List[str]:
        """List the models that the API key can use."""
        client = self.llm._async_client if settings.LLM_PROVIDER == "anthropic" else self.llm.root_async_client
        return [model.id for model in (await client.models.list()).data]
    
    async def check_health(self) -> bool:
        """Check that the provider answers and accepts the API key."""
        try:
            await self.list_models()
            return True
        except Exception as e:
            logger.error(f"{settings.LLM_PROVIDER} health check failed: {e}")
            return False


def get_llm_service() -> Union[OllamaService, HostedLLMService]:
    """The service for the configured provider."""
    if settings.LLM_PROVIDER == "ollama":
        return get_ollama_service()
    return HostedLLMService()
