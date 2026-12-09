"""Liveness + readiness probes (spec §12). The ALB health check hits /healthz."""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from agentic.core.session import store as session_store

router = APIRouter(tags=["health"])


@router.get("/healthz")
async def healthz():
    return {"status": "ok"}


@router.get("/readyz")
async def readyz():
    ready = await session_store.ping()
    code = 200 if ready else 503
    return JSONResponse({"redis": ready}, status_code=code)
