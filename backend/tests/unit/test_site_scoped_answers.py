"""
Chat answers must come from the right site, with everything that was retrieved.

These tests run the real FAISS store with a small deterministic embedding, and
check the prompt that reaches the language model.
"""
import hashlib
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from langchain_community.vectorstores import FAISS
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings

from app.config import Settings, settings
from app.config import settings
from app.database.vector_store import VectorStore
from app.services.rag_engine import RAGEngine

SITE_A = {"site_id": "site-a", "name": "A", "url": "https://a.example"}
SITE_B = {"site_id": "site-b", "name": "B", "url": "https://b.example"}


class WordEmbeddings(Embeddings):
    """Bag-of-words vectors, so texts that share words are close."""

    def embed_query(self, text):
        vector = np.zeros(256)
        for word in text.lower().replace("?", "").replace(".", "").split():
            vector[int(hashlib.md5(word.encode()).hexdigest(), 16) % 256] += 1
        return (vector / (np.linalg.norm(vector) or 1)).tolist()

    def embed_documents(self, texts):
        return [self.embed_query(text) for text in texts]


def page(url, text):
    return Document(page_content=text, metadata={"url": url, "source": url, "title": "Page"})


@pytest.fixture
def store(tmp_path):
    vs = VectorStore()
    vs.index_path = str(tmp_path / "index")
    vs.embeddings = WordEmbeddings()
    vs.vector_store = FAISS.from_texts(["Initial document"], vs.embeddings, metadatas=[{"source": "init"}])
    vs._initialized = True
    return vs


@pytest.fixture
def chat(store):
    """Return ask(...), which sends one message and returns the LLM prompts."""
    sites = [SITE_A, SITE_B]
    llm = SimpleNamespace(prompt=None, system=None)

    async def generate(prompt, system_prompt=None, **options):
        llm.prompt, llm.system, llm.options = prompt, system_prompt, options
        return "answer"

    async def generate_stream(prompt, system_prompt=None, **options):
        llm.prompt, llm.system, llm.options = prompt, system_prompt, options
        yield "answer"

    async def find_one(query):
        return next((s for s in sites if s["site_id"] == query["site_id"]), None)

    mongodb = MagicMock()
    mongodb.db.sites.find_one = find_one
    mongodb.db.sites.count_documents = AsyncMock(side_effect=lambda *a, **k: len(sites))
    mongodb.get_conversation_history = AsyncMock(return_value=[])
    mongodb.get_qa_for_rag = AsyncMock(return_value=[])
    mongodb.save_message = AsyncMock()

    async def ask(message, stream=False, **kwargs):
        if stream:
            async for _ in engine.chat_stream(message, "session", **kwargs):
                pass
        else:
            await engine.chat(message, "session", **kwargs)
        return llm

    with patch("app.services.rag_engine.get_ollama_service",
               return_value=SimpleNamespace(generate=generate, generate_stream=generate_stream)), \
         patch("app.services.rag_engine.get_vector_store", return_value=store), \
         patch("app.services.rag_engine.get_mongodb", AsyncMock(return_value=mongodb)):
        engine = RAGEngine()
        ask.sites, ask.llm = sites, llm
        yield ask


@pytest.mark.parametrize("stream", [False, True])
async def test_finds_pages_ranked_below_another_sites_pages(chat, store, stream):
    store.add_documents([page(f"https://a.example/{i}", "pricing") for i in range(60)])
    store.add_documents([page("https://b.example/pricing", "pricing for B is nine euros per month")])

    llm = await chat("pricing", stream=stream, site_id="site-b")

    assert "nine euros" in llm.prompt


@pytest.mark.parametrize("stream", [False, True])
async def test_unknown_site_never_reaches_the_model(chat, store, stream):
    store.add_documents([page("https://a.example/secret", "pricing is confidential")])

    with pytest.raises(Exception, match="(?i)site"):
        await chat("pricing", stream=stream, site_id="nope")

    assert chat.llm.prompt is None


@pytest.mark.parametrize("stream", [False, True])
async def test_missing_site_id_is_refused_when_there_are_several_sites(chat, store, stream):
    store.add_documents([page("https://a.example/secret", "pricing is confidential")])

    with pytest.raises(Exception, match="(?i)site"):
        await chat("pricing", stream=stream)

    assert chat.llm.prompt is None


async def test_missing_site_id_still_works_with_one_site(chat, store):
    chat.sites.remove(SITE_B)
    store.add_documents([page("https://a.example/pricing", "pricing is nine euros")])

    assert "nine euros" in (await chat("pricing")).prompt


@pytest.mark.parametrize("url", [
    "https://b.example.evil.test/pricing",
    "https://b.example@evil.test/pricing",
])
async def test_lookalike_addresses_are_not_part_of_the_site(chat, store, url):
    store.add_documents([page(url, "pricing planted by someone else")])

    assert "planted" not in (await chat("pricing", site_id="site-b")).prompt


@pytest.mark.parametrize("stream", [False, True])
async def test_uses_uploaded_documents_of_this_site_only(chat, store, stream):
    store.add_documents([
        page("doc://site-b/1", "returns policy thirty days"),
        page("doc://site-a/2", "returns policy of another customer"),
    ])

    llm = await chat("returns policy", stream=stream, site_id="site-b")

    assert "thirty days" in llm.prompt
    assert "another customer" not in llm.prompt


async def test_full_size_chunk_reaches_the_model_whole(chat, store):
    ending = "call 555-0100"
    chunk = ("contact " * 200)[: settings.CHUNK_SIZE - len(ending)] + ending
    assert len(chunk) == settings.CHUNK_SIZE
    store.add_documents([page("https://b.example/contact", chunk)])

    with patch.object(settings, "RAG_CONTEXT_CHUNK_MAX_CHARS",
                      Settings.model_fields["RAG_CONTEXT_CHUNK_MAX_CHARS"].default):
        llm = await chat("contact", site_id="site-b")

    assert ending in llm.prompt


async def test_model_is_told_not_to_invent_answers(chat):
    system = (await chat("refund", site_id="site-b")).system.lower()

    assert "only answer" in system
    assert "never make up" in system


def test_search_waits_for_a_running_index_update(store):
    """A search in the middle of an update saw vectors with no document and returned nothing."""
    store.add_documents([page("https://b.example/pricing", "pricing details")])
    halfway, results = threading.Event(), []
    docstore_class = type(store.vector_store.docstore)
    original_add = docstore_class.add

    def slow_add(*args, **kwargs):
        # The new vectors are already in the FAISS index here, but not their documents.
        halfway.set()
        searcher.join(timeout=0.5)
        return original_add(*args, **kwargs)

    def search():
        halfway.wait(timeout=5)
        results.extend(store.similarity_search_with_score("pricing", k=2))

    searcher = threading.Thread(target=search)
    searcher.start()
    with patch.object(docstore_class, "add", slow_add):
        store.add_documents([page("https://b.example/new", "pricing")])
    searcher.join(timeout=5)

    assert len(results) == 2


@pytest.mark.parametrize("stream", [False, True])
async def test_answers_follow_the_sites_behavior_settings(chat, stream):
    plain = await chat("hello", stream=stream, site_id="site-b")
    assert "Speak like a pirate" not in plain.system
    assert plain.options == {"temperature": settings.LLM_TEMPERATURE, "max_tokens": settings.LLM_MAX_TOKENS}

    behavior = {"system_prompt": "Speak like a pirate", "temperature": 0, "max_tokens": 80}
    chat.sites.append({"site_id": "site-p", "url": "https://p.example", "config": {"behavior": behavior}})
    pirate = await chat("hello", stream=stream, site_id="site-p")
    assert pirate.system.startswith("You are a helpful assistant")
    assert "Speak like a pirate" in pirate.system
    assert pirate.options == {"temperature": 0, "max_tokens": 80}
