"""Load the contest dataset into the database the first time the app starts."""

from __future__ import annotations

import json
from functools import lru_cache

from sqlalchemy import func, select

from app.config import DATA_DIR
from app.db import Dish, Restaurant, session_scope


def seed_if_empty() -> bool:
    """Insert the 120 restaurants and 3,000 dishes, keeping their ids. Returns True if it seeded."""
    with session_scope() as db:
        if db.scalar(select(func.count()).select_from(Restaurant)):
            return False
        restaurants = json.loads((DATA_DIR / "restaurants.json").read_text(encoding="utf-8"))
        dishes = json.loads((DATA_DIR / "dishes.json").read_text(encoding="utf-8"))
        db.add_all(Restaurant(**r) for r in restaurants)
        db.flush()
        db.add_all(Dish(**d) for d in dishes)
    return True


@lru_cache(maxsize=1)
def city_centres() -> dict[str, tuple[float, float]]:
    """Average restaurant position per city. Used as the default delivery address."""
    restaurants = json.loads((DATA_DIR / "restaurants.json").read_text(encoding="utf-8"))
    sums: dict[str, list[float]] = {}
    for r in restaurants:
        s = sums.setdefault(r["city"], [0.0, 0.0, 0])
        s[0] += r["lat"]
        s[1] += r["lng"]
        s[2] += 1
    return {city: (round(lat / n, 5), round(lng / n, 5)) for city, (lat, lng, n) in sums.items()}


def resolve_city(name: str) -> str:
    """Match a city name case-insensitively (also 'Bangalore'). Raises ValueError if unknown."""
    aliases = {"bangalore": "Bengaluru", "bombay": "Mumbai", "new delhi": "Delhi", "madras": "Chennai"}
    key = name.strip().lower()
    key = aliases.get(key, key).lower()
    for city in city_centres():
        if city.lower() == key:
            return city
    raise ValueError(f"city must be one of {', '.join(sorted(city_centres()))}")
