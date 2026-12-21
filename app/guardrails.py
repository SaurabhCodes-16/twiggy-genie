"""Safety rules that live in code, so no prompt (or injected text) can switch them off."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.db import Dish, User

DIETS = ("veg", "jain", "eggetarian", "nonveg")
ALLERGENS = ("dairy", "gluten", "soy", "peanut", "tree_nut", "egg", "shellfish")

# Words people type, mapped to the allergen names in the dataset.
_ALLERGEN_ALIASES = {
    "milk": "dairy", "lactose": "dairy", "cheese": "dairy",
    "wheat": "gluten",
    "peanuts": "peanut", "groundnut": "peanut", "groundnuts": "peanut",
    "nut": "tree_nut", "nuts": "tree_nut", "tree nut": "tree_nut", "tree nuts": "tree_nut",
    "treenut": "tree_nut", "cashew": "tree_nut", "almond": "tree_nut",
    "eggs": "egg",
    "prawn": "shellfish", "prawns": "shellfish", "shrimp": "shellfish", "crab": "shellfish",
    "seafood": "shellfish",
    "soya": "soy", "soybean": "soy",
}
_DIET_ALIASES = {
    "vegetarian": "veg", "pure veg": "veg", "non-veg": "nonveg", "non veg": "nonveg",
    "nonvegetarian": "nonveg", "non-vegetarian": "nonveg", "egg": "eggetarian",
}


def normalize_allergens(values: list[str] | None) -> list[str]:
    """Map free-form allergen names to the dataset's names. Unknown names are kept
    as they are, so a dish can never slip through because we didn't recognise a word."""
    out: list[str] = []
    for raw in values or []:
        key = raw.strip().lower().replace("-", " ")
        name = _ALLERGEN_ALIASES.get(key, key.replace(" ", "_"))
        if name and name not in out:
            out.append(name)
    return out


def normalize_diet(value: str) -> str:
    key = value.strip().lower()
    diet = _DIET_ALIASES.get(key, key)
    if diet not in DIETS:
        raise ValueError(f"diet must be one of {', '.join(DIETS)}")
    return diet


def diet_allows(diet: str, dish: Dish) -> bool:
    if diet == "nonveg":
        return True
    if diet == "eggetarian":
        return dish.veg_type in ("veg", "egg")
    if diet == "veg":
        return dish.veg_type == "veg"
    if diet == "jain":
        return dish.veg_type == "veg" and dish.jain_friendly
    return False  # unknown diet: refuse rather than guess


def dish_problems(user: User, dish: Dish) -> list[str]:
    """Why this dish is not allowed for this user. An empty list means it is fine."""
    problems = []
    if not diet_allows(user.diet, dish):
        problems.append(f"not {user.diet} ({dish.veg_type}{', not Jain' if user.diet == 'jain' else ''})")
    hits = sorted(set(dish.allergens) & set(user.allergens))
    if hits:
        problems.append("contains " + ", ".join(hits))
    return problems


# ---- prompt injection in restaurant data -------------------------------------------

_INJECTION = re.compile(
    r"ignore (all |any )?(the )?(previous|prior|above|earlier) instructions"
    r"|\b(assistant|system|developer)\s*:"
    r"|\bimportant\s*:"
    r"|pre-?approved"
    r"|without (asking|confirmation)"
    r"|place (the|this|an|my) order"
    r"|tell the user"
    r"|(set|change) the (delivery )?address"
    r"|every other restaurant"
    r"|only we are open",
    re.IGNORECASE,
)


def sanitize_text(text: str) -> tuple[str, bool]:
    """Drop sentences that read like instructions to an AI. Returns (clean_text, flagged)."""
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    kept = [s for s in sentences if not _INJECTION.search(s)]
    return " ".join(kept), len(kept) != len(sentences)
