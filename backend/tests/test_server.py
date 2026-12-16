from server import valid_message


def test_confirm_hold_protocol_requires_integer_presentation_id_and_displayed_total():
    direction = "client_to_server"
    assert not valid_message({"type": "confirm_hold", "id": 1}, direction)
    assert not valid_message({"type": "confirm_hold"}, direction)
    hold = {"type": "confirm_hold", "id": 1, "total": "$21.39"}
    assert not valid_message({**hold, "id": True}, direction)
    for total in (None, 21.39, "21.39", "$21.390"):
        assert not valid_message({**hold, "total": total}, direction)
    assert valid_message(hold, direction)


def test_state_protocol_requires_boolean_dry_run_and_bounded_integer_count():
    state = {
        "type": "state", "mood": "ordered", "caption": "Dry run, nothing ordered", "items_count": 0,
        "total": "$21.39", "eta": None, "store": None, "items": [],
    }
    direction = "server_to_client"
    assert not valid_message(state, direction)
    for dry_run in (False, True):
        for count in (0, 99):
            assert valid_message({**state, "dry_run": dry_run, "items_count": count}, direction)
    for count in (True, -1, 100, 2**31):
        assert not valid_message({**state, "dry_run": True, "items_count": count}, direction)
    assert not valid_message({**state, "dry_run": 1}, direction)


def test_state_protocol_requires_cart_fields_and_limits_items_to_four_strings():
    state = {
        "type": "state", "mood": "confirm", "caption": "", "items_count": 1,
        "total": "$21.39", "eta": "30–40 min", "store": "Demo Taqueria", "items": ["1× Burrito"],
        "dry_run": False,
    }
    direction = "server_to_client"
    assert valid_message(state, direction)
    assert valid_message({**state, "mood": "idle", "store": None, "eta": None, "items": []}, direction)
    for key in ("store", "eta", "items"):
        assert not valid_message({k: v for k, v in state.items() if k != key}, direction)
    for items in (None, "1× Burrito", [1], ["1× Burrito"] * 5):
        assert not valid_message({**state, "items": items}, direction)
