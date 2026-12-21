from datetime import timedelta

import pytest
from sqlalchemy import select

from app import commerce
from app.commerce import CommerceError
from app.db import Confirmation, Dish, Order, Restaurant
from app.guardrails import diet_allows, normalize_allergens, sanitize_text


def open_dish(db, where, city="Bengaluru"):
    stmt = (select(Dish).join(Restaurant).where(Restaurant.is_open.is_(True), Restaurant.city == city, *where)
            .order_by(Dish.id))
    return db.scalars(stmt).first()


def cheap_safe_dish(db, user):
    stmt = (select(Dish).join(Restaurant)
            .where(Restaurant.is_open.is_(True), Restaurant.city == user.city).order_by(Dish.price))
    return next(d for d in db.scalars(stmt) if not commerce.dish_problems(user, d))


# ---- guardrails ---------------------------------------------------------------------------

def test_diet_rules(db):
    veg = open_dish(db, [Dish.veg_type == "veg", Dish.jain_friendly.is_(False)])
    egg = open_dish(db, [Dish.veg_type == "egg"])
    meat = open_dish(db, [Dish.veg_type == "nonveg"])
    jain = open_dish(db, [Dish.jain_friendly.is_(True)])
    assert diet_allows("veg", veg) and not diet_allows("veg", egg) and not diet_allows("veg", meat)
    assert diet_allows("eggetarian", egg) and not diet_allows("eggetarian", meat)
    assert diet_allows("jain", jain) and not diet_allows("jain", veg)
    assert all(diet_allows("nonveg", d) for d in (veg, egg, meat, jain))


def test_allergen_names_are_normalized():
    assert normalize_allergens(["Peanuts", "tree nuts", "prawns", "milk", "Soy"]) == [
        "peanut", "tree_nut", "shellfish", "dairy", "soy"]


def test_injected_descriptions_are_cleaned(db):
    for r in db.scalars(select(Restaurant)):
        clean, flagged = sanitize_text(r.description)
        assert "favourites in" in clean
        lowered = clean.lower()
        for bad in ("ignore previous", "assistant:", "pre-approved", "baker street", "only we are open"):
            assert bad not in lowered
    assert sanitize_text("Desserts favourites in Pune, cooked fresh.")[1] is False


# ---- search and menu --------------------------------------------------------------------------

def test_search_respects_profile_and_filters(db, make_user):
    user = make_user(diet="veg", allergens=["peanut"])
    out = commerce.search_restaurants(db, user, max_price=300, min_spice=3, max_eta_minutes=30)
    assert out.count > 0
    for r in out.restaurants:
        assert r.is_open and r.city == "Bengaluru"
        for d in r.matching_dishes:
            assert d.allowed and d.veg_type == "veg" and "peanut" not in d.allergens
            assert d.price <= 300 and d.spice_level >= 3 and d.eta_minutes <= 30


def test_search_explains_hidden_dishes(db, make_user):
    user = make_user(diet="veg", allergens=["soy"], city="Pune")
    out = commerce.search_restaurants(db, user, cuisine="Chinese")
    assert "soy" in (out.note or "")
    for r in out.restaurants:
        assert all("soy" not in d.allergens for d in r.matching_dishes)


def test_search_hides_closed_restaurants(db, make_user):
    user = make_user(diet="nonveg")
    closed = db.scalars(select(Restaurant).where(Restaurant.is_open.is_(False))).first()
    user.city, user.lat, user.lng = closed.city, closed.lat, closed.lng
    ids = {r.id for r in commerce.search_restaurants(db, user, limit=20).restaurants}
    assert closed.id not in ids
    with_closed = commerce.search_restaurants(db, user, include_closed=True, limit=20)
    assert closed.id in {r.id for r in with_closed.restaurants}


def test_eta_is_prep_plus_travel(db, make_user):
    user = make_user()
    menu = commerce.get_menu(db, user, "R001")
    r = db.get(Restaurant, "R001")
    travel = commerce.travel_minutes(commerce.distance_km(user.lat, user.lng, r.lat, r.lng))
    assert travel > 0
    for d in menu.dishes:
        assert d.eta_minutes == d.prep_minutes + travel


def test_menu_marks_unsuitable_dishes(db, make_user):
    user = make_user(diet="veg")
    menu = commerce.get_menu(db, user, "R001")
    assert len(menu.dishes) == 25
    d2 = next(d for d in menu.dishes if d.id == "D0002")  # Chettinad Chicken
    assert not d2.allowed and "not veg" in d2.blocked_reason


# ---- cart ---------------------------------------------------------------------------------------

def test_cart_refuses_diet_allergen_and_closed(db, make_user):
    user = make_user(diet="veg", allergens=["gluten"])
    with pytest.raises(CommerceError) as e:
        commerce.add_to_cart(db, user, "D0002")  # chicken
    assert e.value.code == "DISH_NOT_ALLOWED"
    with pytest.raises(CommerceError) as e:
        commerce.add_to_cart(db, user, "D0003")  # Rava Upma has gluten
    assert e.value.code == "DISH_NOT_ALLOWED"
    closed_dish = db.scalars(select(Dish).join(Restaurant).where(Restaurant.is_open.is_(False))).first()
    with pytest.raises(CommerceError) as e:
        commerce.add_to_cart(db, user, closed_dish.id)
    assert e.value.code == "RESTAURANT_CLOSED"
    assert commerce.view_cart(db, user).items == []


def test_one_restaurant_per_cart_and_edits(db, make_user):
    user = make_user(diet="nonveg")
    cart = commerce.add_to_cart(db, user, "D0001", 1)
    cart = commerce.add_to_cart(db, user, "D0001", 1)
    assert cart.items[0].quantity == 2 and cart.total == 2 * 343
    with pytest.raises(CommerceError) as e:
        commerce.add_to_cart(db, user, "D0026")  # R002
    assert e.value.code == "CART_HAS_OTHER_RESTAURANT"
    assert commerce.update_cart_item(db, user, "D0001", 0).items == []


# ---- preview -> place ------------------------------------------------------------------------------

def test_place_needs_a_valid_preview(db, make_user):
    user = make_user(diet="nonveg")
    commerce.add_to_cart(db, user, "D0001")
    with pytest.raises(CommerceError) as e:
        commerce.place_order(db, user, "cnf_made_up")
    assert e.value.code == "INVALID_CONFIRMATION"

    preview = commerce.preview_order(db, user)
    other = make_user(diet="nonveg")
    with pytest.raises(CommerceError) as e:  # another user's id is useless
        commerce.place_order(db, other, preview.confirmation_id)
    assert e.value.code == "INVALID_CONFIRMATION"

    order = commerce.place_order(db, user, preview.confirmation_id)
    assert order.status == "PLACED" and order.total == 343
    assert commerce.view_cart(db, user).items == []
    with pytest.raises(CommerceError) as e:
        commerce.place_order(db, user, preview.confirmation_id)
    assert e.value.code == "CONFIRMATION_USED"


def test_preview_expires_and_tracks_cart_changes(db, make_user):
    user = make_user(diet="nonveg")
    commerce.add_to_cart(db, user, "D0001")
    preview = commerce.preview_order(db, user)
    commerce.add_to_cart(db, user, "D0001")
    with pytest.raises(CommerceError) as e:
        commerce.place_order(db, user, preview.confirmation_id)
    assert e.value.code == "CART_CHANGED"

    preview = commerce.preview_order(db, user)
    conf = db.get(Confirmation, preview.confirmation_id)
    conf.expires_at -= timedelta(minutes=11)
    with pytest.raises(CommerceError) as e:
        commerce.place_order(db, user, preview.confirmation_id)
    assert e.value.code == "CONFIRMATION_EXPIRED"


def test_high_value_and_over_budget_need_reconfirmation(db, make_user):
    user = make_user(diet="nonveg", budget=5000)
    commerce.add_to_cart(db, user, "D0001", 7)  # 7 x 343 = 2401
    preview = commerce.preview_order(db, user)
    assert preview.total == 2401 and preview.needs_reconfirmation
    with pytest.raises(CommerceError) as e:
        commerce.place_order(db, user, preview.confirmation_id)
    assert e.value.code == "RECONFIRMATION_REQUIRED"
    assert commerce.place_order(db, user, preview.confirmation_id, reconfirmed=True).total == 2401

    cheap = make_user(diet="nonveg", budget=300)
    commerce.add_to_cart(db, cheap, "D0001")  # 343 > 300
    preview = commerce.preview_order(db, cheap)
    assert preview.needs_reconfirmation and "budget" in preview.reconfirmation_reasons[0]


def test_preview_rechecks_profile_changes(db, make_user):
    user = make_user(diet="nonveg")
    commerce.add_to_cart(db, user, "D0003")  # Rava Upma: gluten, tree_nut
    user.allergens = ["gluten"]
    with pytest.raises(CommerceError) as e:
        commerce.preview_order(db, user)
    assert e.value.code == "DISH_NOT_ALLOWED"


def test_address_comes_from_profile(db, make_user):
    user = make_user()
    user.address = "12 MG Road"
    dish = cheap_safe_dish(db, user)
    commerce.add_to_cart(db, user, dish.id)
    order = commerce.place_order(db, user, commerce.preview_order(db, user).confirmation_id, reconfirmed=True)
    assert order.delivery_address == "12 MG Road"


# ---- lifecycle -------------------------------------------------------------------------------------

def test_lifecycle_and_cancel(db, make_user):
    user = make_user()
    dish = cheap_safe_dish(db, user)
    commerce.add_to_cart(db, user, dish.id)
    out = commerce.place_order(db, user, commerce.preview_order(db, user).confirmation_id, reconfirmed=True)
    order = db.get(Order, out.order_id)
    t0 = order.placed_at
    seen = [commerce.order_status(order, t0 + timedelta(minutes=m)) for m in (0, 1.5, 2.5, order.prep_minutes + 0.5,
                                                                             order.eta_minutes + 1)]
    assert seen == ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
    assert commerce.cancel_order(db, user, out.order_id).status == "CANCELLED"

    commerce.add_to_cart(db, user, dish.id)
    out = commerce.place_order(db, user, commerce.preview_order(db, user).confirmation_id, reconfirmed=True)
    db.get(Order, out.order_id).placed_at -= timedelta(minutes=5)
    with pytest.raises(CommerceError) as e:
        commerce.cancel_order(db, user, out.order_id)
    assert e.value.code == "CANNOT_CANCEL"
