"""
Vector stores in a database: Chroma, Qdrant and Pinecone.

Each needs its own package, which is imported only when the store is used.
"""
import hashlib
import time
import uuid
from abc import abstractmethod
from typing import Callable, Iterator, List, Optional, Sequence, Set, Tuple
from urllib.parse import quote, unquote
import numpy as np
from langchain_core.documents import Document

from app.config import settings
from app.database.vector_store import BaseVectorStore, embedding_model_suffix


def _batches(items: Sequence, size: int) -> Iterator[Sequence]:
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _metadata(document: Document) -> dict:
    """The document's metadata without empty values, which some databases refuse."""
    return {key: value for key, value in document.metadata.items() if value is not None}


def _distance(cosine_similarity: float) -> float:
    """The squared distance between two vectors of length 1."""
    return 2 - 2 * cosine_similarity


class DatabaseVectorStore(BaseVectorStore):
    """What the vector stores in a database have in common."""
    
    MAX_URLS_PER_SEARCH = 1000
    URL_CACHE_SECONDS = 60
    
    def __init__(self):
        super().__init__()
        self._cached_urls: Optional[Tuple[float, Set[str]]] = None
    
    @abstractmethod
    def _nearest(
        self, embedding: List[float], k: int, urls: Optional[Sequence[str]] = None
    ) -> List[Tuple[Document, float]]:
        """Return the k nearest documents with their scores, of these pages only if `urls` is given."""
    
    def _changed(self) -> None:
        self._cached_urls = None
    
    def _search_accepted(
        self, embedding: List[float], k: int, accept: Callable[[Document], bool]
    ) -> List[Tuple[Document, float]]:
        found = self._nearest(embedding, k * 4)
        accepted = [(doc, score) for doc, score in found if accept(doc)]
        if len(accepted) >= k or self._count() <= k * 4:
            return accepted[:k]
        
        # Other sites' pages are nearer, so search the accepted pages only.
        urls = [
            url for url in self._recent_urls()
            if accept(Document(page_content="", metadata={"url": url}))
        ]
        results = []
        for batch in _batches(urls, self.MAX_URLS_PER_SEARCH):
            results.extend(self._nearest(embedding, k, batch))
        return sorted(results, key=lambda result: result[1])[:k]
    
    def _recent_urls(self) -> Set[str]:
        """The stored URLs. Changes that another process made can be missing for a minute."""
        now = time.monotonic()
        if self._cached_urls is None or now - self._cached_urls[0] > self.URL_CACHE_SECONDS:
            self._cached_urls = (now, self._urls())
        return self._cached_urls[1]
    
    def _embed(self, documents: List[Document]) -> List[List[float]]:
        return self.embeddings.embed_documents([doc.page_content for doc in documents])
    
    def _vector_size(self) -> int:
        return len(self.embeddings.embed_query("size"))
    
    def _check_vector_size(self, stored: int) -> None:
        size = self._vector_size()
        if stored != size:
            raise ValueError(
                f"{self.name} stores vectors of size {stored}, but the embedding model "
                f"{settings.EMBEDDINGS_MODEL} makes vectors of size {size}. "
                "Use another index or collection for this model."
            )


class ChromaVectorStore(DatabaseVectorStore):
    """Vector store in a local Chroma database."""
    
    BATCH_SIZE = 1000
    
    @property
    def name(self) -> str:
        return settings.CHROMA_COLLECTION_NAME + embedding_model_suffix()
    
    def _open(self) -> None:
        import chromadb
        self._client = chromadb.PersistentClient(
            path=settings.CHROMA_PERSIST_DIR,
            settings=chromadb.Settings(anonymized_telemetry=False)
        )
        self._open_collection()
    
    def _open_collection(self) -> None:
        # The app makes the vectors itself. "l2" is the squared distance.
        self._collection = self._client.get_or_create_collection(
            self.name, embedding_function=None, configuration={"hnsw": {"space": "l2"}}
        )
    
    def _add(self, documents: List[Document]) -> List[str]:
        ids = [str(uuid.uuid4()) for _ in documents]
        for batch in _batches(list(zip(ids, documents, self._embed(documents))), self.BATCH_SIZE):
            self._collection.add(
                ids=[id_ for id_, _, _ in batch],
                documents=[doc.page_content for _, doc, _ in batch],
                metadatas=[_metadata(doc) for _, doc, _ in batch],
                embeddings=[vector for _, _, vector in batch]
            )
        return ids
    
    def _nearest(
        self, embedding: List[float], k: int, urls: Optional[Sequence[str]] = None
    ) -> List[Tuple[Document, float]]:
        if urls:
            return self._nearest_of_pages(embedding, k, urls)
        found = self._collection.query(
            query_embeddings=[embedding],
            n_results=k,
            include=["documents", "metadatas", "distances"]
        )
        return [
            (Document(page_content=text, metadata=dict(metadata or {})), distance)
            for text, metadata, distance in zip(
                found["documents"][0], found["metadatas"][0], found["distances"][0]
            )
        ]
    
    def _nearest_of_pages(
        self, embedding: List[float], k: int, urls: Sequence[str]
    ) -> List[Tuple[Document, float]]:
        # Chroma's own filtered search can miss documents, so compare with all of them.
        stored = self._collection.get(
            where={"url": {"$in": list(urls)}}, include=["documents", "metadatas", "embeddings"]
        )
        if not stored["ids"]:
            return []
        distances = ((np.asarray(stored["embeddings"]) - np.asarray(embedding)) ** 2).sum(axis=1)
        return [
            (Document(page_content=stored["documents"][i], metadata=dict(stored["metadatas"][i])), float(distances[i]))
            for i in np.argsort(distances)[:k]
        ]
    
    def _ids_of_url(self, url: str) -> List[str]:
        return self._collection.get(where={"url": url}, include=[])["ids"]
    
    def _delete(self, ids: List[str]) -> None:
        for batch in _batches(ids, self.BATCH_SIZE):
            self._collection.delete(ids=list(batch))
    
    def _urls(self) -> Set[str]:
        stored = self._collection.get(include=["metadatas"])["metadatas"]
        return {metadata["url"] for metadata in stored if metadata and "url" in metadata}
    
    def _clear(self) -> None:
        self._client.delete_collection(self.name)
        self._open_collection()
    
    def _count(self) -> int:
        return self._collection.count()


class QdrantVectorStore(DatabaseVectorStore):
    """Vector store in a Qdrant server."""
    
    BATCH_SIZE = 100
    TIMEOUT_SECONDS = 30
    
    @property
    def name(self) -> str:
        return settings.QDRANT_COLLECTION + embedding_model_suffix()
    
    def _open(self) -> None:
        if not settings.QDRANT_URL:
            raise ValueError("QDRANT_URL is required for the Qdrant vector store")
        from qdrant_client import QdrantClient
        self._client = QdrantClient(
            url=settings.QDRANT_URL,
            api_key=settings.QDRANT_API_KEY,
            timeout=self.TIMEOUT_SECONDS
        )
        if self._client.collection_exists(self.name):
            self._check_vector_size(self._client.get_collection(self.name).config.params.vectors.size)
        else:
            self._create_collection()
    
    def _create_collection(self) -> None:
        from qdrant_client import models
        self._client.create_collection(
            self.name,
            vectors_config=models.VectorParams(size=self._vector_size(), distance=models.Distance.COSINE)
        )
        self._client.create_payload_index(self.name, "metadata.url", models.PayloadSchemaType.KEYWORD)
    
    @staticmethod
    def _url_filter(urls: Sequence[str]):
        from qdrant_client import models
        return models.Filter(must=[
            models.FieldCondition(key="metadata.url", match=models.MatchAny(any=list(urls)))
        ])
    
    def _add(self, documents: List[Document]) -> List[str]:
        from qdrant_client import models
        points = [
            models.PointStruct(
                id=str(uuid.uuid4()),
                vector=vector,
                payload={"page_content": doc.page_content, "metadata": _metadata(doc)}
            )
            for doc, vector in zip(documents, self._embed(documents))
        ]
        for batch in _batches(points, self.BATCH_SIZE):
            self._client.upsert(self.name, points=batch, wait=True)
        return [point.id for point in points]
    
    def _nearest(
        self, embedding: List[float], k: int, urls: Optional[Sequence[str]] = None
    ) -> List[Tuple[Document, float]]:
        found = self._client.query_points(
            self.name,
            query=embedding,
            limit=k,
            query_filter=self._url_filter(urls) if urls else None,
            with_payload=True
        ).points
        return [
            (Document(**point.payload), _distance(point.score))
            for point in found
        ]
    
    def _scroll(self, **options) -> Iterator:
        offset = None
        while True:
            points, offset = self._client.scroll(self.name, limit=1000, offset=offset, **options)
            yield from points
            if offset is None:
                return
    
    def _ids_of_url(self, url: str) -> List[str]:
        return [point.id for point in self._scroll(scroll_filter=self._url_filter([url]), with_payload=False)]
    
    def _delete(self, ids: List[str]) -> None:
        self._client.delete(self.name, points_selector=ids, wait=True)
    
    def _urls(self) -> Set[str]:
        stored = self._scroll(with_payload=["metadata.url"])
        return {point.payload["metadata"]["url"] for point in stored if point.payload.get("metadata")}
    
    def _clear(self) -> None:
        self._client.delete_collection(self.name)
        self._create_collection()
    
    def _count(self) -> int:
        return self._client.count(self.name, exact=True).count


class PineconeVectorStore(DatabaseVectorStore):
    """
    Vector store in a serverless Pinecone index, which must already exist.

    Pinecone lists vectors only by the start of their id, so each id starts with
    the page's URL: "<url>#<random>", where a "#" in the URL is escaped.
    """
    
    BATCH_SIZE = 100
    MAX_ID_URL_LENGTH = 450  # Pinecone allows 512 characters for the whole id.
    
    @property
    def name(self) -> str:
        return f"{settings.PINECONE_INDEX}/{self._namespace}"
    
    @property
    def _namespace(self) -> str:
        return "default" + embedding_model_suffix()
    
    def _open(self) -> None:
        if not settings.PINECONE_API_KEY or not settings.PINECONE_INDEX:
            raise ValueError("PINECONE_API_KEY and PINECONE_INDEX are required for the Pinecone vector store")
        from pinecone import Pinecone
        client = Pinecone(api_key=settings.PINECONE_API_KEY)
        if not client.has_index(settings.PINECONE_INDEX):
            raise ValueError(
                f"Pinecone has no index named {settings.PINECONE_INDEX}. Create a serverless index "
                f"with {self._vector_size()} dimensions and the cosine metric."
            )
        description = client.describe_index(settings.PINECONE_INDEX)
        self._check_vector_size(description.dimension)
        self._metric = description.metric
        self._index = client.Index(host=description.host)
    
    @classmethod
    def _id_prefix(cls, url: str) -> str:
        escaped = quote(url, safe=":/?&=")
        if len(escaped) > cls.MAX_ID_URL_LENGTH:
            escaped = "sha256-" + hashlib.sha256(url.encode()).hexdigest()
        return f"{escaped}#"
    
    def _add(self, documents: List[Document]) -> List[str]:
        vectors = [
            {
                "id": self._id_prefix(doc.metadata.get("url") or "") + uuid.uuid4().hex,
                "values": vector,
                "metadata": {**_metadata(doc), "text": doc.page_content}
            }
            for doc, vector in zip(documents, self._embed(documents))
        ]
        for batch in _batches(vectors, self.BATCH_SIZE):
            self._index.upsert(vectors=batch, namespace=self._namespace)
        return [vector["id"] for vector in vectors]
    
    def _nearest(
        self, embedding: List[float], k: int, urls: Optional[Sequence[str]] = None
    ) -> List[Tuple[Document, float]]:
        found = self._index.query(
            vector=embedding,
            top_k=k,
            namespace=self._namespace,
            filter={"url": {"$in": list(urls)}} if urls else None,
            include_metadata=True
        ).matches
        results = []
        for match in found:
            metadata = dict(match.metadata)
            text = metadata.pop("text")
            # A "euclidean" index already gives the squared distance.
            score = match.score if self._metric == "euclidean" else _distance(match.score)
            results.append((Document(page_content=text, metadata=metadata), score))
        return results
    
    def _list_ids(self, prefix: Optional[str] = None) -> List[str]:
        options = {"prefix": prefix} if prefix else {}
        return [id_ for page in self._index.list(namespace=self._namespace, **options) for id_ in page]
    
    def _ids_of_url(self, url: str) -> List[str]:
        return self._list_ids(self._id_prefix(url))
    
    def _delete(self, ids: List[str]) -> None:
        for batch in _batches(ids, self.BATCH_SIZE):
            self._index.delete(ids=list(batch), namespace=self._namespace)
    
    def _urls(self) -> Set[str]:
        one_id_per_page = {id_.partition("#")[0]: id_ for id_ in self._list_ids()}
        urls = {unquote(page) for page in one_id_per_page if not page.startswith("sha256-")}
        # Only the metadata has the URL if it is too long for the id.
        long = [id_ for page, id_ in one_id_per_page.items() if page.startswith("sha256-")]
        for batch in _batches(long, self.BATCH_SIZE):
            stored = self._index.fetch(ids=list(batch), namespace=self._namespace).vectors
            urls.update(vector.metadata["url"] for vector in stored.values())
        return urls - {""}
    
    def _clear(self) -> None:
        # Deleting everything fails if the namespace does not exist, which means that it is empty.
        if self._count():
            self._index.delete(delete_all=True, namespace=self._namespace)
    
    def _count(self) -> int:
        namespace = self._index.describe_index_stats().namespaces.get(self._namespace)
        return namespace.vector_count if namespace else 0
