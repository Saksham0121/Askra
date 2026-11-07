"""
OCR API — POST /api/ocr/scan and GET /api/ocr/health.

Provides a direct REST endpoint for OCR scanning, separate from
the agentic chat flow. The frontend can use this to OCR files
without going through the chat interface.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel

from app.auth.dependencies import get_current_user
from app.auth.models import UserInDB
from app.config import get_settings
from app.pipeline_bridge import get_pipeline_bridge

logger = logging.getLogger("askrab")

router = APIRouter(prefix="/api/ocr", tags=["ocr"])

# Supported file types for OCR
_OCR_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".pdf"}


class OCRHealthResponse(BaseModel):
    available: bool
    server_url: str


class OCRScanResponse(BaseModel):
    filename: str
    pages: int
    text: str
    scan_time_ms: int


@router.get("/health", response_model=OCRHealthResponse)
async def ocr_health(current_user: UserInDB = Depends(get_current_user)):
    """Check whether the OCR server is reachable."""
    settings = get_settings()
    bridge = get_pipeline_bridge()

    available = False
    if bridge.ocr_service is not None:
        available = bridge.ocr_service.is_available()

    return OCRHealthResponse(
        available=available,
        server_url="",  # internal address intentionally not exposed
    )


@router.post("/scan", response_model=OCRScanResponse, status_code=200)
async def ocr_scan(
    file: UploadFile = File(...),
    current_user: UserInDB = Depends(get_current_user),
):
    """
    Upload an image or PDF and receive the OCR-extracted text.

    The file is temporarily saved to the uploads directory, scanned,
    and the extracted text is returned.
    """
    import time

    filename = file.filename or "upload"
    ext = Path(filename).suffix.lower()
    if ext not in _OCR_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"File type '{ext}' not supported for OCR. "
                   f"Supported: {', '.join(sorted(_OCR_EXTENSIONS))}",
        )

    settings = get_settings()
    if not settings.ocr_enabled:
        raise HTTPException(
            status_code=503,
            detail="OCR is disabled. Set OCR_ENABLED=true in your .env to enable it.",
        )

    bridge = get_pipeline_bridge()
    if bridge.ocr_service is None:
        raise HTTPException(
            status_code=503,
            detail="OCR service is not initialized.",
        )

    if not bridge.ocr_service.is_available():
        raise HTTPException(
            status_code=503,
            detail="OCR server is not reachable. Please start the SGLang server.",
        )

    # Stream to a private temp file (NOT the shared uploads dir) with a size cap.
    max_bytes = settings.max_upload_mb * 1024 * 1024
    written = 0
    tmp = tempfile.NamedTemporaryFile(prefix="ocr_", suffix=ext, delete=False)
    tmp_path = Path(tmp.name)
    try:
        with tmp:
            while chunk := await file.read(1024 * 1024):
                written += len(chunk)
                if written > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File too large. Limit is {settings.max_upload_mb} MB.",
                    )
                tmp.write(chunk)

        start = time.perf_counter()

        # OCR is a slow blocking HTTP call: keep it off the event loop.
        if ext == ".pdf":
            results = await asyncio.to_thread(bridge.ocr_service.ocr_pdf, str(tmp_path))
            text = "\n\n---\n\n".join(
                f"## Page {r['page']}\n\n{r['text']}" for r in results if r["text"]
            )
            page_count = len(results)
        else:
            text = await asyncio.to_thread(bridge.ocr_service.ocr_image, str(tmp_path))
            page_count = 1

        elapsed_ms = int((time.perf_counter() - start) * 1000)

        return OCRScanResponse(
            filename=Path(filename).name,
            pages=page_count,
            text=text,
            scan_time_ms=elapsed_ms,
        )

    except HTTPException:
        raise
    except Exception:
        logger.exception("OCR scan failed")
        raise HTTPException(status_code=500, detail="OCR scanning failed.")
    finally:
        tmp_path.unlink(missing_ok=True)
