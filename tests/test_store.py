import sqlite3
from dataclasses import replace

import pytest
from daftwatch.models import Listing
from daftwatch.store import Store


def mk(id="1", price=1000, category="rent"):
    return Listing(
        id=id, category=category, title=f"Flat {id}", url=f"https://daft.ie/{id}",
        price_eur=price, beds=2, baths=1, property_type="Apartment",
        area="D8", county="Dublin", lat=53.3, lng=-6.2, raw={"x": 1},
    )


def mk_share(id, price):
    return Listing(
        id=id, category="sharing", title=f"Room {id}", url=f"https://daft.ie/{id}",
        price_eur=price, beds=None, baths=None, property_type="Apartment",
        area=None, county="Dublin", lat=53.3, lng=-6.2, raw={}, price_native=price,
    )


def _detail_fields(**over):
    base = dict(
        sharing_with=None, rooms_available=None, preferences=None,
        owner_occupied=None, available_from=None, bathroom_type=None,
        description=None, last_updated=None,
    )
    base.update(over)
    return base


NEW_COLS = {
    "source", "currency", "price_native", "price_weekly", "first_published",
    "last_updated", "sharing_with", "rooms_available", "preferences",
    "owner_occupied", "available_from", "bathroom_type", "description",
    "room_type", "city", "detail_json", "detail_fetched", "previous_price",
    "country", "archived_at", "coords_tried",
}

V1_SCHEMA = """
CREATE TABLE listings (
    id TEXT PRIMARY KEY, category TEXT, title TEXT, url TEXT,
    price_eur INTEGER, beds INTEGER, baths INTEGER, property_type TEXT,
    area TEXT, county TEXT, lat REAL, lng REAL, raw_json TEXT,
    first_seen TEXT, last_seen TEXT,
    active INTEGER NOT NULL DEFAULT 1, missing_cycles INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, listing_id TEXT, type TEXT,
    old_price INTEGER, new_price INTEGER, detected_at TEXT
);
CREATE TABLE notified (event_id INTEGER PRIMARY KEY, sent_at TEXT);
PRAGMA user_version = 1;
"""


def _cols(store):
    return {r[1] for r in store._db.execute("PRAGMA table_info(listings)")}


@pytest.fixture
def store(tmp_path):
    s = Store(str(tmp_path / "t.db"))
    yield s
    s.close()


def test_schema_stamps_user_version(store):
    assert store._db.execute("PRAGMA user_version").fetchone()[0] == 8


def test_fresh_db_is_v2_with_new_columns(store):
    assert store._db.execute("PRAGMA user_version").fetchone()[0] == 8
    assert NEW_COLS <= _cols(store)


def test_v1_db_migrates_preserving_rows(tmp_path):
    p = str(tmp_path / "v1.db")
    db = sqlite3.connect(p)
    db.executescript(V1_SCHEMA)
    db.execute(
        "INSERT INTO listings (id, category, title, url, price_eur, beds, "
        "first_seen, last_seen) VALUES "
        "('old1','rent','Old Flat','https://daft.ie/old1', 950, 2, 't0','t0')"
    )
    db.commit()
    db.close()

    s = Store(p)
    try:
        assert s._db.execute("PRAGMA user_version").fetchone()[0] == 8
        assert NEW_COLS <= _cols(s)
        row = s._db.execute("SELECT * FROM listings WHERE id='old1'").fetchone()
        assert row["price_eur"] == 950
        assert row["title"] == "Old Flat"
        assert row["sharing_with"] is None
        assert row["detail_json"] is None
        assert row["detail_fetched"] == 0
    finally:
        s.close()


def test_migration_idempotent_on_reopen(tmp_path):
    p = str(tmp_path / "v1.db")
    db = sqlite3.connect(p)
    db.executescript(V1_SCHEMA)
    db.commit()
    db.close()
    Store(p).close()
    s = Store(p)
    try:
        assert s._db.execute("PRAGMA user_version").fetchone()[0] == 8
        assert NEW_COLS <= _cols(s)
    finally:
        s.close()


def test_country_round_trips_through_sync_and_update(store):
    # country defaults to "Ireland" on the Listing dataclass, so a listing
    # from another source must have its own country persisted and read back
    # — not silently fall through to that default via a missing DB column.
    ca = Listing(
        id="kj1", category="sharing", title="Room", url="https://kijiji.ca/1",
        price_eur=800, beds=None, baths=None, property_type="Room",
        area=None, county=None, lat=43.6, lng=-79.4, raw={},
        source="kijiji", currency="CAD", country="Canada", price_native=800,
    )
    store.sync("Toronto sharing", [ca])
    assert store.get_listing("kj1").country == "Canada"

    # re-sync (the UPDATE path, not INSERT) must keep persisting it too
    store.sync("Toronto sharing", [ca])
    assert store.get_listing("kj1").country == "Canada"

    ie = mk(id="ie1")
    store.sync("Dublin sharing", [ie])
    assert store.get_listing("ie1").country == "Ireland"


def test_migration_backfills_country_for_existing_kijiji_rows(tmp_path):
    # A v5 DB (source/currency exist, country doesn't) already holding a
    # kijiji row from before this migration: ADD COLUMN country would give it
    # the 'Ireland' default like everything else, which is wrong — it must
    # be repaired from its own source instead.
    p = str(tmp_path / "v5.db")
    db = sqlite3.connect(p)
    db.executescript("""
        CREATE TABLE listings (
            id TEXT PRIMARY KEY, category TEXT, title TEXT, url TEXT,
            price_eur INTEGER, beds INTEGER, baths INTEGER, property_type TEXT,
            area TEXT, county TEXT, lat REAL, lng REAL, raw_json TEXT,
            first_seen TEXT, last_seen TEXT,
            active INTEGER NOT NULL DEFAULT 1, missing_cycles INTEGER NOT NULL DEFAULT 0,
            source TEXT DEFAULT 'daft', currency TEXT DEFAULT 'EUR',
            price_native INTEGER DEFAULT 0, price_weekly INTEGER,
            first_published TEXT, last_updated TEXT, sharing_with INTEGER,
            rooms_available INTEGER, preferences TEXT, owner_occupied INTEGER,
            available_from TEXT, bathroom_type TEXT, description TEXT,
            room_type TEXT, city TEXT, detail_json TEXT,
            detail_fetched INTEGER NOT NULL DEFAULT 0, previous_price INTEGER,
            agent_phone TEXT, agent_name TEXT
        );
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, listing_id TEXT, type TEXT,
            old_price INTEGER, new_price INTEGER, detected_at TEXT
        );
        CREATE TABLE notified (event_id INTEGER PRIMARY KEY, sent_at TEXT);
        PRAGMA user_version = 5;
    """)
    db.execute(
        "INSERT INTO listings (id, category, title, url, price_eur, "
        "first_seen, last_seen, source, currency) VALUES "
        "('kj1','sharing','Room','https://kijiji.ca/1', 800, 't0', 't0', "
        "'kijiji', 'CAD')"
    )
    db.execute(
        "INSERT INTO listings (id, category, title, url, price_eur, "
        "first_seen, last_seen, source, currency) VALUES "
        "('d1','sharing','Room','https://daft.ie/1', 700, 't0', 't0', "
        "'daft', 'EUR')"
    )
    db.commit()
    db.close()

    s = Store(p)
    try:
        assert s.get_listing("kj1").country == "Canada"
        assert s.get_listing("d1").country == "Ireland"
    finally:
        s.close()


def test_needs_detail_price_cap_and_limit(store):
    store.begin_cycle()
    store.sync("s", [mk_share("a800", 800), mk_share("b1200", 1200),
                     mk_share("c750", 750)])
    assert set(store.needs_detail(800)) == {"a800", "c750"}

    store.apply_detail("a800", _detail_fields(sharing_with=3))
    assert set(store.needs_detail(800)) == {"c750"}

    store.begin_cycle()
    store.sync("s", [mk_share("d100", 100), mk_share("e200", 200)])
    assert len(store.needs_detail(800, limit=1)) == 1
    assert len(store.needs_detail(800)) == 3


def test_needs_detail_excludes_zero_price_and_inactive(store):
    store.begin_cycle()
    store.sync("s", [mk_share("free", 0), mk_share("live", 500)])
    store._db.execute("UPDATE listings SET active=0 WHERE id='live'")
    store._db.commit()
    assert store.needs_detail(800) == []


def test_apply_detail_roundtrips_via_get_listing(store):
    store.begin_cycle()
    store.sync("s", [mk_share("x", 700)])
    store.apply_detail("x", _detail_fields(
        sharing_with=4, preferences="Female", owner_occupied=False,
        rooms_available=1, description="a nice room", last_updated="2026-09-08",
    ))
    got = store.get_listing("x")
    assert got.sharing_with == 4
    assert got.preferences == "Female"
    assert got.owner_occupied is False
    assert got.rooms_available == 1
    assert got.last_updated == "2026-09-08"
    assert got.detail_fetched is True

    store.apply_detail("x", _detail_fields(owner_occupied=True))
    assert store.get_listing("x").owner_occupied is True


def test_set_distances_merges_into_detail_json(store):
    store.begin_cycle()
    store.sync("s", [mk_share("x", 700)])
    store.set_distances("x", {"centre": 3.4})
    assert store.get_listing("x").distances_km == {"centre": 3.4}
    store.set_distances("x", {"work": 5.1})
    assert store.get_listing("x").distances_km == {"centre": 3.4, "work": 5.1}


def test_set_city(store):
    store.begin_cycle()
    store.sync("s", [mk_share("x", 700)])
    store.set_city("x", "dublin")
    assert store.get_listing("x").city == "dublin"
    store.set_city("x", None)
    assert store.get_listing("x").city is None


def test_active_listings_only_active_and_hydrated(store):
    store.begin_cycle()
    store.sync("s", [mk_share("x", 700), mk_share("y", 650)])
    store.apply_detail("x", _detail_fields(sharing_with=2, description="nice"))
    store._db.execute("UPDATE listings SET active=0 WHERE id='y'")
    store._db.commit()
    act = store.active_listings()
    assert {l.id for l in act} == {"x"}
    assert act[0].sharing_with == 2
    assert act[0].description == "nice"


def test_sync_persists_new_scalar_fields(store):
    import dataclasses
    l = dataclasses.replace(
        mk_share("x", 700), price_weekly=160, room_type="Single Room",
        first_published="2026-09-01", price_native=700,
    )
    store.begin_cycle()
    store.sync("s", [l])
    got = store.get_listing("x")
    assert got.price_weekly == 160
    assert got.room_type == "Single Room"
    assert got.first_published == "2026-09-01"
    assert got.price_native == 700
    assert got.source == "daft"
    assert got.currency == "EUR"


def test_sync_update_preserves_enrichment(store):
    store.begin_cycle()
    store.sync("s", [mk_share("x", 700)])
    store.apply_detail("x", _detail_fields(sharing_with=3, preferences="Female"))
    store.set_distances("x", {"centre": 2.0})
    store.set_city("x", "dublin")

    store.begin_cycle()
    store.sync("s", [mk_share("x", 690)])
    got = store.get_listing("x")
    assert got.sharing_with == 3
    assert got.detail_fetched is True
    assert got.distances_km == {"centre": 2.0}
    assert got.city == "dublin"
    assert got.price_eur == 690
    # regression: a plain re-sync (no preferences of its own — true for every
    # daft listing, which only ever gets preferences from apply_detail) must
    # not blow away what apply_detail already set here.
    assert got.preferences == "Female"


def test_sync_update_refreshes_preferences_when_the_listing_carries_one(store):
    # Kijiji's to_listing() derives preferences from title/description at
    # search time, every cycle — unlike daft, a re-sync must actually apply
    # a new value here, not just preserve whatever was already stored.
    kijiji_room = Listing(
        id="kj1", category="sharing", title="Room", url="https://kijiji.ca/1",
        price_eur=800, beds=None, baths=None, property_type="Room",
        area=None, county=None, lat=None, lng=None, raw={},
        source="kijiji", currency="CAD", country="Canada", price_native=800,
    )
    store.begin_cycle()
    store.sync("Toronto sharing", [kijiji_room])
    assert store.get_listing("kj1").preferences is None

    store.begin_cycle()
    reclassified = replace(kijiji_room, price_eur=750, price_native=750, preferences="Female only")
    store.sync("Toronto sharing", [reclassified])
    assert store.get_listing("kj1").preferences == "Female only"


def test_sync_records_previous_price_on_change(store):
    store.begin_cycle()
    store.sync("s", [mk_share("x", 700)])
    assert store.get_listing("x").previous_price is None

    store.begin_cycle()
    store.sync("s", [mk_share("x", 650)])          # dropped
    got = store.get_listing("x")
    assert got.price_eur == 650
    assert got.previous_price == 700

    store.begin_cycle()
    store.sync("s", [mk_share("x", 650)])          # unchanged -> holds
    assert store.get_listing("x").previous_price == 700

    store.begin_cycle()
    store.sync("s", [mk_share("x", 680)])          # up
    assert store.get_listing("x").previous_price == 650


def test_export_listings_includes_recently_gone(store):
    store.begin_cycle()
    store.sync("s", [mk_share("keep", 700), mk_share("gone", 650)])
    store.begin_cycle()
    store.sync("s", [mk_share("keep", 700)])
    store.finish_cycle(gone_after_cycles=1)          # 'gone' -> active=0 + GONE

    ex = {l.id: l for l in store.export_listings(gone_within_days=30)}
    assert set(ex) == {"keep", "gone"}
    assert ex["keep"].status == "available"
    assert ex["gone"].status == "off_market"
    assert ex["gone"].off_market_since is not None

    # a cutoff in the future -> the off-market one drops out
    assert {l.id for l in store.export_listings(gone_within_days=-1)} == {"keep"}


def test_export_listings_keep_ids_survive_past_the_cutoff(store):
    # a ♥ favourite (keep_ids) must not disappear just because it's been
    # off-market longer than gone_within_days — that's the whole point of
    # favouriting something.
    store.begin_cycle()
    store.sync("s", [mk_share("fav", 700), mk_share("plain", 650)])
    store.begin_cycle()
    store.sync("s", [])
    store.finish_cycle(gone_after_cycles=1)          # both go off-market

    # cutoff in the past -> neither would normally still qualify
    without_keep = {l.id for l in store.export_listings(gone_within_days=-1)}
    assert without_keep == set()

    with_keep = {
        l.id for l in store.export_listings(gone_within_days=-1, keep_ids=frozenset({"fav"}))
    }
    assert with_keep == {"fav"}  # 'plain' still drops, 'fav' doesn't


def test_export_listings_keep_ids_empty_is_a_no_op(store):
    store.begin_cycle()
    store.sync("s", [mk_share("x", 700)])
    store.finish_cycle(gone_after_cycles=1)
    # empty keep_ids must not blow up the SQL (empty IN (...) clause)
    assert {l.id for l in store.export_listings(gone_within_days=30, keep_ids=frozenset())} == {"x"}


def test_snapshot_prices_percentiles_and_idempotent(store):
    store.begin_cycle()
    ls = [mk_share(str(i), p) for i, p in enumerate([400, 500, 600, 700, 800])]
    store.sync("s", ls)
    for l in ls:
        store.set_city(l.id, "cork")
    store.snapshot_prices("2026-09-10", {"EUR": 1.0})
    rows = store.price_history_rows(days=400)
    assert len(rows) == 1
    r = rows[0]
    assert (r["date"], r["city"], r["category"], r["count"]) == ("2026-09-10", "cork", "sharing", 5)
    assert r["median"] == 600 and r["p25"] == 500 and r["p75"] == 700

    # re-run same day overwrites, does not duplicate
    store.snapshot_prices("2026-09-10", {"EUR": 1.0})
    assert len(store.price_history_rows(days=400)) == 1


def test_snapshot_prices_converts_through_fx_usd(store):
    # price_native (EUR here) * fx_usd, NOT the legacy price_eur column —
    # a Kijiji row's price_eur actually holds raw CAD, so bucketing by it
    # would mislabel CAD numbers as EUR/USD.
    store.begin_cycle()
    store.sync("s", [mk_share("a", 500)])
    store.set_city("a", "cork")
    store.snapshot_prices("2026-09-10", {"EUR": 1.1})
    r = store.price_history_rows(days=400)[0]
    assert r["median"] == 550  # 500 * 1.1


def test_snapshot_prices_skips_excluded_ids(store):
    store.begin_cycle()
    store.sync("s", [mk_share("a", 500), mk_share("b", 700), mk_share("weird", 9100)])
    for i in ("a", "b", "weird"):
        store.set_city(i, "cork")
    store.snapshot_prices("2026-09-10", {"EUR": 1.0}, exclude_ids=frozenset({"weird"}))
    r = store.price_history_rows(days=400)[0]
    assert r["count"] == 2 and r["p75"] == 700  # 9100 never entered the percentiles


def test_snapshot_prices_skips_a_currency_missing_from_fx_usd(store):
    store.begin_cycle()
    store.sync("s", [mk_share("a", 500)])
    store.set_city("a", "cork")
    store.snapshot_prices("2026-09-10", {})  # no EUR rate available this cycle
    assert store.price_history_rows(days=400) == []


def test_dump_sql_roundtrips(store, tmp_path):
    import sqlite3 as _sq
    store.begin_cycle()
    store.sync("s", [mk_share("x", 700), mk_share("y", 650)])
    p = tmp_path / "sub" / "dump.sql"
    store.dump_sql(str(p))
    assert p.exists() and "CREATE TABLE" in p.read_text(encoding="utf-8")
    restored = _sq.connect(":memory:")
    restored.executescript(p.read_text(encoding="utf-8"))
    n = restored.execute("SELECT COUNT(*) FROM listings").fetchone()[0]
    assert n == 2


def test_events_history_groups_and_orders(store):
    store.begin_cycle()
    store.sync("s", [mk_share("a", 700)])
    store.begin_cycle()
    store.sync("s", [mk_share("a", 650)])            # PRICE_DROP
    h = store.events_history(days=90)
    assert [e["type"] for e in h["a"]] == ["NEW", "PRICE_DROP"]
    assert h["a"][1]["old_price"] == 700 and h["a"][1]["new_price"] == 650
    assert store.events_history(days=-1) == {}


def test_raw_json_persisted_on_insert_and_update(store):
    import dataclasses
    import json
    store.begin_cycle()
    store.sync("s1", [mk("1", price=1000)])
    raw = store._db.execute(
        "SELECT raw_json FROM listings WHERE id=?", ("1",)
    ).fetchone()[0]
    assert json.loads(raw) == {"x": 1}
    store.begin_cycle()
    updated = dataclasses.replace(mk("1", price=1100), raw={"x": 2, "updated": True})
    store.sync("s1", [updated])
    raw2 = store._db.execute(
        "SELECT raw_json FROM listings WHERE id=?", ("1",)
    ).fetchone()[0]
    assert json.loads(raw2) == {"x": 2, "updated": True}


def test_first_sight_emits_new(store):
    store.begin_cycle()
    events = store.sync("s1", [mk("1")])
    assert len(events) == 1
    assert events[0].type == "NEW"
    assert events[0].listing_id == "1"
    assert events[0].id is not None


def test_unchanged_listing_emits_nothing(store):
    store.begin_cycle()
    store.sync("s1", [mk("1", price=1000)])
    store.begin_cycle()
    events = store.sync("s1", [mk("1", price=1000)])
    assert events == []


def test_price_drop_and_rise(store):
    store.begin_cycle()
    store.sync("s1", [mk("1", price=1000)])
    store.begin_cycle()
    drop = store.sync("s1", [mk("1", price=900)])
    assert drop[0].type == "PRICE_DROP"
    assert (drop[0].old_price, drop[0].new_price) == (1000, 900)
    store.begin_cycle()
    rise = store.sync("s1", [mk("1", price=950)])
    assert rise[0].type == "PRICE_UP"


def test_get_listing_roundtrip(store):
    store.begin_cycle()
    store.sync("s1", [mk("1", price=1234)])
    got = store.get_listing("1")
    assert got.price_eur == 1234
    assert got.url == "https://daft.ie/1"
    assert store.get_listing("nope") is None


def test_seen_set_resets_each_cycle(store):
    store.begin_cycle()
    store.sync("s1", [mk("1")])
    store.begin_cycle()
    # not passing "1" this cycle; sync of a different search
    store.sync("s2", [mk("2")])
    # "1" was not seen this cycle -> exposed via internal API for Task 4
    assert store.seen_this_cycle() == {"2"}


def test_back_event_when_inactive_listing_reappears(store):
    # First sync: create listing in active state
    store.begin_cycle()
    store.sync("s1", [mk("1", price=1000)])

    # Manually mark it as inactive (simulating Task 4 GONE sweep)
    store._db.execute("UPDATE listings SET active=0 WHERE id=?", ("1",))
    store._db.commit()

    # Next cycle: listing reappears
    store.begin_cycle()
    events = store.sync("s1", [mk("1", price=1000)])

    # Should emit exactly one BACK event
    assert len(events) == 1
    assert events[0].type == "BACK"
    assert events[0].listing_id == "1"
    assert events[0].old_price == 1000
    assert events[0].new_price == 1000


def test_back_event_takes_precedence_over_price_change(store):
    # First sync: create listing
    store.begin_cycle()
    store.sync("s1", [mk("1", price=1000)])

    # Mark as inactive
    store._db.execute("UPDATE listings SET active=0 WHERE id=?", ("1",))
    store._db.commit()

    # Reappear with different price: should emit BACK, not PRICE_DROP/UP
    store.begin_cycle()
    events = store.sync("s1", [mk("1", price=900)])

    # BACK should take precedence
    assert len(events) == 1
    assert events[0].type == "BACK"
    assert events[0].old_price == 1000
    assert events[0].new_price == 900


def test_gone_after_threshold(store):
    store.begin_cycle()
    store.sync("s1", [mk("1")])
    # cycle 2: absent -> missing_cycles = 1, no event yet
    store.begin_cycle()
    store.sync("s1", [])
    assert store.finish_cycle(2) == []
    # cycle 3: absent -> missing_cycles = 2 -> GONE
    store.begin_cycle()
    store.sync("s1", [])
    events = store.finish_cycle(2)
    assert len(events) == 1
    assert events[0].type == "GONE"
    assert events[0].listing_id == "1"


def _active(store, lid):
    return bool(store._db.execute("SELECT active FROM listings WHERE id = ?", (lid,)).fetchone()[0])


def _kj(id, price=800):
    return Listing(
        id=id, category="sharing", title="Room", url=f"https://www.kijiji.ca/v/{id[2:]}",
        price_eur=price, beds=None, baths=None, property_type="House",
        area=None, county=None, lat=43.6, lng=-79.4, raw={},
        source="kijiji", currency="CAD", country="Canada", price_native=price,
    )


def test_finish_cycle_leaves_confirm_sources_to_the_check(store):
    # Kijiji is only read one page deep: an ad missing from page 1 has just
    # been pushed down by newer ones, so absence alone must not mark it GONE.
    store.begin_cycle()
    store.sync("s1", [mk("1"), _kj("kj1")])
    for _ in range(3):
        store.begin_cycle()
        store.sync("s1", [])
        events = store.finish_cycle(2, confirm_sources=frozenset({"kijiji"}))
    assert [e.listing_id for e in store.pending_events() if e.type == "GONE"] == ["1"]
    assert _active(store, "kj1") is True
    assert _active(store, "1") is False


def test_needs_gone_check_picks_stale_unseen_rows_oldest_first(store):
    store.begin_cycle()
    store.sync("s1", [_kj("kj1"), _kj("kj2"), _kj("kj3"), mk("d1")])
    store._db.execute("UPDATE listings SET last_seen='2026-12-01T00:00:00+00:00' WHERE id='kj2'")
    store._db.execute("UPDATE listings SET last_seen='2026-12-05T00:00:00+00:00' WHERE id IN ('kj1','d1')")
    store._db.commit()
    cutoff = "2026-12-10T00:00:00+00:00"
    assert store.needs_gone_check("kijiji", cutoff, 10) == [
        ("kj2", "https://www.kijiji.ca/v/2"), ("kj1", "https://www.kijiji.ca/v/1"),
    ]   # kj3 was seen just now; d1 is daft
    assert store.needs_gone_check("kijiji", cutoff, 1) == [("kj2", "https://www.kijiji.ca/v/2")]


def test_mark_gone_deactivates_and_records_the_event(store):
    store.begin_cycle()
    store.sync("s1", [_kj("kj1", 750)])
    ev = store.mark_gone("kj1")
    assert (ev.type, ev.listing_id, ev.old_price, ev.new_price) == ("GONE", "kj1", 750, None)
    assert _active(store, "kj1") is False
    assert store.needs_gone_check("kijiji", "2999-01-01T00:00:00+00:00", 10) == []


def test_reappear_after_gone_emits_back(store):
    store.begin_cycle(); store.sync("s1", [mk("1", price=1000)])
    store.begin_cycle(); store.sync("s1", []); store.finish_cycle(1)  # GONE now
    store.begin_cycle()
    back = store.sync("s1", [mk("1", price=1000)])
    assert back[0].type == "BACK"


def test_pending_events_and_mark_notified(store):
    store.begin_cycle()
    evts = store.sync("s1", [mk("1"), mk("2")])
    pending = store.pending_events()
    assert {e.listing_id for e in pending} == {"1", "2"}
    store.mark_notified([pending[0].id])
    remaining = store.pending_events()
    assert [e.listing_id for e in remaining] == [pending[1].listing_id]
    # idempotent
    store.mark_notified([pending[0].id])
    assert len(store.pending_events()) == 1


def test_seen_this_cycle_across_multiple_searches(store):
    store.begin_cycle()
    store.sync("s1", [mk("1")])
    store.sync("s2", [mk("1"), mk("2")])
    store.begin_cycle()
    store.sync("s1", [mk("1")])       # "1" seen via s1
    store.sync("s2", [])              # s2 empty this cycle
    gone = store.finish_cycle(1)
    assert {e.listing_id for e in gone} == {"2"}   # only "2" fully absent



# -- archive: candidates, marking, raw_json pruning ---------------------------

def _close(store, ids, days_ago):
    """Mark listings off-market and back-date last_seen by *days_ago*."""
    from datetime import datetime, timedelta, timezone
    when = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
    before = (datetime.now(timezone.utc) - timedelta(days=days_ago + 1)).isoformat()
    for i in ids:
        store._db.execute("UPDATE listings SET active=0, last_seen=? WHERE id=?", (when, i))
        store._record_event(i, "GONE", 700, None)
        store._db.execute("UPDATE events SET detected_at=? WHERE listing_id=? AND type='GONE'", (when, i))
        # everything that happened BEFORE it closed has to sort before it
        store._db.execute("UPDATE events SET detected_at=? WHERE listing_id=? AND type!='GONE'", (before, i))
    store._db.commit()


def test_archive_candidates_only_old_closed_unarchived(store):
    store.begin_cycle()
    store.sync("s", [mk_share("old", 700), mk_share("recent", 700), mk_share("live", 700)])
    _close(store, ["old"], days_ago=45)
    _close(store, ["recent"], days_ago=3)
    got = {d["id"] for d in store.archive_candidates(older_than_days=30)}
    assert got == {"old"}                       # live and recently-closed stay out

    store.mark_archived(["old"])
    assert store.archive_candidates(older_than_days=30) == []   # not offered twice


def test_archive_candidates_carry_the_price_path_and_skip_the_payload(store):
    store.begin_cycle()
    store.sync("s", [mk_share("a", 700)])
    store.begin_cycle()
    store.sync("s", [mk_share("a", 650)])       # PRICE_DROP
    _close(store, ["a"], days_ago=45)
    (d,) = store.archive_candidates(older_than_days=30)
    assert [e["type"] for e in d["events"]] == ["NEW", "PRICE_DROP", "GONE"]
    assert (d["events"][1]["old"], d["events"][1]["new"]) == (700, 650)
    assert "raw_json" not in d and "detail_json" not in d


def test_prune_raw_json_only_touches_archived_rows(store):
    store.begin_cycle()
    store.sync("s", [mk_share("arch", 700), mk_share("live", 700)])
    store._db.execute("UPDATE listings SET raw_json='{\"big\": 1}'")
    _close(store, ["arch"], days_ago=45)
    store.mark_archived(["arch"])
    assert store.prune_raw_json() == 1
    raw = {r["id"]: r["raw_json"] for r in store._db.execute("SELECT id, raw_json FROM listings")}
    assert raw["arch"] == "{}"
    assert raw["live"] == '{"big": 1}'          # a live listing keeps its payload
    assert store.prune_raw_json() == 0          # idempotent


def test_a_listing_that_comes_back_can_be_archived_again_when_it_closes_again(store):
    store.begin_cycle()
    store.sync("s", [mk_share("a", 700)])
    _close(store, ["a"], days_ago=45)
    store.mark_archived(["a"])
    store.begin_cycle()
    store.sync("s", [mk_share("a", 700)])       # BACK on the market
    assert store._db.execute("SELECT archived_at FROM listings WHERE id='a'").fetchone()[0] is None
    _close(store, ["a"], days_ago=45)
    assert [d["id"] for d in store.archive_candidates(older_than_days=30)] == ["a"]


def test_purge_candidates_only_archived_rows_closed_long_enough(store):
    store.begin_cycle()
    store.sync("s", [mk_share(i, 700) for i in ("old", "recent", "unarch", "live")])
    _close(store, ["old", "unarch"], days_ago=45)
    _close(store, ["recent"], days_ago=5)
    store.mark_archived(["old", "recent"])
    # not archived yet = its final state isn't in the archive file: keep it
    assert store.purge_candidates(older_than_days=30) == ["old"]


def test_delete_listings_removes_only_closed_rows_and_keeps_events(store):
    store.begin_cycle()
    store.sync("s", [mk_share("gone", 700), mk_share("live", 700)])
    _close(store, ["gone"], days_ago=45)
    assert store.delete_listings(["gone", "live"]) == 1    # a live row is never deleted
    ids = {r["id"] for r in store._db.execute("SELECT id FROM listings")}
    assert ids == {"live"}
    # events.json is built from the events table alone, so the history stays
    n = store._db.execute("SELECT COUNT(*) FROM events WHERE listing_id='gone'").fetchone()[0]
    assert n == 2                                           # NEW + GONE


def test_a_purged_listing_that_comes_back_is_simply_new_again(store):
    store.begin_cycle()
    store.sync("s", [mk_share("a", 700)])
    _close(store, ["a"], days_ago=45)
    store.mark_archived(["a"])
    store.delete_listings(["a"])
    store.begin_cycle()
    store.sync("s", [mk_share("a", 700)])
    row = store._db.execute("SELECT active, archived_at FROM listings WHERE id='a'").fetchone()
    assert (row["active"], row["archived_at"]) == (1, None)


def test_vacuum_shrinks_the_file_after_a_purge(tmp_path):
    import os
    path = str(tmp_path / "v.db")
    s = Store(path)
    s.begin_cycle()
    s.sync("s", [replace(mk_share(f"x{i}", 700), raw={"pad": "y" * 4000}) for i in range(300)])
    _close(s, [f"x{i}" for i in range(300)], days_ago=45)
    s.mark_archived([f"x{i}" for i in range(300)])
    s.delete_listings([f"x{i}" for i in range(300)])
    before = os.path.getsize(path)
    s.vacuum()
    s.close()
    assert os.path.getsize(path) < before / 2



# -- coordinates: never wiped by a re-sync, recoverable from the detail page ---

def _located(id, price, lat=53.3, lng=-6.2):
    return replace(mk_share(id, price), lat=lat, lng=lng)


def test_resync_without_coordinates_does_not_wipe_the_ones_we_have(store):
    # daft's search results often omit `point`; that must not overwrite the
    # coordinates an earlier result (or the detail page) already gave us.
    store.begin_cycle()
    store.sync("s", [_located("a", 700)])
    store.begin_cycle()
    store.sync("s", [_located("a", 700, lat=None, lng=None)])
    got = store.get_listing("a")
    assert (got.lat, got.lng) == (53.3, -6.2)


def test_resync_with_new_coordinates_still_updates_them(store):
    store.begin_cycle()
    store.sync("s", [_located("a", 700)])
    store.begin_cycle()
    store.sync("s", [_located("a", 700, lat=53.4, lng=-6.3)])
    assert (store.get_listing("a").lat, store.get_listing("a").lng) == (53.4, -6.3)


def test_needs_coords_lists_only_active_daft_listings_without_them(store):
    kj = replace(mk_share("kj", 700), lat=None, lng=None, source="kijiji")
    store.begin_cycle()
    store.sync("s", [_located("has", 700), _located("no", 700, None, None), kj])
    assert store.needs_coords(limit=10) == ["no"]   # not the located one, not kijiji


def test_apply_coords_sets_them_marks_the_attempt_and_is_not_asked_again(store):
    store.begin_cycle()
    store.sync("s", [_located("no", 700, None, None)])
    store.apply_coords("no", 51.9, -8.47)
    assert (store.get_listing("no").lat, store.get_listing("no").lng) == (51.9, -8.47)
    assert store.needs_coords(limit=10) == []


def test_a_detail_page_without_coordinates_is_asked_once_not_every_cycle(store):
    store.begin_cycle()
    store.sync("s", [_located("no", 700, None, None)])
    assert store.needs_coords(limit=10) == ["no"]
    store.apply_coords("no", None, None)             # asked, page had none either
    assert store.needs_coords(limit=10) == []


def test_apply_coords_never_overwrites_existing_ones(store):
    store.begin_cycle()
    store.sync("s", [_located("a", 700)])
    store.apply_coords("a", 1.0, 2.0)
    assert (store.get_listing("a").lat, store.get_listing("a").lng) == (53.3, -6.2)
