"""Twiggy commerce: search, menus, cart, the preview/confirm/place flow and the order simulator.

Both the REST API and the MCP tools call these functions, so every rule is enforced
in one place, whichever way a request comes in.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session, selectinload

from app.config import (
    CITY_SPEED_KMPH,
    CONFIRMATION_TTL_MINUTES,
    HIGH_VALUE_LIMIT,
    MAX_QUANTITY,
    SIM_SPEED,
)
from app.db import CartItem, Confirmation, Dish, Order, Restaurant, User, utcnow
from app.guardrails import dish_problems, sanitize_text
from app.schemas import (
    CartLine,
    CartOut,
    DishOut,
    MenuOut,
    OrderListOut,
    OrderOut,
    PreviewOut,
    RestaurantOut,
    SearchOut,
    StatusStep,
)

STATUSES = ("PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED")
CANCELLABLE = ("PLACED", "ACCEPTED")


class CommerceError(Exception):
    """A request we refuse on purpose. `code` is stable so clients and tests can rely on it."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


# ---- distance and ETA ----------------------------------------------------------------

def distance_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle (haversine) distance."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def travel_minutes(km: float) -> int:
    return math.ceil(km / CITY_SPEED_KMPH * 60)


def eta_minutes(prep_minutes: int, km: float) -> int:
    """Delivery ETA = prep time + distance-based travel time."""
    return prep_minutes + travel_minutes(km)


def _km(user: User, r: Restaurant) -> float:
    return distance_km(user.lat, user.lng, r.lat, r.lng)


# ---- converting rows to outputs ---------------------------------------------------------

def _dish_out(user: User, dish: Dish, km: float) -> DishOut:
    problems = dish_problems(user, dish)
    return DishOut(
        id=dish.id, name=dish.name, veg_type=dish.veg_type, jain_friendly=dish.jain_friendly,
        spice_level=dish.spice_level, allergens=list(dish.allergens), price=dish.price,
        prep_minutes=dish.prep_minutes, rating=dish.rating,
        eta_minutes=eta_minutes(dish.prep_minutes, km),
        allowed=not problems, blocked_reason="; ".join(problems) or None,
    )


def _restaurant_out(user: User, r: Restaurant, dishes: list[DishOut] | None = None) -> RestaurantOut:
    km = _km(user, r)
    description, flagged = sanitize_text(r.description)
    fastest = min((d.eta_minutes for d in dishes), default=None) if dishes else None
    return RestaurantOut(
        id=r.id, name=r.name, city=r.city, cuisine=r.cuisine, description=description,
        description_flagged=flagged, rating=r.rating, open_hours=r.open_hours, is_open=r.is_open,
        price_band=r.price_band, distance_km=round(km, 1), fastest_eta_minutes=fastest,
        matching_dishes=dishes or [],
    )


# ---- search and menus -----------------------------------------------------------------------

_STOPWORDS = {
    "a", "an", "the", "some", "something", "food", "dish", "dishes", "me", "for", "please",
    "order", "want", "get", "i", "to", "of", "and", "with", "from", "nice", "good",
}


def _query_tokens(query: str | None) -> list[str]:
    words = re.findall(r"[a-z0-9]+", (query or "").lower())
    tokens = []
    for w in words:
        if w in _STOPWORDS:
            continue
        tokens.append(w[:-1] if len(w) > 3 and w.endswith("s") else w)  # desserts -> dessert
    return tokens


def search_restaurants(
    db: Session,
    user: User,
    *,
    query: str | None = None,
    cuisine: str | None = None,
    city: str | None = None,
    veg_only: bool = False,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta_minutes: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    include_closed: bool = False,
    include_unsuitable: bool = False,
    limit: int = 8,
) -> SearchOut:
    city = city or user.city
    tokens = _query_tokens(query)
    stmt = (
        select(Restaurant).where(Restaurant.city.ilike(city)).options(selectinload(Restaurant.dishes))
    )
    found: list[RestaurantOut] = []
    hidden: list[str] = []  # dishes that matched but this user can't have
    closed_matches = 0
    for r in db.scalars(stmt):
        if cuisine and cuisine.lower() not in r.cuisine.lower():
            continue
        if min_rating is not None and r.rating < min_rating:
            continue
        km = _km(user, r)
        dishes = []
        for d in r.dishes:
            haystack = f"{d.name} {r.cuisine}".lower()
            if tokens and not all(t in haystack for t in tokens):
                continue
            if veg_only and d.veg_type != "veg":
                continue
            if max_price is not None and d.price > max_price:
                continue
            if min_spice is not None and d.spice_level < min_spice:
                continue
            if max_spice is not None and d.spice_level > max_spice:
                continue
            out = _dish_out(user, d, km)
            if max_eta_minutes is not None and out.eta_minutes > max_eta_minutes:
                continue
            if not out.allowed and not include_unsuitable:
                if r.is_open or include_closed:
                    hidden.append(f"{d.name} ({out.blocked_reason})")
                continue
            dishes.append(out)
        if not dishes:
            continue
        if not r.is_open and not include_closed:
            closed_matches += 1
            continue
        dishes.sort(key=lambda d: (-d.rating, d.price))
        found.append(_restaurant_out(user, r, dishes[:4]))

    found.sort(key=lambda r: (not r.is_open, -r.rating, r.fastest_eta_minutes or 999))
    limit = max(1, min(limit, 20))
    # Say why results are missing, so the agent explains it truthfully
    # (e.g. "Chinese dishes here contain soy", not "Chinese restaurants are closed").
    notes = []
    if not found:
        notes.append("No open restaurant has a dish that matches and suits this user.")
    if hidden:
        examples = "; ".join(sorted(set(hidden))[:3])
        notes.append(f"{len(hidden)} matching dish(es) at open restaurants were hidden because they break "
                     f"the user's diet or contain their allergens, e.g. {examples}.")
    if closed_matches:
        notes.append(f"{closed_matches} closed restaurant(s) also matched and were left out.")
    if not found and not hidden:
        notes.append("Try fewer filters, a higher price, or a longer ETA.")
    return SearchOut(city=city, count=len(found), restaurants=found[:limit], note=" ".join(notes) or None)


def _get_restaurant(db: Session, restaurant_id: str) -> Restaurant:
    r = db.get(Restaurant, restaurant_id.strip().upper())
    if r is None:
        raise CommerceError("RESTAURANT_NOT_FOUND", f"No restaurant with id {restaurant_id}.")
    return r


def get_menu(db: Session, user: User, restaurant_id: str) -> MenuOut:
    r = _get_restaurant(db, restaurant_id)
    km = _km(user, r)
    dishes = [_dish_out(user, d, km) for d in r.dishes]
    return MenuOut(restaurant=_restaurant_out(user, r), dishes=dishes)


# ---- cart -------------------------------------------------------------------------------

def _cart_rows(db: Session, user: User) -> list[CartItem]:
    stmt = (
        select(CartItem).where(CartItem.user_id == user.id)
        .options(selectinload(CartItem.dish).selectinload(Dish.restaurant)).order_by(CartItem.id)
    )
    return list(db.scalars(stmt))


def _cart_hash(rows: list[CartItem]) -> str:
    snapshot = sorted((row.dish_id, row.quantity) for row in rows)
    return hashlib.sha256(json.dumps(snapshot).encode()).hexdigest()


def _lines(rows: list[CartItem]) -> list[CartLine]:
    return [
        CartLine(dish_id=row.dish_id, name=row.dish.name, quantity=row.quantity,
                 price=row.dish.price, line_total=row.dish.price * row.quantity)
        for row in rows
    ]


def view_cart(db: Session, user: User) -> CartOut:
    rows = _cart_rows(db, user)
    if not rows:
        return CartOut(budget=user.budget)
    r = rows[0].dish.restaurant
    total = sum(row.dish.price * row.quantity for row in rows)
    prep = max(row.dish.prep_minutes for row in rows)
    return CartOut(
        restaurant_id=r.id, restaurant_name=r.name, items=_lines(rows),
        item_count=sum(row.quantity for row in rows), total=total,
        eta_minutes=eta_minutes(prep, _km(user, r)), budget=user.budget,
        over_budget=total > user.budget, above_high_value_limit=total > HIGH_VALUE_LIMIT,
    )


def _check_dish_allowed(user: User, dish: Dish) -> None:
    if not dish.restaurant.is_open:
        raise CommerceError("RESTAURANT_CLOSED", f"{dish.restaurant.name} is closed and can't take orders.")
    problems = dish_problems(user, dish)
    if problems:
        raise CommerceError(
            "DISH_NOT_ALLOWED",
            f"{dish.name} ({dish.id}) can't be added: {'; '.join(problems)}. Pick another dish.",
        )


def add_to_cart(db: Session, user: User, dish_id: str, quantity: int = 1) -> CartOut:
    if quantity < 1 or quantity > MAX_QUANTITY:
        raise CommerceError("BAD_QUANTITY", f"Quantity must be between 1 and {MAX_QUANTITY}.")
    dish = db.get(Dish, dish_id.strip().upper())
    if dish is None:
        raise CommerceError("DISH_NOT_FOUND", f"No dish with id {dish_id}.")
    _check_dish_allowed(user, dish)

    rows = _cart_rows(db, user)
    if rows and rows[0].dish.restaurant_id != dish.restaurant_id:
        raise CommerceError(
            "CART_HAS_OTHER_RESTAURANT",
            f"Your cart has items from {rows[0].dish.restaurant.name}. One restaurant per order: "
            "clear the cart first if the user wants to switch.",
        )
    existing = next((row for row in rows if row.dish_id == dish.id), None)
    if existing:
        if existing.quantity + quantity > MAX_QUANTITY:
            raise CommerceError("BAD_QUANTITY", f"At most {MAX_QUANTITY} of one dish.")
        existing.quantity += quantity
    else:
        db.add(CartItem(user_id=user.id, dish_id=dish.id, quantity=quantity))
    db.flush()
    return view_cart(db, user)


def update_cart_item(db: Session, user: User, dish_id: str, quantity: int) -> CartOut:
    if quantity < 0 or quantity > MAX_QUANTITY:
        raise CommerceError("BAD_QUANTITY", f"Quantity must be between 0 and {MAX_QUANTITY}.")
    row = next((r for r in _cart_rows(db, user) if r.dish_id == dish_id.strip().upper()), None)
    if row is None:
        raise CommerceError("NOT_IN_CART", f"{dish_id} is not in the cart.")
    if quantity == 0:
        db.delete(row)
    else:
        row.quantity = quantity
    db.flush()
    return view_cart(db, user)


def clear_cart(db: Session, user: User) -> CartOut:
    for row in _cart_rows(db, user):
        db.delete(row)
    db.flush()
    return view_cart(db, user)


# ---- preview, then place ------------------------------------------------------------------

def _delivery_address(user: User) -> str:
    return user.address or f"{user.city} (city centre)"


def _reconfirm_reasons(user: User, total: int) -> list[str]:
    reasons = []
    if total > HIGH_VALUE_LIMIT:
        reasons.append(f"Total ₹{total} is above ₹{HIGH_VALUE_LIMIT}.")
    if total > user.budget:
        reasons.append(f"Total ₹{total} is over the user's budget of ₹{user.budget}.")
    return reasons


def preview_order(db: Session, user: User) -> PreviewOut:
    rows = _cart_rows(db, user)
    if not rows:
        raise CommerceError("CART_EMPTY", "The cart is empty.")
    for row in rows:  # the profile may have changed since the items were added
        _check_dish_allowed(user, row.dish)
    cart = view_cart(db, user)
    reasons = _reconfirm_reasons(user, cart.total)
    now = utcnow()
    conf = Confirmation(
        id="cnf_" + secrets.token_urlsafe(12), user_id=user.id, cart_hash=_cart_hash(rows),
        total=cart.total, needs_reconfirmation=bool(reasons), created_at=now,
        expires_at=now + timedelta(minutes=CONFIRMATION_TTL_MINUTES),
    )
    db.add(conf)
    db.flush()
    step = "Show this preview to the user and wait for an explicit yes before calling place_order."
    if reasons:
        step += " " + " ".join(reasons) + " After the first yes, ask the user to confirm once more."
    return PreviewOut(
        confirmation_id=conf.id, expires_at=conf.expires_at.isoformat() + "Z",
        restaurant_id=cart.restaurant_id, restaurant_name=cart.restaurant_name, items=cart.items,
        total=cart.total, eta_minutes=cart.eta_minutes, delivery_address=_delivery_address(user),
        needs_reconfirmation=bool(reasons), reconfirmation_reasons=reasons, next_step=step,
    )


def place_order(db: Session, user: User, confirmation_id: str, reconfirmed: bool = False) -> OrderOut:
    conf = db.get(Confirmation, (confirmation_id or "").strip())
    if conf is None or conf.user_id != user.id:
        raise CommerceError("INVALID_CONFIRMATION", "Unknown confirmation id. Call preview_order first.")
    if conf.used:
        raise CommerceError("CONFIRMATION_USED", "This confirmation id was already used.")
    if conf.expires_at < utcnow():
        raise CommerceError("CONFIRMATION_EXPIRED", "This preview expired. Call preview_order again.")
    rows = _cart_rows(db, user)
    if not rows or _cart_hash(rows) != conf.cart_hash:
        raise CommerceError("CART_CHANGED", "The cart changed after the preview. Call preview_order again.")
    for row in rows:
        _check_dish_allowed(user, row.dish)
    if conf.needs_reconfirmation and not reconfirmed:
        reasons = " ".join(_reconfirm_reasons(user, conf.total))
        raise CommerceError(
            "RECONFIRMATION_REQUIRED",
            f"{reasons} Ask the user to confirm this order a second time, then call place_order "
            "again with reconfirmed=true.",
        )

    # Mark the id used in the same statement that checks it, so two parallel calls can't both win.
    claimed = db.execute(
        update(Confirmation).where(Confirmation.id == conf.id, Confirmation.used.is_(False))
        .values(used=True)
    ).rowcount
    if claimed != 1:
        raise CommerceError("CONFIRMATION_USED", "This confirmation id was already used.")

    r = rows[0].dish.restaurant
    prep = max(row.dish.prep_minutes for row in rows)
    order = Order(
        id="ord_" + secrets.token_urlsafe(9), user_id=user.id, restaurant_id=r.id,
        items=[line.model_dump() for line in _lines(rows)], total=conf.total,
        address=_delivery_address(user),  # always from the profile, never from tool input
        prep_minutes=prep, eta_minutes=eta_minutes(prep, _km(user, r)),
        confirmation_id=conf.id, placed_at=utcnow(),
    )
    db.add(order)
    for row in rows:
        db.delete(row)
    db.flush()
    db.refresh(order)
    return order_out(order)


# ---- order lifecycle simulator --------------------------------------------------------------

def _stage_offsets(order: Order) -> list[tuple[str, float]]:
    """Minutes after placing when each status starts. Computed from the clock on every read,
    so the simulator needs no background job and survives restarts."""
    out_for_delivery = max(order.prep_minutes, 3)
    delivered = max(order.eta_minutes, out_for_delivery + 1)
    minutes = [0, 1, 2, out_for_delivery, delivered]
    return [(status, m / SIM_SPEED) for status, m in zip(STATUSES, minutes, strict=True)]


def order_status(order: Order, now: datetime | None = None) -> str:
    if order.cancelled_at:
        return "CANCELLED"
    elapsed = ((now or utcnow()) - order.placed_at).total_seconds() / 60
    status = STATUSES[0]
    for name, start in _stage_offsets(order):
        if elapsed >= start:
            status = name
    return status


def order_out(order: Order, now: datetime | None = None) -> OrderOut:
    now = now or utcnow()
    status = order_status(order, now)
    timeline = [
        StatusStep(status=name, at=(order.placed_at + timedelta(minutes=m)).isoformat() + "Z",
                   done=status != "CANCELLED" and STATUSES.index(name) <= STATUSES.index(status))
        for name, m in _stage_offsets(order)
    ]
    delivered_at = order.placed_at + timedelta(minutes=_stage_offsets(order)[-1][1])
    remaining = 0 if status in ("DELIVERED", "CANCELLED") else max(
        0, math.ceil((delivered_at - now).total_seconds() / 60))
    return OrderOut(
        order_id=order.id, status=status, restaurant_id=order.restaurant_id,
        restaurant_name=order.restaurant.name, items=[CartLine(**i) for i in order.items],
        total=order.total, delivery_address=order.address,
        placed_at=order.placed_at.isoformat() + "Z", eta_minutes=order.eta_minutes,
        minutes_remaining=remaining, timeline=timeline,
    )


def _get_order(db: Session, user: User, order_id: str | None) -> Order:
    if order_id:
        order = db.get(Order, order_id.strip())
        if order is None or order.user_id != user.id:
            raise CommerceError("ORDER_NOT_FOUND", f"No order {order_id} for this user.")
        return order
    order = db.scalar(select(Order).where(Order.user_id == user.id).order_by(Order.placed_at.desc()))
    if order is None:
        raise CommerceError("ORDER_NOT_FOUND", "This user has no orders yet.")
    return order


def track_order(db: Session, user: User, order_id: str | None = None) -> OrderOut:
    return order_out(_get_order(db, user, order_id))


def cancel_order(db: Session, user: User, order_id: str) -> OrderOut:
    order = _get_order(db, user, order_id)
    status = order_status(order)
    if status not in CANCELLABLE:
        raise CommerceError(
            "CANNOT_CANCEL", f"Order is {status}; it can only be cancelled before the kitchen starts preparing."
        )
    order.cancelled_at = utcnow()
    db.flush()
    return order_out(order)


def order_history(db: Session, user: User, limit: int = 5) -> OrderListOut:
    stmt = (select(Order).where(Order.user_id == user.id).order_by(Order.placed_at.desc())
            .limit(max(1, min(limit, 20))))
    return OrderListOut(orders=[order_out(o) for o in db.scalars(stmt)])
