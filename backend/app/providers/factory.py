"""
Factory functions for LangChain components.
Returns the appropriate LangChain class based on configuration.
"""
from functools import lru_cache
from loguru import logger

from app.config import settings


@lru_cache
def get_llm():
    """
    Factory for LLM - returns LangChain chat model based on config.
    
    Supported providers: ollama, openai, anthropic, azure
    
    Hosted models get their temperature with each request, because many of them refuse one.
    """
    provider = settings.LLM_PROVIDER
    logger.info(f"Initializing LLM provider: {provider}")
    
    if provider == "openai":
        from langchain_openai import ChatOpenAI
        if not settings.OPENAI_API_KEY:
            raise ValueError("OPENAI_API_KEY is required for OpenAI provider")
        return ChatOpenAI(
            model=settings.LLM_MODEL,
            api_key=settings.OPENAI_API_KEY,
            max_tokens=settings.LLM_MAX_TOKENS
        )
    
    elif provider == "anthropic":
        from langchain_anthropic import ChatAnthropic
        if not settings.ANTHROPIC_API_KEY:
            raise ValueError("ANTHROPIC_API_KEY is required for Anthropic provider")
        return ChatAnthropic(
            model=settings.LLM_MODEL,
            api_key=settings.ANTHROPIC_API_KEY,
            max_tokens=settings.LLM_MAX_TOKENS
        )
    
    elif provider == "azure":
        from langchain_openai import AzureChatOpenAI
        if not settings.AZURE_OPENAI_ENDPOINT or not settings.AZURE_OPENAI_API_KEY:
            raise ValueError("AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_API_KEY are required")
        return AzureChatOpenAI(
            azure_endpoint=settings.AZURE_OPENAI_ENDPOINT,
            api_key=settings.AZURE_OPENAI_API_KEY,
            api_version=settings.AZURE_OPENAI_API_VERSION,
            azure_deployment=settings.AZURE_OPENAI_DEPLOYMENT or settings.LLM_MODEL,
            model=settings.LLM_MODEL,
            max_tokens=settings.LLM_MAX_TOKENS
        )
    
    elif provider == "ollama":
        from langchain_ollama import ChatOllama
        return ChatOllama(
            model=settings.LLM_MODEL,
            base_url=settings.OLLAMA_BASE_URL,
            temperature=settings.LLM_TEMPERATURE
        )
    
    else:
        raise ValueError(f"Unknown LLM provider: {provider}")


@lru_cache
def get_embeddings():
    """
    Factory for embeddings - returns LangChain embeddings based on config.
    
    Supported providers: huggingface, openai, ollama
    """
    provider = settings.EMBEDDINGS_PROVIDER
    logger.info(f"Initializing embeddings provider: {provider}")
    
    if provider == "openai":
        from langchain_openai import OpenAIEmbeddings
        if not settings.OPENAI_API_KEY:
            raise ValueError("OPENAI_API_KEY is required for OpenAI embeddings")
        return OpenAIEmbeddings(
            model=settings.EMBEDDINGS_MODEL,
            api_key=settings.OPENAI_API_KEY,
            # Chunks are far below the model's limit, and counting tokens needs a download.
            check_embedding_ctx_length=False
        )
    
    elif provider == "huggingface":
        from langchain_community.embeddings import HuggingFaceEmbeddings
        return HuggingFaceEmbeddings(
            model_name=settings.EMBEDDINGS_MODEL,
            model_kwargs={"device": "cpu"},
            encode_kwargs={"normalize_embeddings": True}
        )
    
    elif provider == "ollama":
        from langchain_ollama import OllamaEmbeddings
        return OllamaEmbeddings(
            model=settings.EMBEDDINGS_MODEL,
            base_url=settings.OLLAMA_BASE_URL
        )
    
    else:
        raise ValueError(f"Unknown embeddings provider: {provider}")


def clear_provider_cache():
    """Clear cached provider instances (useful for testing or config changes)."""
    get_llm.cache_clear()
    get_embeddings.cache_clear()
    logger.info("Provider cache cleared")
