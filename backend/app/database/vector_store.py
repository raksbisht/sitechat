"""
Vector store operations using FAISS.
"""
import os
import pickle
import threading
from typing import Callable, Dict, List, Optional, Set
from langchain_community.vectorstores import FAISS
from langchain_community.embeddings import HuggingFaceEmbeddings
from langchain_core.documents import Document
from loguru import logger

from app.config import settings


class VectorStore:
    """FAISS vector store with HuggingFace embeddings."""
    
    def __init__(self):
        self.embeddings = None
        self.vector_store = None
        self._initialized = False
        # FAISS and the embedding model are not safe to use while another thread changes or uses them.
        self.lock = threading.RLock()
        self.index_path = os.path.join(settings.CHROMA_PERSIST_DIR, "faiss_index")
    
    def initialize(self):
        """Initialize the vector store and embeddings."""
        if self._initialized:
            return
        
        try:
            # Create directories
            os.makedirs(settings.CHROMA_PERSIST_DIR, exist_ok=True)
            
            # Initialize embeddings (HuggingFace - runs locally)
            logger.info("Loading embedding model...")
            self.embeddings = HuggingFaceEmbeddings(
                model_name="sentence-transformers/all-MiniLM-L6-v2",
                model_kwargs={'device': 'cpu'},
                encode_kwargs={'normalize_embeddings': True}
            )
            
            # Try to load existing index
            if os.path.exists(self.index_path):
                logger.info("Loading existing FAISS index...")
                self.vector_store = FAISS.load_local(
                    self.index_path,
                    self.embeddings,
                    allow_dangerous_deserialization=True
                )
            else:
                logger.info("Creating new FAISS index...")
                # Create empty index with a dummy document
                self.vector_store = FAISS.from_texts(
                    ["Initial document"],
                    self.embeddings,
                    metadatas=[{"source": "init"}]
                )
                self._save_index()
            
            self._initialized = True
            logger.info("Vector store initialized successfully")
            
        except Exception as e:
            logger.error(f"Failed to initialize vector store: {e}")
            raise
    
    def _save_index(self):
        """Save the FAISS index to disk."""
        if self.vector_store:
            self.vector_store.save_local(self.index_path)
    
    def add_documents(self, documents: List[Document]) -> List[str]:
        """Add documents to the vector store."""
        if not self._initialized:
            self.initialize()
        
        try:
            if not documents:
                return []
            
            with self.lock:
                # Add documents
                ids = self.vector_store.add_documents(documents)
                
                # Save to disk
                self._save_index()
            
            logger.info(f"Added {len(documents)} documents to vector store")
            return ids
        except Exception as e:
            logger.error(f"Failed to add documents: {e}")
            raise
    
    def similarity_search(
        self,
        query: str,
        k: int = None,
        filter: Dict = None
    ) -> List[Document]:
        """Search for similar documents."""
        if not self._initialized:
            self.initialize()
        
        k = k or settings.RETRIEVAL_K
        
        try:
            # FAISS doesn't support filtering directly, so we fetch more and filter
            with self.lock:
                results = self.vector_store.similarity_search(query, k=k)
            
            # Apply filter if provided
            if filter:
                results = [
                    doc for doc in results
                    if all(doc.metadata.get(key) == value for key, value in filter.items())
                ]
            
            return results
        except Exception as e:
            logger.error(f"Similarity search failed: {e}")
            return []
    
    def similarity_search_with_score(
        self,
        query: str,
        k: int = None,
        filter: Dict = None,
        accept: Callable[[Document], bool] = None
    ) -> List[tuple]:
        """
        Search for similar documents with relevance scores.

        With `accept`, the search widens until k accepted documents are found or
        the whole index has been searched.
        """
        if not self._initialized:
            self.initialize()
        
        k = k or settings.RETRIEVAL_K
        
        try:
            with self.lock:
                if accept:
                    results = self._search_accepted(query, k, accept)
                else:
                    results = self.vector_store.similarity_search_with_score(query, k=k)
            
            # Apply filter if provided
            if filter:
                results = [
                    (doc, score) for doc, score in results
                    if all(doc.metadata.get(key) == value for key, value in filter.items())
                ]
            
            return results
        except Exception as e:
            logger.error(f"Similarity search with score failed: {e}")
            return []
    
    def _search_accepted(self, query: str, k: int, accept: Callable[[Document], bool]) -> List[tuple]:
        """Return the k nearest accepted documents. The caller holds the lock."""
        embedding = self.embeddings.embed_query(query)
        total = self.vector_store.index.ntotal
        fetch = k * 4
        while True:
            results = [
                (doc, score)
                for doc, score in self.vector_store.similarity_search_with_score_by_vector(embedding, k=fetch)
                if accept(doc)
            ]
            if len(results) >= k or fetch >= total:
                return results[:k]
            fetch *= 4
    
    def _ids_matching(self, filter: Dict) -> List[str]:
        """Return the ids of the documents with this metadata. The caller holds the lock."""
        docstore = self.vector_store.docstore
        return [
            id_ for id_ in self.vector_store.index_to_docstore_id.values()
            if all(docstore.search(id_).metadata.get(key) == value for key, value in filter.items())
        ]
    
    def replace_page(self, url: str, documents: List[Document]) -> None:
        """Store these documents as the page's only content, in place of any earlier version."""
        if not self._initialized:
            self.initialize()
        
        with self.lock:
            old_ids = self._ids_matching({"url": url})
            self.vector_store.add_documents(documents)
            if old_ids:
                self.vector_store.delete(old_ids)
            self._save_index()
        
        logger.info(f"Stored {len(documents)} documents for {url}, replacing {len(old_ids)}")
    
    def delete_by_metadata(self, filter: Dict) -> int:
        """Delete the documents whose metadata has all these values. Returns how many were deleted."""
        if not filter:
            raise ValueError("A filter is required to delete documents")
        if not self._initialized:
            self.initialize()
        
        with self.lock:
            ids = self._ids_matching(filter)
            if ids:
                self.vector_store.delete(ids)
                self._save_index()
        
        logger.info(f"Deleted {len(ids)} documents matching {filter}")
        return len(ids)
    
    def get_urls(self) -> Set[str]:
        """Return the URL of every page and uploaded document in the store."""
        if not self._initialized:
            self.initialize()
        
        with self.lock:
            docstore = self.vector_store.docstore
            urls = {
                docstore.search(id_).metadata.get("url")
                for id_ in self.vector_store.index_to_docstore_id.values()
            }
        return urls - {None}
    
    def clear_collection(self):
        """Clear all documents from the collection."""
        if not self._initialized:
            self.initialize()
        
        try:
            with self.lock:
                # Remove the index file and reinitialize
                if os.path.exists(self.index_path):
                    import shutil
                    shutil.rmtree(self.index_path, ignore_errors=True)
                
                # Reinitialize with empty index
                self.vector_store = FAISS.from_texts(
                    ["Initial document"],
                    self.embeddings,
                    metadatas=[{"source": "init"}]
                )
                self._save_index()
            
            logger.info("Cleared vector store collection")
        except Exception as e:
            logger.error(f"Failed to clear collection: {e}")
            raise
    
    def get_collection_stats(self) -> Dict:
        """Get statistics about the collection."""
        if not self._initialized:
            self.initialize()
        
        try:
            count = self.vector_store.index.ntotal if self.vector_store else 0
            return {
                "name": "faiss_index",
                "count": count
            }
        except Exception as e:
            logger.error(f"Failed to get collection stats: {e}")
            return {"name": "faiss_index", "count": 0}


# Singleton instance
_vector_store: Optional[VectorStore] = None


def get_vector_store() -> VectorStore:
    """Get or create VectorStore instance."""
    global _vector_store
    if _vector_store is None:
        _vector_store = VectorStore()
        _vector_store.initialize()
    return _vector_store
