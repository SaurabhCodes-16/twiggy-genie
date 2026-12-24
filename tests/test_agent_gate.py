"""The confirmation gate in the Genie agent. No model calls needed."""

from app.agent import Conversation, Pending, gate, is_yes, price_cap


def test_price_cap_parsing():
    assert price_cap("a dessert under 150") == 150
    assert price_cap("order something spicy under 300 that arrives in 30 minutes") == 300
    assert price_cap("something under ₹1,200 please") == 1200
    assert price_cap("deliver within 30 minutes") is None
    assert price_cap("chicken biryani for two") is None


def test_yes_detection():
    for text in ["yes", "Yes please", "ok", "haan", "haan kar do", "go ahead", "confirm", "place the order"]:
        assert is_yes(text), text
    for text in ["no", "yes but make it two", "ok wait", "nahi", "what is the total?", "make it two",
                 "cancel", "yesterday's order"]:
        assert not is_yes(text), text


def conv_with_preview(needs_reconfirmation=False, shown_turn=1, turn=2, yes_turns=(2,)):
    conv = Conversation(id="c", user_id=1, turn=turn)
    conv.pending = Pending(confirmation_id="cnf_real", total=500, needs_reconfirmation=needs_reconfirmation,
                           reasons=["Total ₹2401 is above ₹2000."], shown_turn=shown_turn,
                           yes_turns=set(yes_turns))
    return conv


def test_place_blocked_without_preview():
    conv = Conversation(id="c", user_id=1, turn=1)
    assert "no order preview" in gate(conv, "place_order", {"confirmation_id": "x"}, True)


def test_place_blocked_in_the_same_turn_as_the_preview():
    conv = conv_with_preview(shown_turn=2, turn=2)
    assert "has not seen" in gate(conv, "place_order", {}, True)


def test_place_blocked_without_a_clear_yes():
    assert "not a clear yes" in gate(conv_with_preview(), "place_order", {}, False)


def test_place_uses_the_previewed_id_and_never_reconfirms_by_itself():
    args = {"confirmation_id": "cnf_injected", "reconfirmed": True}
    assert gate(conv_with_preview(), "place_order", args, True) is None
    assert args == {"confirmation_id": "cnf_real", "reconfirmed": False}


def test_high_value_needs_two_yes_turns():
    conv = conv_with_preview(needs_reconfirmation=True, shown_turn=1, turn=2, yes_turns={2})
    assert "RECONFIRMATION_REQUIRED" in gate(conv, "place_order", {}, True)
    assert "RECONFIRMATION_REQUIRED" in gate(conv, "place_order", {}, True)  # same turn again: still no
    conv.turn = 3
    conv.pending.yes_turns.add(3)  # run_turn records each yes turn, even if the model only asked again
    args = {}
    assert gate(conv, "place_order", args, True) is None
    assert args["reconfirmed"] is True


def test_other_tools_pass():
    assert gate(Conversation(id="c", user_id=1), "search_restaurants", {}, False) is None


def test_daily_quota_skips_model_but_minute_limit_does_not():
    import time
    from app import agent
    agent._note_quota("model-a", "429 ... 'quotaId': 'GenerateRequestsPerDayPerProjectPerModel-FreeTier' ... 'retryDelay': '3600s'")
    agent._note_quota("model-b", "429 ... 'quotaId': 'GenerateRequestsPerMinutePerProjectPerModel-FreeTier'")
    assert agent._exhausted_until["model-a"] > time.time() + 3000
    assert 20 < agent._ready_in(["model-a", "model-b"]) <= 30  # a per-minute limit ends soon
    agent._exhausted_until.pop("model-a")
    agent._exhausted_until.pop("model-b")


def test_timeouts_are_recognised():
    import httpx
    from app.agent import _is_timeout
    assert _is_timeout(httpx.ReadTimeout("slow"))
    assert not _is_timeout(ValueError("bad"))


def test_a_silent_model_is_reported_as_busy():
    import httpx
    from app.chat import _friendly
    wrapped = ExceptionGroup("task group", [httpx.ReadTimeout("slow")])
    assert "busy" in _friendly(wrapped)
    assert "busy" not in _friendly(ValueError("bad"))
