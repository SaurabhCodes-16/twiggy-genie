"""The single web app: REST API, MCP server at /mcp, Genie chat, and the static web page."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api import router as api_router
from app.chat import router as chat_router
from app.db import init_db
from app.mcp_server import BearerAuthASGI, build_mcp_app, mcp
from app.seed import seed_if_empty

STATIC = Path(__file__).resolve().parent / "static"
mcp_app = build_mcp_app()


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    seed_if_empty()
    async with mcp.session_manager.run():  # the MCP transport needs its task group running
        yield


app = FastAPI(title="Twiggy Genie", version="1.0.0", lifespan=lifespan)
app.include_router(api_router)
app.include_router(chat_router)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")


# Last: everything else (that is, /mcp) goes to the MCP app, behind the bearer-token check.
app.mount("/", BearerAuthASGI(mcp_app))
