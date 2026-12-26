"""
Vector store operations.

`VectorStore` keeps the index in local FAISS files. The other databases are in
`vector_backends.py`. `VECTOR_STORE_PROVIDER` selects one of them, and
`EMBEDDINGS_PROVIDER` and `EMBEDDINGS_MODEL` select the model that turns text into vectors.
"""
import os
import re
import shutil
import threading
from abc import ABC, abstractmethod
from typing import Callable, Dict, List, Optional, Set, Tuple
from langchain_community.vectorstores import FAISS
from langchain_core.documents import Document
from loguru import logger

from app.config import settings
from app.providers.factory import get_embeddings


def embedding_model_suffix() -> str:
    """
    Return the suffix that keeps each embedding model's vectors apart, because vectors
    of different models cannot be compared. The default model has none.
    """
    provider, model = settings.EMBEDDINGS_PROVIDER, settings.EMBEDDINGS_MODEL
    if provider == "huggingface" and model.removeprefix("sentence-transformers/") == "all-MiniLM-L6-v2":
        return ""
    return "-" + re.sub(r"[^a-z0-9]+", "-", f"{provider}-{model}".lower()).strip("-")


class BaseVectorStore(ABC):
    """
    What every vector store offers to the rest of the app.

    Search scores are squared distances between vectors of length 1: 0 is the same
    text, and higher is less similar. Each subclass converts to this scale.
    """
    
    def __init__(self):
        self.embeddings = None
        self._initialized = False
        # FAISS and the embedding model are not safe to use while another thread changes or uses them.
        self.lock = threading.RLock()
    
    # The caller of these methods holds the lock.
    
    @abstractmethod
    def _open(self) -> None:
        """Connect to the store, creating it if needed."""
    
    @abstractmethod
    def _add(self, documents: List[Document]) -> List[str]:
        """Store the documents and return their ids."""
    
    @abstractmethod
    def _nearest(self, embedding: List[float], k: int) -> List[Tuple[Document, float]]:
        """Return the k nearest documents with their scores, nearest first."""
    
    @abstractmethod
    def _search_accepted(
        self, embedding: List[float], k: int, accept: Callable[[Document], bool]
    ) -> List[Tuple[Document, float]]:
        """Return the k nearest accepted documents."""
    
    @abstractmethod
    def _ids_of_url(self, url: str) -> List[str]:
        """Return the ids of the page's documents."""
    
    @abstractmethod
    def _delete(self, ids: List[str]) -> None:
        """Delete the documents with these ids."""
    
    @abstractmethod
    def _urls(self) -> Set[str]:
        """Return the URL of every stored document."""
    
    @abstractmethod
    def _clear(self) -> None:
        """Delete all documents."""
    
    @abstractmethod
    def _count(self) -> int:
        """Return the number of stored documents."""
    
    @property
    @abstractmethod
    def name(self) -> str:
        """The name of the index or collection."""
    
    def _changed(self) -> None:
        """Called after each change."""
    
    def initialize(self):
        """Load the embedding model and open the store."""
        if self._initialized:
            return
        
        try:
            logger.info("Loading embedding model...")
            self.embeddings = get_embeddings()
            self._open()
            self._initialized = True
            logger.info(f"Vector store initialized: {self.name}")
        except Exception as e:
            logger.error(
                f"Could not open the {settings.VECTOR_STORE_PROVIDER} vector store with the embedding model "
                f"{settings.EMBEDDINGS_MODEL} from {settings.EMBEDDINGS_PROVIDER}: {e}"
            )
            raise
    
    def add_documents(self, documents: List[Document]) -> List[str]:
        """Add documents to the vector store."""
        self.initialize()
        if not documents:
            return []
        
        with self.lock:
            ids = self._add(documents)
            self._changed()
        
        logger.info(f"Added {len(documents)} documents to vector store")
        return ids
    
    def similarity_search(self, query: str, k: int = None, filter: Dict = None) -> List[Document]:
        """Search for similar documents."""
        return [doc for doc, _ in self.similarity_search_with_score(query, k=k, filter=filter)]
    
    def similarity_search_with_score(
        self,
        query: str,
        k: int = None,
        filter: Dict = None,
        accept: Callable[[Document], bool] = None
    ) -> List[Tuple[Document, float]]:
        """
        Search for similar documents with their scores, nearest first.

        With `accept`, which may look only at a document's URL, the result has k
        accepted documents, or all of them if there are fewer. `filter` drops
        documents with other metadata from the result.
        """
        self.initialize()
        k = k or settings.RETRIEVAL_K
        
        with self.lock:
            embedding = self.embeddings.embed_query(query)
            if accept:
                results = self._search_accepted(embedding, k, accept)
            else:
                results = self._nearest(embedding, k)
        
        if filter:
            results = [
                (doc, score) for doc, score in results
                if all(doc.metadata.get(key) == value for key, value in filter.items())
            ]
        return results
    
    def replace_page(self, url: str, documents: List[Document]) -> None:
        """Store these documents as the page's only content, in place of any earlier version."""
        self.initialize()
        with self.lock:
            old_ids = self._ids_of_url(url)
            self._add(documents)
            if old_ids:
                self._delete(old_ids)
            self._changed()
        
        logger.info(f"Stored {len(documents)} documents for {url}, replacing {len(old_ids)}")
    
    def delete_page(self, url: str) -> int:
        """Delete the page's documents. Returns how many were deleted."""
        self.initialize()
        with self.lock:
            ids = self._ids_of_url(url)
            if ids:
                self._delete(ids)
                self._changed()
        
        logger.info(f"Deleted {len(ids)} documents of {url}")
        return len(ids)
    
    def get_urls(self) -> Set[str]:
        """Return the URL of every page and uploaded document in the store."""
        self.initialize()
        with self.lock:
            return self._urls()
    
    def clear_collection(self):
        """Clear all documents from the collection."""
        self.initialize()
        with self.lock:
            self._clear()
            self._changed()
        logger.info("Cleared vector store collection")
    
    def get_collection_stats(self) -> Dict:
        """Get statistics about the collection."""
        self.initialize()
        with self.lock:
            return {"name": self.name, "count": self._count()}


class VectorStore(BaseVectorStore):
    """Vector store in local FAISS files."""
    
    def __init__(self):
        super().__init__()
        self.vector_store = None
        self.index_path = self._default_index_path() + embedding_model_suffix()
    
    @staticmethod
    def _default_index_path() -> str:
        """Return FAISS_INDEX_PATH, or the folder that earlier versions used if only that one has an index."""
        old_path = os.path.join(settings.CHROMA_PERSIST_DIR, "faiss_index")
        if os.path.exists(old_path) and not os.path.exists(settings.FAISS_INDEX_PATH):
            return old_path
        return settings.FAISS_INDEX_PATH
    
    @property
    def name(self) -> str:
        return os.path.basename(self.index_path)
    
    def _open(self) -> None:
        if os.path.exists(self.index_path):
            logger.info("Loading existing FAISS index...")
            self.vector_store = FAISS.load_local(
                self.index_path,
                self.embeddings,
                allow_dangerous_deserialization=True
            )
        else:
            logger.info("Creating new FAISS index...")
            self._clear()
            self._changed()
    
    def _changed(self) -> None:
        """Save the index to disk."""
        os.makedirs(self.index_path, exist_ok=True)
        self.vector_store.save_local(self.index_path)
    
    def _add(self, documents: List[Document]) -> List[str]:
        return self.vector_store.add_documents(documents)
    
    def _nearest(self, embedding: List[float], k: int) -> List[Tuple[Document, float]]:
        return self.vector_store.similarity_search_with_score_by_vector(embedding, k=k)
    
    def _search_accepted(
        self, embedding: List[float], k: int, accept: Callable[[Document], bool]
    ) -> List[Tuple[Document, float]]:
        # FAISS cannot filter, so the search widens until it finds enough.
        fetch = k * 4
        while True:
            results = [(doc, score) for doc, score in self._nearest(embedding, fetch) if accept(doc)]
            if len(results) >= k or fetch >= self._count():
                return results[:k]
            fetch *= 4
    
    def _urls_by_id(self) -> Dict[str, Optional[str]]:
        docstore = self.vector_store.docstore
        return {
            id_: docstore.search(id_).metadata.get("url")
            for id_ in self.vector_store.index_to_docstore_id.values()
        }
    
    def _ids_of_url(self, url: str) -> List[str]:
        return [id_ for id_, stored_url in self._urls_by_id().items() if stored_url == url]
    
    def _delete(self, ids: List[str]) -> None:
        self.vector_store.delete(ids)
    
    def _urls(self) -> Set[str]:
        return set(self._urls_by_id().values()) - {None}
    
    def _clear(self) -> None:
        shutil.rmtree(self.index_path, ignore_errors=True)
        # FAISS needs a document to create an index.
        self.vector_store = FAISS.from_texts(
            ["Initial document"],
            self.embeddings,
            metadatas=[{"source": "init"}]
        )
    
    def _count(self) -> int:
        return self.vector_store.index.ntotal


def create_vector_store() -> BaseVectorStore:
    """Return the store that VECTOR_STORE_PROVIDER names, not yet opened."""
    provider = settings.VECTOR_STORE_PROVIDER
    if provider == "faiss":
        return VectorStore()
    
    from app.database import vector_backends
    if provider == "chroma":
        return vector_backends.ChromaVectorStore()
    if provider == "qdrant":
        return vector_backends.QdrantVectorStore()
    if provider == "pinecone":
        return vector_backends.PineconeVectorStore()
    raise ValueError(f"Unknown vector store provider: {provider}")


# Singleton instance
_vector_store: Optional[BaseVectorStore] = None


def get_vector_store() -> BaseVectorStore:
    """Get or create the vector store instance."""
    global _vector_store
    if _vector_store is None:
        store = create_vector_store()
        store.initialize()
        _vector_store = store
    return _vector_store
