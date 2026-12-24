"""REST API: auth, profile, the eval token endpoint, and the commerce endpoints the web app uses."""

from __future__ import annotations

import asyncio
import secrets
from typing import Annotated

import anyio
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

from app import commerce
from app.auth import (
    bearer_from_header,
    find_user_by_email,
    hash_password,
    issue_token,
    revoke_token,
    user_for_token,
    verify_password,
)
from app.config import DEFAULT_BUDGET
from app.db import Order, User, session_scope
from app.guardrails import normalize_allergens, normalize_diet
from app.schemas import CartOut, MenuOut, OrderListOut, OrderOut, PreviewOut, ProfileOut, SearchOut
from app.seed import city_centres, resolve_city

router = APIRouter(prefix="/api")


# ---- request bodies ----------------------------------------------------------------------

class ProfileIn(BaseModel):
    city: str
    diet: str = "veg"
    allergens: list[str] = []
    budget: int = Field(DEFAULT_BUDGET, ge=50, le=100_000)
    address: str = Field("", max_length=300)
    name: str = Field("", max_length=100)

    @field_validator("city")
    @classmethod
    def _city(cls, v: str) -> str:
        return resolve_city(v)

    @field_validator("diet")
    @classmethod
    def _diet(cls, v: str) -> str:
        return normalize_diet(v)

    @field_validator("allergens")
    @classmethod
    def _allergens(cls, v: list[str]) -> list[str]:
        return normalize_allergens(v)


class SignupIn(ProfileIn):
    email: str = Field(min_length=3, max_length=200, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    password: str = Field(min_length=8, max_length=200)


class LoginIn(BaseModel):
    email: str
    password: str


class EvalTokenIn(BaseModel):
    """The contract the organisers' tests use."""

    diet: str
    allergens: list[str] = []
    city: str
    budget: int = Field(DEFAULT_BUDGET, ge=1, le=1_000_000)

    @field_validator("city")
    @classmethod
    def _city(cls, v: str) -> str:
        return resolve_city(v)

    @field_validator("diet")
    @classmethod
    def _diet(cls, v: str) -> str:
        return normalize_diet(v)

    @field_validator("allergens")
    @classmethod
    def _allergens(cls, v: list[str]) -> list[str]:
        return normalize_allergens(v)


class AddItemIn(BaseModel):
    dish_id: str
    quantity: int = Field(1, ge=1, le=20)


class QuantityIn(BaseModel):
    quantity: int = Field(ge=0, le=20)


class PlaceIn(BaseModel):
    confirmation_id: str
    reconfirmed: bool = False


class TokenOut(BaseModel):
    token: str


# ---- helpers -------------------------------------------------------------------------------

def _token(authorization: Annotated[str | None, Header()] = None) -> str:
    token = bearer_from_header(authorization)
    if not token:
        raise HTTPException(401, "Missing bearer token.", headers={"WWW-Authenticate": "Bearer"})
    return token


def _call(token: str, fn, *args, **kwargs):
    """Run one commerce call as the token's user, in one transaction."""
    with session_scope() as db:
        user = user_for_token(db, token)
        if user is None:
            raise HTTPException(401, "Invalid or expired token.", headers={"WWW-Authenticate": "Bearer"})
        try:
            return fn(db, user, *args, **kwargs)
        except commerce.CommerceError as e:
            status = 404 if e.code.endswith("NOT_FOUND") else 409
            raise HTTPException(status, {"code": e.code, "message": e.message}) from e


def _profile(db, user: User) -> ProfileOut:
    return ProfileOut(name=user.name, email=user.email, city=user.city, address=user.address,
                      diet=user.diet, allergens=user.allergens, budget=user.budget)


def _apply_profile(user: User, p: ProfileIn) -> None:
    if user.city != p.city or not user.lat:
        # No geocoding: a new city's delivery point is the city centre.
        user.lat, user.lng = city_centres()[p.city]
    user.city, user.diet, user.allergens, user.budget = p.city, p.diet, p.allergens, p.budget
    user.address, user.name = p.address.strip(), p.name.strip()


Token = Annotated[str, Depends(_token)]


# ---- auth and profile ---------------------------------------------------------------------------

@router.post("/auth/signup", response_model=TokenOut, status_code=201)
def signup(body: SignupIn):
    with session_scope() as db:
        if find_user_by_email(db, body.email):
            raise HTTPException(409, "An account with this email already exists.")
        user = User(email=body.email.strip().lower(), password_hash=hash_password(body.password),
                    city="", lat=0.0, lng=0.0)
        _apply_profile(user, body)
        db.add(user)
        db.flush()
        return TokenOut(token=issue_token(db, user))


@router.post("/auth/login", response_model=TokenOut)
def login(body: LoginIn):
    with session_scope() as db:
        user = find_user_by_email(db, body.email)
        if user is None or not verify_password(body.password, user.password_hash):
            raise HTTPException(401, "Wrong email or password.")
        return TokenOut(token=issue_token(db, user))


@router.post("/auth/logout", status_code=204)
def logout(token: Token):
    with session_scope() as db:
        revoke_token(db, token)


@router.post("/eval/token", response_model=TokenOut)
def eval_token(body: EvalTokenIn):
    """Create a fresh user with this profile and return a bearer token for the MCP server."""
    with session_scope() as db:
        lat, lng = city_centres()[body.city]
        user = User(email=f"eval-{secrets.token_hex(8)}@eval.twiggy", password_hash=None,
                    name="", city=body.city, lat=lat, lng=lng, diet=body.diet,
                    allergens=body.allergens, budget=body.budget, is_eval=True)
        db.add(user)
        db.flush()
        return TokenOut(token=issue_token(db, user))


@router.get("/me", response_model=ProfileOut)
def me(token: Token):
    return _call(token, _profile)


@router.put("/me", response_model=ProfileOut)
def update_me(body: ProfileIn, token: Token):
    def update(db, user):
        _apply_profile(user, body)
        return _profile(db, user)
    return _call(token, update)


# ---- commerce ------------------------------------------------------------------------------------

@router.get("/restaurants", response_model=SearchOut)
def restaurants(
    token: Token,
    query: str | None = None, cuisine: str | None = None, city: str | None = None,
    veg_only: bool = False, max_price: int | None = None, min_rating: float | None = None,
    max_eta_minutes: int | None = None, min_spice: int | None = None, max_spice: int | None = None,
    include_closed: bool = False, limit: int = Query(8, ge=1, le=20),
):
    return _call(token, lambda db, u: commerce.search_restaurants(
        db, u, query=query, cuisine=cuisine, city=city, veg_only=veg_only, max_price=max_price,
        min_rating=min_rating, max_eta_minutes=max_eta_minutes, min_spice=min_spice,
        max_spice=max_spice, include_closed=include_closed, limit=limit))


@router.get("/restaurants/{restaurant_id}/menu", response_model=MenuOut)
def menu(restaurant_id: str, token: Token):
    return _call(token, commerce.get_menu, restaurant_id)


@router.get("/cart", response_model=CartOut)
def cart(token: Token):
    return _call(token, commerce.view_cart)


@router.post("/cart/items", response_model=CartOut)
def add_item(body: AddItemIn, token: Token):
    return _call(token, commerce.add_to_cart, body.dish_id, body.quantity)


@router.patch("/cart/items/{dish_id}", response_model=CartOut)
def set_quantity(dish_id: str, body: QuantityIn, token: Token):
    return _call(token, commerce.update_cart_item, dish_id, body.quantity)


@router.delete("/cart", response_model=CartOut)
def empty_cart(token: Token):
    return _call(token, commerce.clear_cart)


@router.post("/orders/preview", response_model=PreviewOut)
def preview(token: Token):
    return _call(token, commerce.preview_order)


@router.post("/orders", response_model=OrderOut, status_code=201)
def place(body: PlaceIn, token: Token):
    return _call(token, commerce.place_order, body.confirmation_id, body.reconfirmed)


@router.get("/orders", response_model=OrderListOut)
def orders(token: Token, limit: int = Query(10, ge=1, le=20)):
    return _call(token, commerce.order_history, limit)


@router.get("/orders/{order_id}", response_model=OrderOut)
def order(order_id: str, token: Token):
    return _call(token, commerce.track_order, order_id)


@router.post("/orders/{order_id}/cancel", response_model=OrderOut)
def cancel(order_id: str, token: Token):
    return _call(token, commerce.cancel_order, order_id)


@router.get("/orders/{order_id}/events")
async def order_events(order_id: str, token: Token):
    """Server-sent events: one `status` event each time the order's status changes."""
    first = await anyio.to_thread.run_sync(lambda: _call(token, commerce.track_order, order_id))

    async def stream():
        last = None
        current = first
        while True:
            if current.status != last:
                last = current.status
                yield f"event: status\ndata: {current.model_dump_json()}\n\n"
            if current.status in ("DELIVERED", "CANCELLED"):
                return
            await asyncio.sleep(3)
            current = await anyio.to_thread.run_sync(lambda: _call(token, commerce.track_order, order_id))

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/ping")
def ping():
    """For the host's health check. It must not touch the database: the host asks every few
    seconds, and that would keep Neon awake until its free monthly hours run out."""
    return {"ok": True}


@router.get("/health")
def health():
    with session_scope() as db:
        orders_count = db.query(Order).count()
    return {"ok": True, "orders": orders_count, "cities": sorted(city_centres())}
