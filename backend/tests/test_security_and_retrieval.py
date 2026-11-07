"""Regression tests for RBAC-scoped retrieval, token typing and upload hardening."""
import dataclasses
import os

os.environ.setdefault("JWT_SECRET", "x" * 40)

import numpy as np
import pytest
from jose import JWTError

from pipeline.core.access import set_allowed_departments, reset_allowed_departments
from pipeline.models import Chunk, DocumentMetadata, EmbeddedChunk
from pipeline.retrieval.bm25_manager import BM25Manager
from pipeline.retrieval.faiss_manager import FAISSManager
from pipeline.storage.mappers import EmbeddedChunkMapper

META = DocumentMetadata(title="t", author=None, subject=None, keywords=[],
                        publication_date=None, effective_date=None, version=None, language="en")


def _chunk(i, text, dept, vec):
    c = Chunk(chunk_id=f"c{i}", source=f"{dept}.pdf", document_id=f"d{i}", page_number=1,
              chunk_number=i, text=text, metadata=META, department=dept)
    return EmbeddedChunk(chunk=c, embedding=vec)


@pytest.fixture
def corpus(tmp_path):
    rng = np.random.default_rng(0)
    vecs = rng.normal(size=(3, 8)).astype("float32")
    vecs /= np.linalg.norm(vecs, axis=1, keepdims=True)
    chunks = [
        _chunk(0, "salary bands for finance team", "finance", vecs[0].tolist()),
        _chunk(1, "salary policy for everyone", "general", vecs[1].tolist()),
        _chunk(2, "legacy salary file", "", vecs[2].tolist()),
    ]
    f = FAISSManager(8, str(tmp_path / "i.faiss"), str(tmp_path / "m.json"))
    f.add(chunks)
    b = BM25Manager()
    b.set_chunks(f.embedded_chunks)
    return f, b, vecs


def _depts(results):
    return sorted(r.chunk.department for r in results)


def test_employee_cannot_retrieve_other_departments(corpus):
    f, b, vecs = corpus
    t = set_allowed_departments(["engineering", "general"])
    try:
        assert _depts(f.search(vecs[0].tolist(), top_k=5)) == ["general"]
        assert _depts(b.search("salary", top_k=5)) == ["general"]
    finally:
        reset_allowed_departments(t)


def test_admin_sees_everything_including_legacy(corpus):
    f, b, vecs = corpus
    t = set_allowed_departments(["all"])
    try:
        assert len(f.search(vecs[0].tolist(), top_k=5)) == 3
        assert len(b.search("salary", top_k=5)) == 3
    finally:
        reset_allowed_departments(t)


def test_fail_closed_when_scope_unset(corpus):
    f, b, vecs = corpus
    assert _depts(f.search(vecs[0].tolist(), top_k=5)) == ["general"]


def test_bm25_skips_zero_score_noise_and_is_case_insensitive(corpus):
    _, b, _ = corpus
    t = set_allowed_departments(["all"])
    try:
        assert b.search("zzzunmatched", top_k=5) == []
        assert len(b.search("SALARY,", top_k=5)) == 3
    finally:
        reset_allowed_departments(t)


def test_department_survives_save_load_and_backfill(corpus, tmp_path):
    f, _, _ = corpus
    f.save()
    g = FAISSManager(8, str(tmp_path / "i.faiss"), str(tmp_path / "m.json"))
    g.load()
    assert sorted(e.chunk.department for e in g.embedded_chunks) == ["", "finance", "general"]
    assert g.assign_departments({"d2": "legal"}) == 1
    assert "legal" in [e.chunk.department for e in g.embedded_chunks]


def test_refresh_token_rejected_as_access_token():
    from app.auth.service import create_access_token, create_refresh_token, decode_token
    payload = {"sub": "u1", "email": "a@b.co", "role": "employee"}
    assert decode_token(create_access_token(payload)).user_id == "u1"
    with pytest.raises(JWTError):
        decode_token(create_refresh_token(payload), expected_type="access")
    with pytest.raises(JWTError):
        decode_token(create_access_token(payload), expected_type="refresh")


def test_filename_sanitizer_blocks_traversal():
    from app.api.documents import _safe_filename
    for evil in ["../../etc/passwd.txt", "..\\..\\win.txt", "/abs/path.pdf", "a b;rm -rf.pdf"]:
        out = _safe_filename(evil)
        assert "/" not in out and "\\" not in out and ".." not in out and " " not in out


def test_rate_limiter_blocks_after_limit():
    from fastapi import HTTPException
    from app.ratelimit import RateLimiter
    rl = RateLimiter(2, 60)
    rl.check("k"); rl.check("k")
    with pytest.raises(HTTPException) as e:
        rl.check("k")
    assert e.value.status_code == 429


def test_prod_rejects_default_jwt_secret():
    from app.config import Settings
    with pytest.raises(RuntimeError):
        Settings(app_env="production", jwt_secret="change-me-in-production").validate_for_runtime()
    Settings(app_env="production", jwt_secret="y" * 40).validate_for_runtime()
