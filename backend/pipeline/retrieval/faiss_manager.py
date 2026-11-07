"""
FAISS Manager.

Responsible for storing and retrieving vector embeddings.
"""

import dataclasses
import json
import os
import threading
from pathlib import Path

import faiss
import numpy as np

from pipeline.core.access import can_view, is_unrestricted
from pipeline.core.logging import LoggerManager
from pipeline.models import EmbeddedChunk
from pipeline.storage.mappers import EmbeddedChunkMapper

logger = LoggerManager.get_logger()


# Manages FAISS index creation and data loading.
class FAISSManager:
    """
    Enterprise FAISS Manager.
    """

    # Initializes FAISS index and related paths.
    def __init__(
        self,
        dimension: int,
        index_path: str,
        metadata_path: str,
    ) -> None:

        self.dimension = dimension

        self.index_path = Path(index_path)

        self.metadata_path = Path(metadata_path)

        self.index = faiss.IndexFlatIP(
            dimension
        )

        self.embedded_chunks: list[
            EmbeddedChunk
        ] = []

        # Guards index + chunk list: searches run in worker threads while
        # uploads/deletes mutate them.
        self._lock = threading.RLock()

    # Adds new chunks to the index.
    def add(
        self,
        embedded_chunks: list[
            EmbeddedChunk
        ],
    ) -> None:

        vectors = np.array(
            [
                chunk.embedding
                for chunk in embedded_chunks
            ],
            dtype=np.float32,
        )

        with self._lock:
            self.index.add(vectors)

            self.embedded_chunks.extend(
                embedded_chunks
            )

        logger.info(
            f"Indexed {len(embedded_chunks)} chunk(s)."
        )

    # Convenience method to embed and index raw chunks
    def add_chunks(self, chunks: list, embeddings: list[list[float]]) -> None:
        embedded = [EmbeddedChunk(chunk=c, embedding=emb) for c, emb in zip(chunks, embeddings)]
        with self._lock:
            self.add(embedded)
            self.save()

    # Retrieves top chunks based on query embedding.
    def search(
        self,
        query_embedding: list[float],
        top_k: int = 5,
    ) -> list[EmbeddedChunk]:

        query = np.array(
            [query_embedding],
            dtype=np.float32,
        )

        with self._lock:
            total = self.index.ntotal

            if total == 0:
                return []

            # When the caller can only see some departments, over-fetch so that
            # filtering does not starve the result set.
            fetch_k = top_k if is_unrestricted() else max(top_k * 10, 50)
            fetch_k = min(fetch_k, total)

            _, indices = self.index.search(
                query,
                fetch_k,
            )

            results = []

            for idx in indices[0]:

                if idx < 0 or idx >= len(self.embedded_chunks):
                    continue

                candidate = self.embedded_chunks[idx]

                if not can_view(candidate.chunk.department):
                    continue

                results.append(candidate)

                if len(results) >= top_k:
                    break

        logger.info(
            f"Retrieved {len(results)} chunk(s)."
        )

        return results

    # Saves FAISS index and associated metadata files.
    def save(self) -> None:

        with self._lock:
            self.index_path.parent.mkdir(
                parents=True,
                exist_ok=True,
            )

            self.metadata_path.parent.mkdir(
                parents=True,
                exist_ok=True,
            )

            # Write to temp files then atomically swap, so a crash mid-write
            # can never leave a truncated index/metadata pair on disk.
            tmp_index = self.index_path.with_suffix(self.index_path.suffix + ".tmp")
            tmp_meta = self.metadata_path.with_suffix(self.metadata_path.suffix + ".tmp")

            faiss.write_index(
                self.index,
                str(tmp_index),
            )

            metadata = [
                EmbeddedChunkMapper.to_dict(chunk)
                for chunk in self.embedded_chunks
            ]

            with open(tmp_meta, "w", encoding="utf-8") as file:
                json.dump(metadata, file)

            os.replace(tmp_index, self.index_path)
            os.replace(tmp_meta, self.metadata_path)

        logger.info(
            "FAISS index and metadata saved successfully."
        )

    # Assigns departments to chunks that predate department scoping.
    def assign_departments(self, mapping: dict[str, str]) -> int:
        """Backfill ``department`` on chunks by document id. Returns #chunks updated."""
        updated = 0
        with self._lock:
            for i, ec in enumerate(self.embedded_chunks):
                if ec.chunk.department:
                    continue
                dept = mapping.get(ec.chunk.document_id)
                if not dept:
                    continue
                new_chunk = dataclasses.replace(ec.chunk, department=dept.lower())
                self.embedded_chunks[i] = dataclasses.replace(ec, chunk=new_chunk)
                updated += 1
            if updated:
                self.save()
        return updated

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

            self.index.reset()
            if self.embedded_chunks:
                vectors = np.array(
                    [chunk.embedding for chunk in self.embedded_chunks],
                    dtype=np.float32,
                )
                self.index.add(vectors)

            self.save()
        logger.info(f"Deleted chunks for document {document_id} from FAISS. Remaining: {len(self.embedded_chunks)}")

    # Loads FAISS index and associated metadata data.
    def load(self) -> None:

        if not self.index_path.exists():

            logger.warning(
                "No FAISS index found."
            )

            return

        self.index = faiss.read_index(
            str(self.index_path)
        )

        if not self.metadata_path.exists():

            logger.warning(
                "No metadata file found."
            )

            return

        with open(
            self.metadata_path,
            "r",
            encoding="utf-8",
        ) as file:

            metadata = json.load(file)

        vectors = self.index.reconstruct_n(
            0,
            self.index.ntotal,
        )

        if len(metadata) != self.index.ntotal:
            logger.warning(
                f"FAISS/metadata mismatch: {self.index.ntotal} vectors vs "
                f"{len(metadata)} metadata rows. Extra rows are ignored."
            )

        self.embedded_chunks = []

        for data, vector in zip(
            metadata,
            vectors,
        ):

            self.embedded_chunks.append(

                EmbeddedChunkMapper.from_dict(
                    data,
                    vector.tolist(),
                )

            )

        logger.info(
            f"Loaded {len(self.embedded_chunks)} embedded chunks."
        )