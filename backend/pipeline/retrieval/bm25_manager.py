"""
BM25 Manager.

Responsible for sparse retrieval using BM25.

The BM25 index is derived data: it is rebuilt in memory from the same chunk
list FAISS persists (see ``set_chunks``), so there is no second on-disk copy
and no pickle deserialization (which is arbitrary-code-execution if the file
is ever tampered with).
"""

import re
import threading
from pathlib import Path

from rank_bm25 import BM25Okapi

from pipeline.core.access import can_view, is_unrestricted
from pipeline.core.logging import LoggerManager
from pipeline.models import EmbeddedChunk

logger = LoggerManager.get_logger()

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


def tokenize(text: str) -> list[str]:
    """Lowercase word tokenizer (so 'Policy,' matches 'policy')."""
    return _TOKEN_RE.findall(text.lower())


# Manages BM25 indexing and search operations.
class BM25Manager:
    """
    Enterprise BM25 Manager.
    """

    # Initializes the index and BM25 parameters.
    def __init__(
        self,
        index_path: str | None = None,
    ) -> None:

        # Kept for API compatibility; nothing is persisted any more.
        self.index_path = Path(index_path) if index_path else None

        self.bm25: BM25Okapi | None = None

        self.embedded_chunks: list[EmbeddedChunk] = []

        self._lock = threading.RLock()

    def _rebuild(self) -> None:
        if not self.embedded_chunks:
            self.bm25 = None
            return
        self.bm25 = BM25Okapi([tokenize(c.chunk.text) for c in self.embedded_chunks])

    # Builds the BM25 index from chunks.
    def build(
        self,
        embedded_chunks: list[EmbeddedChunk],
    ) -> None:
        """
        Build BM25 index.
        """
        with self._lock:
            self.embedded_chunks = list(embedded_chunks)
            self._rebuild()

        logger.info(
            f"Built BM25 index with {len(embedded_chunks)} chunk(s)."
        )

    # Replaces the corpus (used to sync from the FAISS chunk list).
    set_chunks = build

    # Convenience method to add embedded chunks and rebuild index
    def add_chunks(self, embedded_chunks: list[EmbeddedChunk]) -> None:
        with self._lock:
            self.embedded_chunks = self.embedded_chunks + list(embedded_chunks)
            self._rebuild()

    def add_documents(self, chunks: list, embeddings: list[list[float]] | None = None) -> None:
        # Embeddings are intentionally dropped: FAISS already holds them, and
        # keeping a second copy here doubled the memory footprint.
        self.add_chunks([EmbeddedChunk(chunk=c, embedding=[]) for c in chunks])

    # Searches the BM25 index for relevant chunks.
    def search(
        self,
        query: str,
        top_k: int = 5,
    ) -> list[EmbeddedChunk]:
        """
        Search BM25 index.
        """

        tokens = tokenize(query)

        with self._lock:
            if self.bm25 is None or not tokens:
                return []

            scores = self.bm25.get_scores(tokens)

            ranked = sorted(
                enumerate(scores),
                key=lambda x: x[1],
                reverse=True,
            )

            results: list[EmbeddedChunk] = []
            unrestricted = is_unrestricted()
            for index, score in ranked:
                # A zero score means no query term matched at all; returning
                # such chunks only injects noise into the RRF fusion.
                if score <= 0:
                    break
                candidate = self.embedded_chunks[index]
                if not unrestricted and not can_view(candidate.chunk.department):
                    continue
                results.append(candidate)
                if len(results) >= top_k:
                    break

        logger.info(
            f"Retrieved {len(results)} chunk(s)."
        )

        return results

    def save(self) -> None:
        """No-op: the index is rebuilt from FAISS metadata on startup."""
        return None

    # Deletes chunks associated with a document ID.
    def delete_by_document_id(self, document_id: str) -> None:
        with self._lock:
            original_count = len(self.embedded_chunks)
            self.embedded_chunks = [
                chunk for chunk in self.embedded_chunks
                if chunk.chunk.document_id != document_id
            ]

            if len(self.embedded_chunks) == original_count:
                return

            self._rebuild()
        logger.info(f"Deleted chunks for document {document_id} from BM25. Remaining: {len(self.embedded_chunks)}")

    def load(self) -> None:
        """No-op: call ``set_chunks`` with the FAISS chunk list instead."""
        return None
