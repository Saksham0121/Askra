"""
Askrab — FastAPI Application Entry Point.
"""
from __future__ import annotations
import asyncio
import logging
import re
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from app.config import get_settings
from app.database import close_connection, init_indexes
from app.pipeline_bridge import get_pipeline_bridge
from app.auth.router import router as auth_router
from app.api.chat import router as chat_router
from app.api.documents import router as documents_router
from app.api.analytics import router as analytics_router
from app.api.admin import router as admin_router
from app.api.ocr import router as ocr_router

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("askrab")


async def _backfill_chunk_departments(bridge) -> None:
    """Stamp pre-RBAC chunks with their document's department so retrieval can filter them."""
    legacy_ids = {
        ec.chunk.document_id for ec in bridge.faiss_manager.embedded_chunks if not ec.chunk.department
    }
    if not legacy_ids:
        return
    from bson import ObjectId
    from bson.errors import InvalidId
    from app.database import documents_collection

    oids = []
    for d in legacy_ids:
        try:
            oids.append(ObjectId(d))
        except (InvalidId, TypeError):
            pass
    mapping: dict[str, str] = {}
    if oids:
        async for doc in documents_collection().find({"_id": {"$in": oids}}, {"department": 1}):
            mapping[str(doc["_id"])] = doc.get("department") or "general"
    updated = await asyncio.to_thread(bridge.faiss_manager.assign_departments, mapping)
    if updated:
        bridge.bm25_manager.set_chunks(bridge.faiss_manager.embedded_chunks)
    logger.info(
        f"Department backfill: {updated} chunk(s) updated; "
        f"{len(legacy_ids) - len(mapping)} orphaned document(s) remain admin-only."
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ── Startup ──────────────────────────────────────────────────────────
    logger.info("Askrab starting up...")
    settings = get_settings()
    logger.info(f"Environment: {settings.app_env}")
    settings.validate_for_runtime()  # refuse insecure defaults in production

    # Configure thread pool executor sized appropriately for instance resources
    from concurrent.futures import ThreadPoolExecutor
    loop = asyncio.get_running_loop()
    max_workers = getattr(settings, "max_pipeline_workers", 4)
    executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="askra-pipeline")
    loop.set_default_executor(executor)
    logger.info(f"ThreadPoolExecutor configured with {max_workers} workers for pipeline offloading.")

    # Ensure optimal MongoDB compound indexes exist
    try:
        await init_indexes()
        logger.info("MongoDB compound indexes verified successfully.")
    except Exception as exc:
        logger.error(f"Failed to initialize MongoDB indexes: {exc}")

    # Warm up the pipeline (loads embedding model, FAISS index, Groq client)
    try:
        bridge = get_pipeline_bridge()
        logger.info("Pipeline bridge initialized successfully.")
        await _backfill_chunk_departments(bridge)
    except Exception as exc:
        logger.error(f"Pipeline bridge initialization failed: {exc}")

    yield

    # ── Shutdown ─────────────────────────────────────────────────────────
    logger.info("Askrab shutting down...")
    executor.shutdown(wait=False)
    await close_connection()


settings = get_settings()

app = FastAPI(
    title="Askrab API",
    description="Intelligent Agentic RAG System — 7-Layer Pipeline",
    version="1.0.0",
    lifespan=lifespan,
    # Interactive API docs are an attacker's map; keep them for dev only.
    docs_url=None if settings.is_production else "/docs",
    redoc_url=None if settings.is_production else "/redoc",
    openapi_url=None if settings.is_production else "/openapi.json",
)

from fastapi.responses import JSONResponse

# ── CORS ─────────────────────────────────────────────────────────────────────
app.add_middleware(
    CORSMiddleware,
    # Explicit allow-list only. The previous `allow_origin_regex=https?://.*`
    # combined with allow_credentials=True let ANY website make authenticated
    # cross-origin requests on behalf of a logged-in user.
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled error processing {request.method} {request.url.path}: {exc}", exc_info=True)
    # 500s bypass CORSMiddleware, so add CORS headers ourselves -- but only for allow-listed origins.
    origin = request.headers.get("origin")
    headers = {}
    if origin and origin in settings.cors_origins_list:
        headers["Access-Control-Allow-Origin"] = origin
        headers["Access-Control-Allow-Credentials"] = "true"
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error."},
        headers=headers,
    )

@app.middleware("http")
async def path_sanitization_middleware(request: Request, call_next):
    raw_path = request.scope.get("path", "")
    if "//" in raw_path:
        normalized_path = "/" + "/".join(segment for segment in raw_path.split("/") if segment)
        request.scope["path"] = normalized_path
    return await call_next(request)

@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if settings.is_production:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response

# ── Routers ───────────────────────────────────────────────────────────────────
app.include_router(auth_router)
app.include_router(chat_router)
app.include_router(documents_router)
app.include_router(analytics_router)
app.include_router(admin_router)
app.include_router(ocr_router)


@app.get("/", tags=["health"])
@app.head("/", tags=["health"])
async def root():
    return {
        "name": "Askra API",
        "version": "1.0.0",
        "status": "running",
        "pipeline": "7-layer agentic RAG",
    }


@app.get("/health", tags=["health"])
@app.head("/health", tags=["health"])
async def health():
    return {"status": "ok"}
