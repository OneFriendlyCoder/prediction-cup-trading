import pytest

import mm  # noqa: F401  (sys.path for arb)
from mm.feed import join_message, socket_url
from mm.rtbooks import BookStore, classify_batch, is_newer, parse_at


# --- version and revision rules -----------------------------------------------------------

def test_parse_at_handles_seven_fraction_digits():
    a = parse_at("2026-10-01T20:51:52.8958078+00:00")
    b = parse_at("2026-10-01T20:51:52.89+00:00")
    assert a and b and a > b


def test_is_newer_compares_sequence_then_time():
    assert is_newer(10, None, None, None)                    # nothing held -> take it
    assert is_newer(11, "2026-10-01T00:00:00Z", 10, "2026-10-01T00:00:05Z")
    assert not is_newer(9, "2026-10-01T00:00:09Z", 10, "2026-10-01T00:00:00Z")
    assert is_newer(10, "2026-10-01T00:00:02Z", 10, "2026-10-01T00:00:01Z")
    assert not is_newer(None, None, 10, "x")                 # unversioned never replaces versioned


@pytest.mark.parametrize("last,delivery,resync,expected", [
    (None, {"revision": 5, "previousRevision": 4}, False, ("ok", 5)),
    (5, {"revision": 6, "previousRevision": 5}, False, ("ok", 6)),
    (5, {"revision": 5, "previousRevision": 4}, False, ("duplicate", 5)),
    (5, {"revision": 4, "previousRevision": 3}, False, ("duplicate", 5)),
    (5, {"revision": 8, "previousRevision": 7}, False, ("gap", 8)),        # missed 6-7
    (5, {"revision": 8, "previousRevision": 5}, False, ("ok", 8)),         # merged backlog, no gap
    (5, {"revision": 9, "previousRevision": 8}, True, ("resync", 9)),      # resyncRequired first
    (9, {"revision": 7}, True, ("resync", 9)),
])
def test_classify_batch(last, delivery, resync, expected):
    assert classify_batch(last, delivery, resync) == expected


def test_book_store_keeps_only_newer_books():
    store = BookStore()
    old = {"exchangeId": 842, "asOf": {"sequence": 10, "at": "2026-10-01T00:00:00Z"},
           "bids": [{"price": 0.62, "quantity": 5}, {"price": 0.625, "quantity": 0}, {"price": 0.6, "quantity": 9}],
           "asks": [{"price": 0.64, "quantity": 3}, {"price": 0.63, "quantity": 2}]}
    book = store.apply_push(old, "153", 1.0)
    assert book.tob() == (0.62, 5.0, 0.63, 2.0)            # sorted, zero-qty level dropped
    stale = dict(old, asOf={"sequence": 9, "at": "2026-10-01T00:00:09Z"})
    assert store.apply_push(stale, "153", 2.0) is None
    newer = dict(old, asOf={"sequence": 11, "at": "2026-10-01T00:00:01Z"}, bids=[{"price": 0.63, "quantity": 1}])
    assert store.apply_push(newer, "153", 3.0).tob()[0] == 0.63


# --- feed messages ------------------------------------------------------------------------

def test_socket_url_and_join():
    assert socket_url("https://abc.supabase.co", "KEY") == \
        "wss://abc.supabase.co/realtime/v1/websocket?apikey=KEY&vsn=1.0.0"
    msg = join_message("tournament:t:market:1", "TOKEN", 7)
    assert '"topic": "realtime:tournament:t:market:1"' in msg and '"private": true' in msg
    assert '"access_token": "TOKEN"' in msg and '"ref": "7"' in msg
