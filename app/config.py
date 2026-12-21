"""Settings, read once from the environment (and a local .env file)."""

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(__file__).resolve().parent / "data"
load_dotenv(ROOT / ".env")


def _database_url() -> str:
    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        return f"sqlite:///{ROOT / 'twiggy.db'}"
    # Neon and Supabase hand out postgres:// URLs; SQLAlchemy needs the driver name.
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def _env(name: str, default: str) -> str:
    """Like os.getenv, but an empty value (e.g. `GEMINI_MODEL=` in .env) means the default."""
    return os.getenv(name, "").strip() or default


DATABASE_URL = _database_url()
PORT = int(_env("PORT", "8000"))

# The Genie agent talks to our own MCP server over HTTP, like any other client.
MCP_URL = _env("MCP_URL", f"http://127.0.0.1:{PORT}/mcp")

GEMINI_API_KEY = _env("GEMINI_API_KEY", "")
GEMINI_MODEL = _env("GEMINI_MODEL", "gemini-3.5-flash-lite")
# Tried in order when the main model is overloaded (503) or rate-limited (429).
GEMINI_FALLBACK_MODELS = [m.strip() for m in _env(
    "GEMINI_FALLBACK_MODELS", "gemini-3.1-flash-lite").split(",") if m.strip()]
# MINIMAL keeps replies fast; ordering needs little deliberation, and the rules live in code.
GEMINI_THINKING_LEVEL = _env("GEMINI_THINKING_LEVEL", "MINIMAL")
# USD per 1M tokens, for the cost column in evals. These are assumed flash-lite-class
# prices; set them from the current Gemini price page. (On the free tier the real cost is 0.)
PRICE_INPUT_PER_M = float(_env("PRICE_INPUT_PER_M", "0.10"))
PRICE_OUTPUT_PER_M = float(_env("PRICE_OUTPUT_PER_M", "0.40"))

# Business rules.
HIGH_VALUE_LIMIT = 2000          # rupees; above this the user must confirm twice
CONFIRMATION_TTL_MINUTES = 10    # a preview's confirmation id expires after this
MAX_QUANTITY = 20                # per dish
DEFAULT_BUDGET = 500
CITY_SPEED_KMPH = 20             # average delivery speed used for the ETA

# >1 speeds up the order lifecycle (useful for demos); 1 is real time.
SIM_SPEED = float(_env("SIM_SPEED", "1"))
