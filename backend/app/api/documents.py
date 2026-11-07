"""
Documents API — upload, list, delete.
"""
from __future__ import annotations
import asyncio
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from bson import ObjectId
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from app.auth.dependencies import get_current_user, require_admin
from app.auth.models import UserInDB, Role
from app.config import get_settings
from app.database import documents_collection
from app.pipeline_bridge import get_pipeline_bridge

from app.auth.rbac import PolicyEngine, Action, require_permission, AccessScope

logger = logging.getLogger("askrab")

router = APIRouter(prefix="/api/documents", tags=["documents"])

ALLOWED_EXTENSIONS = {".pdf", ".docx", ".pptx", ".txt", ".md", ".png", ".jpg", ".jpeg", ".webp", ".bmp"}
_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
_MIN_CHARS_PER_PAGE = 50  # if PyMuPDF extracts fewer, the PDF is likely scanned


def _allowed(filename: str) -> bool:
    return Path(filename).suffix.lower() in ALLOWED_EXTENSIONS


_DEPT_RE = re.compile(r"^[a-z0-9_-]{1,50}$")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
# Serialises index mutation so concurrent uploads can't interleave FAISS/BM25 writes.
_ingest_lock = threading.Lock()


def _safe_filename(filename: str) -> str:
    """Strip any path components and unsafe characters from a client-supplied name."""
    name = _SAFE_NAME_RE.sub("_", Path(filename.replace("\\", "/")).name).strip("._") or "upload"
    return name[:120]


def _text_content(filename: str, path: Path):
    from pipeline.models import DocumentContent, PageContent, DocumentMetadata

    raw_text = path.read_text(encoding="utf-8", errors="ignore")
    return DocumentContent(
        metadata=DocumentMetadata(
            title=filename, author=None, subject=None, keywords=[],
            publication_date=None, effective_date=None, version=None, language="en",
        ),
        pages=[PageContent(page_number=1, text=raw_text)],
    )


def _ingest_file(dest: Path, doc_id: str, filename: str, department: str, use_ocr: bool) -> int:
    """Blocking: parse -> clean -> chunk -> embed -> index. Runs in a worker thread."""
    from pipeline.ingestion.pdf_loader import PDFDocumentLoader
    from pipeline.preprocessing.chunking_service import ChunkingService
    from pipeline.preprocessing.text_cleaner import TextCleaner
    from pipeline.models import Document
    from pipeline.models.enums import DocumentStatus

    bridge = get_pipeline_bridge()
    ext = dest.suffix.lower()
    should_ocr = use_ocr or (ext in _IMAGE_EXTENSIONS)

    if should_ocr and bridge.ocr_service is not None and ext in _IMAGE_EXTENSIONS | {".pdf"}:
        from pipeline.ingestion.ocr_document_loader import OCRDocumentLoader
        try:
            doc_content = OCRDocumentLoader(bridge.ocr_service).load(str(dest))
        except Exception:
            if ext != ".pdf":
                raise
            doc_content = PDFDocumentLoader().load(str(dest))  # fall back to text extraction
    elif ext == ".pdf":
        doc_content = PDFDocumentLoader().load(str(dest))
        # Auto-detect scanned PDFs: very little extractable text -> try OCR.
        if bridge.ocr_service is not None and bridge.ocr_service.is_available():
            total_chars = sum(len(pg.text.strip()) for pg in doc_content.pages)
            if total_chars / max(len(doc_content.pages), 1) < _MIN_CHARS_PER_PAGE:
                from pipeline.ingestion.ocr_document_loader import OCRDocumentLoader
                try:
                    doc_content = OCRDocumentLoader(bridge.ocr_service).load(str(dest))
                except Exception:
                    pass  # keep the standard extraction
    elif ext in _IMAGE_EXTENSIONS:
        raise ValueError("OCR is unavailable, so image files cannot be indexed.")
    else:
        doc_content = _text_content(filename, dest)

    cleaned = TextCleaner().clean(doc_content)

    doc_obj = Document(
        document_id=doc_id,
        filename=filename,
        file_hash="",
        upload_timestamp=datetime.now(timezone.utc),
        indexed_timestamp=datetime.now(timezone.utc),
        publication_date=None,
        effective_date=None,
        document_version=None,
        total_pages=len(cleaned.pages),
        total_chunks=0,
        language="en",
        embedding_model="all-MiniLM-L6-v2",
        embedding_version="1.0",
        index_version="1.0",
        status=DocumentStatus.INDEXED,
    )

    chunks = ChunkingService().chunk_document(doc_obj, cleaned, department=department)
    texts = [c.text for c in chunks]
    if texts:
        embeddings = bridge.embedding_manager.embed_batch(texts)
        with _ingest_lock:
            bridge.faiss_manager.add_chunks(chunks, embeddings)
            bridge.bm25_manager.add_documents(chunks)
    return len(chunks)


@router.post("/upload", status_code=201)
async def upload_document(
    file: UploadFile = File(...),
    department: str = Form("general"),
    description: str = Form("", max_length=1000),
    use_ocr: bool = Form(False),
    current_user: UserInDB = Depends(require_permission(Action.DOCUMENT_UPLOAD)),
):
    original_name = file.filename or ""
    if not _allowed(original_name):
        raise HTTPException(
            status_code=400,
            detail=f"File type not allowed. Supported: {', '.join(sorted(ALLOWED_EXTENSIONS))}",
        )

    department = department.strip().lower()
    if not _DEPT_RE.match(department):
        raise HTTPException(status_code=400, detail="Invalid department name.")
    # Managers (department scope) may only publish to their own department or "general";
    # otherwise any manager could inject content into another team's knowledge base.
    permitted = PolicyEngine.get_permitted_departments(current_user)
    if "all" not in permitted and department not in permitted:
        raise HTTPException(
            status_code=403,
            detail=f"You can only upload to: {', '.join(permitted)}.",
        )

    settings = get_settings()
    max_bytes = settings.max_upload_mb * 1024 * 1024
    safe_name = _safe_filename(original_name)
    dest_dir = Path(settings.upload_dir) / department
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{uuid.uuid4().hex[:12]}_{safe_name}"

    # Stream to disk with a hard size cap (never trust Content-Length).
    written = 0
    try:
        with dest.open("wb") as f:
            while chunk := await file.read(1024 * 1024):
                written += len(chunk)
                if written > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File too large. Limit is {settings.max_upload_mb} MB.",
                    )
                f.write(chunk)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise

    doc = {
        "filename": safe_name,
        "filepath": str(dest),
        "department": department,
        "description": description,
        "uploaded_by": str(current_user.id),
        "uploaded_by_name": current_user.full_name,
        "status": "processing",
        "created_at": datetime.now(timezone.utc),
        "size_bytes": written,
    }
    result = await documents_collection().insert_one(doc)
    doc_id = str(result.inserted_id)

    try:
        # Ingestion is CPU-heavy and synchronous: run it off the event loop so
        # one big upload doesn't freeze every other request.
        chunk_count = await asyncio.to_thread(
            _ingest_file, dest, doc_id, safe_name, department, use_ocr
        )
    except Exception:
        logger.exception("Ingestion failed for %s", safe_name)
        await documents_collection().update_one(
            {"_id": ObjectId(doc_id)},
            {"$set": {"status": "error", "error": "Ingestion failed"}},
        )
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail="Ingestion failed. The file could not be processed.")

    await documents_collection().update_one(
        {"_id": ObjectId(doc_id)},
        {"$set": {"status": "ready", "chunk_count": chunk_count}},
    )
    return {"id": doc_id, "filename": safe_name, "status": "ready", "chunks": chunk_count}


@router.get("")
async def list_documents(current_user: UserInDB = Depends(require_permission(Action.DOCUMENT_READ))):
    """List documents with declarative RBAC scope evaluation."""
    permitted_depts = PolicyEngine.get_permitted_departments(current_user)
    query: dict = {}
    if "all" not in permitted_depts:
        query["department"] = {"$in": permitted_depts}

    cursor = documents_collection().find(query, {"filepath": 0}).sort("created_at", -1)
    docs = await cursor.to_list(length=500)
    for d in docs:
        d["_id"] = str(d["_id"])
    return {"documents": docs}


@router.delete("/{doc_id}")
async def delete_document(doc_id: str, current_user: UserInDB = Depends(get_current_user)):
    try:
        doc = await documents_collection().find_one({"_id": ObjectId(doc_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid document ID format")

    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    # Evaluate RBAC policy for deletion
    decision = PolicyEngine.evaluate(current_user, Action.DOCUMENT_DELETE, resource=doc)
    if not decision.allowed:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"Access Denied: {decision.reason}")

    filepath = doc.get("filepath", "")
    if filepath:
        try:
            resolved = Path(filepath).resolve()
            root = Path(get_settings().upload_dir).resolve()
            # Only ever delete files that live inside the uploads directory.
            if root in resolved.parents and resolved.is_file():
                resolved.unlink()
        except Exception:
            logger.warning("Could not remove file for document %s", doc_id)

    await documents_collection().delete_one({"_id": ObjectId(doc_id)})

    # Purge vector index entries
    try:
        bridge = get_pipeline_bridge()

        def _purge():
            with _ingest_lock:
                bridge.faiss_manager.delete_by_document_id(doc_id)
                bridge.bm25_manager.delete_by_document_id(doc_id)

        await asyncio.to_thread(_purge)
    except Exception:
        logger.exception("Failed to purge vector entries for document %s", doc_id)

    return {"message": "Document deleted successfully", "id": doc_id}
