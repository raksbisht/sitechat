"""
Providers module - Factory pattern for swappable components.

LangChain components (LLM, Embeddings) use factory functions.
The vector stores are in app/database.
Custom providers (Database, Storage, Cache) use abstract base classes.
"""
from .factory import get_llm, get_embeddings

__all__ = ["get_llm", "get_embeddings"]
