"""Every vector store must behave the same, whichever VECTOR_STORE_PROVIDER is set."""
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings

from app.config import settings
from app.database import vector_store as vector_store_module
from app.database.vector_store import create_vector_store, embedding_model_suffix
from app.services import indexer as indexer_module
from app.services.indexer import IndexerService

WORDS = ["bread", "cake", "coffee", "price", "opening", "hours", "delivery"]


class WordEmbeddings(Embeddings):
    """Texts that share words are close. Vectors have length 1."""

    def __init__(self, extra_size=0):
        self.extra_size = extra_size

    def embed_query(self, text):
        vector = np.array([text.lower().count(word) for word in WORDS] + [0.1] + [0.0] * self.extra_size)
        return (vector / np.linalg.norm(vector)).tolist()

    def embed_documents(self, texts):
        return [self.embed_query(text) for text in texts]


class FakePineconeIndex:
    """Does what the Pinecone service does with the calls that the app makes."""

    def __init__(self, metric="cosine"):
        self.metric = metric
        self.namespaces = {}

    def upsert(self, vectors, namespace):
        assert len(vectors) <= 100
        for vector in vectors:
            assert vector["id"].isascii() and len(vector["id"]) <= 512
            assert None not in vector["metadata"].values()
            self.namespaces.setdefault(namespace, {})[vector["id"]] = vector

    def query(self, vector, top_k, namespace, filter, include_metadata):
        matches = []
        for stored in self.namespaces.get(namespace, {}).values():
            if filter and stored["metadata"].get("url") not in filter["url"]["$in"]:
                continue
            a, b = np.array(vector), np.array(stored["values"])
            score = float(((a - b) ** 2).sum()) if self.metric == "euclidean" else float(a @ b)
            matches.append(SimpleNamespace(score=score, metadata=stored["metadata"]))
        matches.sort(key=lambda match: match.score, reverse=self.metric != "euclidean")
        return SimpleNamespace(matches=matches[:top_k])

    def list(self, namespace, prefix=""):
        ids = sorted(id_ for id_ in self.namespaces.get(namespace, {}) if id_.startswith(prefix))
        for start in range(0, len(ids), 100):
            yield ids[start:start + 100]

    def fetch(self, ids, namespace):
        stored = self.namespaces[namespace]
        return SimpleNamespace(vectors={id_: SimpleNamespace(metadata=stored[id_]["metadata"]) for id_ in ids})

    def delete(self, namespace, ids=(), delete_all=False):
        if delete_all:
            del self.namespaces[namespace]
        for id_ in ids:
            del self.namespaces[namespace][id_]

    def describe_index_stats(self):
        return SimpleNamespace(namespaces={
            name: SimpleNamespace(vector_count=len(vectors)) for name, vectors in self.namespaces.items() if vectors
        })


@pytest.fixture
def open_store(tmp_path, monkeypatch):
    """Return a function that opens a provider's store as a newly started app would."""
    monkeypatch.setattr(settings, "FAISS_INDEX_PATH", str(tmp_path / "faiss" / "index"))
    monkeypatch.setattr(settings, "CHROMA_PERSIST_DIR", str(tmp_path / "chroma"))
    monkeypatch.setattr(settings, "QDRANT_URL", "http://qdrant.test")
    monkeypatch.setattr(settings, "PINECONE_API_KEY", "key")
    monkeypatch.setattr(settings, "PINECONE_INDEX", "sitechat")
    embeddings = SimpleNamespace(model=WordEmbeddings())
    monkeypatch.setattr(vector_store_module, "get_embeddings", lambda: embeddings.model)
    qdrant = []
    pinecone = {}

    def open_(provider, model=None):
        if model:
            embeddings.model = model
        if provider == "chroma":
            pytest.importorskip("chromadb")
        elif provider == "qdrant":
            client_class = pytest.importorskip("qdrant_client").QdrantClient
            if not qdrant:
                qdrant.append(client_class(":memory:"))
                monkeypatch.setattr("qdrant_client.QdrantClient", lambda **_: qdrant[0])
        elif provider.startswith("pinecone"):
            metric = provider.partition("-")[2] or "cosine"
            index = pinecone.setdefault(metric, FakePineconeIndex(metric))
            client = SimpleNamespace(
                has_index=lambda name: name == "sitechat",
                describe_index=lambda name: SimpleNamespace(dimension=len(WORDS) + 1, metric=metric, host="host"),
                Index=lambda host: index,
            )
            monkeypatch.setitem(sys.modules, "pinecone", SimpleNamespace(Pinecone=lambda api_key: client))
        monkeypatch.setattr(settings, "VECTOR_STORE_PROVIDER", provider.partition("-")[0])
        store = create_vector_store()
        store.initialize()
        return store

    return open_


@pytest.fixture(params=["faiss", "chroma", "qdrant", "pinecone", "pinecone-euclidean"])
def provider(request):
    return request.param


@pytest.fixture
def store(open_store, provider):
    return open_store(provider)


def chunk(url, text, **metadata):
    return Document(page_content=text, metadata={"url": url, "title": "Page", **metadata})


def texts(store, query="bread", k=10):
    return {doc.page_content for doc, _ in store.similarity_search_with_score(query, k=k)} - {"Initial document"}


def test_the_nearest_document_comes_first_with_its_distance(store):
    store.add_documents([chunk("https://a/1", "coffee"), chunk("https://a/2", "bread", chunk_index=3)])
    (doc, near), (_, far) = store.similarity_search_with_score("bread", k=2)
    assert doc.page_content == "bread"
    assert doc.metadata == {"url": "https://a/2", "title": "Page", "chunk_index": 3}
    assert near == pytest.approx(0, abs=1e-3)
    query, other = (np.array(WordEmbeddings().embed_query(text)) for text in ("bread", "coffee"))
    if store.get_collection_stats()["count"] == 2:
        assert far == pytest.approx(((query - other) ** 2).sum(), abs=1e-3)


def test_a_new_version_of_a_page_replaces_the_old_one(store):
    store.replace_page("https://a/", [chunk("https://a/", f"bread price {i}") for i in range(3)])
    store.replace_page("https://a/b", [chunk("https://a/b", "cake")])
    store.replace_page("https://a/", [chunk("https://a/", "bread price new")])
    assert texts(store) == {"bread price new", "cake"}


@pytest.mark.parametrize("url", [
    "https://a/1", "https://a/ü?q=50%25&x=y", "https://a/1#top", "https://a/" + "long/" * 200, "doc://site/1",
])
def test_deleting_a_page_leaves_the_others(store, url):
    others = {"https://a/", "https://a/10", "https://a/1/2", "https://a/" + "long/" * 201}
    for page in others | {url}:
        store.replace_page(page, [chunk(page, page), chunk(page, page + " more")])
    assert store.get_urls() == others | {url}
    assert store.delete_page(url) == 2
    assert store.delete_page(url) == 0
    assert store.get_urls() == others


def test_a_small_site_is_found_among_many_nearer_documents(store):
    store.add_documents([chunk(f"https://big/{i}", "bread") for i in range(250)])
    store.add_documents([chunk("https://small/1", "coffee"), chunk("https://small/2", "coffee bread")])

    def accept(doc):
        return doc.metadata.get("url", "").startswith("https://small/")

    found = store.similarity_search_with_score("bread", k=3, accept=accept)
    assert [doc.metadata["url"] for doc, _ in found] == ["https://small/2", "https://small/1"]
    store.delete_page("https://small/2")
    assert len(store.similarity_search_with_score("bread", k=3, accept=accept)) == 1
    assert store.similarity_search_with_score("bread", k=3, accept=lambda doc: False) == []


def test_the_content_is_still_there_after_a_restart(open_store, provider):
    if provider == "qdrant":
        pytest.importorskip("qdrant_client")
    open_store(provider).replace_page("https://a/", [chunk("https://a/", "bread")])
    assert texts(open_store(provider)) == {"bread"}


def test_clearing_leaves_a_store_that_works(store):
    empty = store.get_collection_stats()["count"]
    store.clear_collection()
    store.add_documents([chunk("https://a/", "bread")])
    assert store.get_collection_stats()["count"] == empty + 1
    store.clear_collection()
    assert store.get_urls() == set() and texts(store) == set()
    assert store.get_collection_stats()["count"] == empty


def test_empty_metadata_values_are_accepted(store):
    store.add_documents([chunk("https://a/", "bread", author=None)])
    assert texts(store) == {"bread"}


def test_another_embedding_model_has_its_own_content(open_store, provider, monkeypatch):
    size = 0 if provider.startswith("pinecone") else 5  # A Pinecone index has one vector size.
    open_store(provider).replace_page("https://a/", [chunk("https://a/", "bread")])
    monkeypatch.setattr(settings, "EMBEDDINGS_PROVIDER", "openai")
    monkeypatch.setattr(settings, "EMBEDDINGS_MODEL", "text-embedding-3-small")
    other = open_store(provider, WordEmbeddings(size))
    assert other.get_urls() == set()
    other.replace_page("https://a/", [chunk("https://a/", "bread from the other model")])
    monkeypatch.setattr(settings, "EMBEDDINGS_PROVIDER", "huggingface")
    monkeypatch.setattr(settings, "EMBEDDINGS_MODEL", "all-MiniLM-L6-v2")
    assert texts(open_store(provider, WordEmbeddings())) == {"bread"}


def test_a_pinecone_index_of_another_size_is_refused(open_store):
    with pytest.raises(ValueError, match="vectors of size 8, but .* size 13"):
        open_store("pinecone", WordEmbeddings(5))


def test_a_pinecone_index_that_does_not_exist_is_named(open_store, monkeypatch):
    monkeypatch.setattr(settings, "PINECONE_INDEX", "typo")
    with pytest.raises(ValueError, match="no index named typo.* 8 dimensions"):
        open_store("pinecone")


@pytest.mark.parametrize("provider, setting", [
    ("qdrant", "QDRANT_URL"), ("pinecone", "PINECONE_API_KEY"), ("pinecone", "PINECONE_INDEX"),
])
def test_a_missing_setting_is_named(open_store, monkeypatch, provider, setting):
    monkeypatch.setattr(settings, setting, None)
    with pytest.raises(ValueError, match=setting):
        open_store(provider)


@pytest.mark.parametrize("model", ["all-MiniLM-L6-v2", "sentence-transformers/all-MiniLM-L6-v2"])
def test_the_default_model_keeps_the_existing_names(monkeypatch, model):
    monkeypatch.setattr(settings, "EMBEDDINGS_MODEL", model)
    assert embedding_model_suffix() == ""


def test_an_index_in_the_old_folder_is_still_used(open_store, monkeypatch, tmp_path):
    new_path = settings.FAISS_INDEX_PATH
    monkeypatch.setattr(settings, "FAISS_INDEX_PATH", str(tmp_path / "chroma" / "faiss_index"))
    open_store("faiss").replace_page("https://a/", [chunk("https://a/", "bread")])
    monkeypatch.setattr(settings, "FAISS_INDEX_PATH", new_path)
    assert texts(open_store("faiss")) == {"bread"}


@pytest.fixture
def pages(store, monkeypatch):
    """The saved pages in the database, by URL."""
    saved = {}

    async def save_page(url, **page):
        saved[url] = {"url": url, **page}

    async def get_page(url):
        return saved.get(url)

    async def get_page_urls():
        return list(saved)

    mongodb = SimpleNamespace(save_page=save_page, get_page=get_page, get_page_urls=get_page_urls)
    monkeypatch.setattr(indexer_module, "get_mongodb", AsyncMock(return_value=mongodb))
    monkeypatch.setattr(indexer_module, "get_vector_store", lambda: store)
    return saved


async def test_an_empty_index_is_made_again_from_the_full_text(store, pages):
    content = "bread and cake. " * 200 + "The last sentence is about delivery."
    await IndexerService().index_pages([{"url": "https://a/", "title": "A", "content": content}])
    before = texts(store, k=50)
    store.clear_collection()
    await IndexerService().rebuild_if_empty()
    assert texts(store, k=50) == before
    assert any("delivery" in text for text in before)


async def test_pages_without_full_text_keep_their_content(store, pages):
    """Earlier versions saved only the first 1000 characters."""
    pages["https://a/"] = {"url": "https://a/", "title": "A", "content": "b" * 1000}
    pages["https://b/"] = {"url": "https://b/", "title": "B", "content": "cake is what this short page is about, and nothing is left out."}
    store.replace_page("https://a/", [chunk("https://a/", "bread, the whole page")])
    stats = await IndexerService().reindex_all()
    assert (stats["indexed_pages"], stats["pages_without_text"]) == (1, 1)
    assert "bread, the whole page" in texts(store)
    assert store.get_urls() == {"https://a/", "https://b/"}
