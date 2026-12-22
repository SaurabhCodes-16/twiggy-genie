import os
import socket
import tempfile
import threading
import time
import uuid
from pathlib import Path

import pytest

# Point the app at a throwaway SQLite file before anything imports it, or at a separate
# test database (e.g. on Postgres) when TEST_DATABASE_URL is set. Never the real one.
_DB = Path(tempfile.mkdtemp()) / "test.db"
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{_DB}"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


PORT = _free_port()
os.environ["PORT"] = str(PORT)
os.environ["MCP_URL"] = f"http://127.0.0.1:{PORT}/mcp"

from app.db import init_db, session_scope  # noqa: E402
from app.seed import city_centres, seed_if_empty  # noqa: E402

init_db()
seed_if_empty()


@pytest.fixture
def db():
    with session_scope() as session:
        yield session


@pytest.fixture
def make_user(db):
    from app.db import User

    def make(diet="veg", allergens=(), city="Bengaluru", budget=500):
        lat, lng = city_centres()[city]
        user = User(email=f"t-{uuid.uuid4().hex}@test", city=city, lat=lat, lng=lng,
                    diet=diet, allergens=list(allergens), budget=budget)
        db.add(user)
        db.flush()
        return user

    return make


@pytest.fixture(scope="session")
def server():
    """The real app on a local port, for HTTP and MCP tests."""
    import uvicorn

    from app.main import app

    config = uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning")
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.time() + 30
    while not srv.started and time.time() < deadline:
        time.sleep(0.05)
    assert srv.started, "test server did not start within 30 s"
    base = f"http://127.0.0.1:{PORT}"
    # Warm up with a generous timeout: the first request pays for lazy imports and DB
    # connections, which on a busy machine took longer than httpx's 5 s default.
    import httpx

    httpx.get(f"{base}/api/health", timeout=30).raise_for_status()
    yield base
    srv.should_exit = True
    thread.join(timeout=5)
