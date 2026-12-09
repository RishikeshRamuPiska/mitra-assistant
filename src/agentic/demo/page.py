"""The demo page at `/` (auth.mode=demo only): a browser chat that draws Mitra's text and cards from /chat's SSE.

In production the client is the mobile app, which renders the same `ui` frames as native cards
(docs/MOBILE_AGENT_DESIGN.md §4). The page is one static file with no build step.
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter(include_in_schema=False)
_PAGE = Path(__file__).with_name("static") / "index.html"


@router.get("/", response_class=HTMLResponse)
async def page() -> HTMLResponse:
    return HTMLResponse(_PAGE.read_text(encoding="utf-8"), headers={"Cache-Control": "no-cache"})
