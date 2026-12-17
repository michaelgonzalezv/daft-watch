from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from daftwatch.models import Listing

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    id TEXT PRIMARY KEY,
    category TEXT,
    title TEXT,
    url TEXT,
    price_eur INTEGER,
    beds INTEGER,
    baths INTEGER,
    property_type TEXT,
    area TEXT,
    county TEXT,
    lat REAL,
    lng REAL,
    raw_json TEXT,
    first_seen TEXT,
    last_seen TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    missing_cycles INTEGER NOT NULL DEFAULT 0,
    source TEXT DEFAULT 'daft',
    currency TEXT DEFAULT 'EUR',
    price_native INTEGER DEFAULT 0,
    price_weekly INTEGER,
    first_published TEXT,
    last_updated TEXT,
    sharing_with INTEGER,
    rooms_available INTEGER,
    preferences TEXT,
    owner_occupied INTEGER,
    available_from TEXT,
    bathroom_type TEXT,
    description TEXT,
    room_type TEXT,
    city TEXT,
    detail_json TEXT,
    detail_fetched INTEGER NOT NULL DEFAULT 0,
    previous_price INTEGER,
    agent_phone TEXT,
    agent_name TEXT,
    country TEXT DEFAULT 'Ireland',
    archived_at TEXT,
    coords_tried INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id TEXT,
    type TEXT,
    old_price INTEGER,
    new_price INTEGER,
    detected_at TEXT
);
CREATE TABLE IF NOT EXISTS notified (
    event_id INTEGER PRIMARY KEY,
    sent_at TEXT
);
CREATE TABLE IF NOT EXISTS price_history (
    date TEXT,
    city TEXT,
    category TEXT,
    count INTEGER,
    p25 INTEGER,
    median INTEGER,
    p75 INTEGER,
    PRIMARY KEY (date, city, category)
);
PRAGMA user_version = 8;
"""

_SCHEMA_VERSION = 8

# Columns added to an existing older DB by ``_migrate``. Keep in sync with the
# ``CREATE TABLE listings`` block above. Any column missing from an existing
# table is added regardless of the recorded version, so a single flat list
# covers every upgrade step (v1->v2 added the first batch, v2->v3 adds
# ``previous_price``).
_ADDED_COLUMNS = [
    ("source", "TEXT DEFAULT 'daft'"),
    ("currency", "TEXT DEFAULT 'EUR'"),
    ("price_native", "INTEGER DEFAULT 0"),
    ("price_weekly", "INTEGER"),
    ("first_published", "TEXT"),
    ("last_updated", "TEXT"),
    ("sharing_with", "INTEGER"),
    ("rooms_available", "INTEGER"),
    ("preferences", "TEXT"),
    ("owner_occupied", "INTEGER"),
    ("available_from", "TEXT"),
    ("bathroom_type", "TEXT"),
    ("description", "TEXT"),
    ("room_type", "TEXT"),
    ("city", "TEXT"),
    ("detail_json", "TEXT"),
    ("detail_fetched", "INTEGER NOT NULL DEFAULT 0"),
    ("previous_price", "INTEGER"),
    ("agent_phone", "TEXT"),
    ("agent_name", "TEXT"),
    ("country", "TEXT DEFAULT 'Ireland'"),
    ("archived_at", "TEXT"),
    ("coords_tried", "INTEGER NOT NULL DEFAULT 0"),
]


@dataclass(frozen=True)
class Event:
    id: int | None
    listing_id: str
    type: str
    old_price: int | None
    new_price: int | None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _bit(value: bool | None) -> int | None:
    """bool -> 0/1, None -> None (for nullable 3-state INTEGER columns)."""
    if value is None:
        return None
    return int(bool(value))


def _migrate(db: sqlite3.Connection) -> None:
    """Bring an existing DB up to the current schema version.

    Runs before ``executescript(SCHEMA)`` so the version check is meaningful:
    a fresh DB has no ``listings`` table yet and is left to ``SCHEMA``; an older
    or partially-migrated DB gets each missing column added and the version
    stamped.
    """
    has_table = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='listings'"
    ).fetchone()
    if not has_table:
        return
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version >= _SCHEMA_VERSION:
        return
    existing = {r[1] for r in db.execute("PRAGMA table_info(listings)")}
    country_is_new = "country" not in existing
    for name, decl in _ADDED_COLUMNS:
        if name not in existing:
            db.execute(f"ALTER TABLE listings ADD COLUMN {name} {decl}")
    if country_is_new:
        # ADD COLUMN backfills every existing row with the 'Ireland' default,
        # which is wrong for any row already scraped from a non-daft source —
        # repair those from the source they were actually fetched from.
        db.execute(
            "UPDATE listings SET country='Canada' WHERE source='kijiji'"
        )
    db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
    db.commit()


def _row_to_listing(row: sqlite3.Row) -> Listing:
    distances: dict[str, float] = {}
    raw_detail = row["detail_json"]
    if raw_detail:
        try:
            parsed = json.loads(raw_detail)
            if isinstance(parsed, dict) and isinstance(parsed.get("distances_km"), dict):
                distances = parsed["distances_km"]
        except (ValueError, TypeError):
            distances = {}
    owner = row["owner_occupied"]
    return Listing(
        id=row["id"], category=row["category"], title=row["title"],
        url=row["url"], price_eur=row["price_eur"], beds=row["beds"],
        baths=row["baths"], property_type=row["property_type"],
        area=row["area"], county=row["county"], lat=row["lat"], lng=row["lng"],
        raw={},
        source=row["source"] or "daft",
        currency=row["currency"] or "EUR",
        country=row["country"] or "Ireland",
        price_native=row["price_native"] or 0,
        price_weekly=row["price_weekly"],
        first_published=row["first_published"],
        last_updated=row["last_updated"],
        sharing_with=row["sharing_with"],
        rooms_available=row["rooms_available"],
        preferences=row["preferences"],
        owner_occupied=None if owner is None else bool(owner),
        available_from=row["available_from"],
        bathroom_type=row["bathroom_type"],
        description=row["description"],
        room_type=row["room_type"],
        city=row["city"],
        previous_price=row["previous_price"],
        agent_phone=row["agent_phone"],
        agent_name=row["agent_name"],
        first_seen=row["first_seen"],
        last_seen=row["last_seen"],
        distances_km=distances,
        detail_fetched=bool(row["detail_fetched"]),
    )


class Store:
    def __init__(self, path: str):
        self._db = sqlite3.connect(path)
        self._db.row_factory = sqlite3.Row
        _migrate(self._db)
        self._db.executescript(SCHEMA)
        self._db.commit()
        self._seen: set[str] = set()

    def close(self) -> None:
        self._db.close()

    def begin_cycle(self) -> None:
        self._seen = set()

    def seen_this_cycle(self) -> set[str]:
        return set(self._seen)

    def _record_event(
        self, listing_id: str, type_: str,
        old_price: int | None, new_price: int | None,
    ) -> Event:
        cur = self._db.execute(
            "INSERT INTO events (listing_id, type, old_price, new_price, detected_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (listing_id, type_, old_price, new_price, _now()),
        )
        return Event(cur.lastrowid, listing_id, type_, old_price, new_price)

    def sync(self, search_name: str, listings: list[Listing]) -> list[Event]:
        events: list[Event] = []
        now = _now()
        for l in listings:
            self._seen.add(l.id)
            row = self._db.execute(
                "SELECT price_eur, active, previous_price FROM listings WHERE id = ?",
                (l.id,),
            ).fetchone()
            detail_json = json.dumps({"distances_km": l.distances_km})
            if row is None:
                self._db.execute(
                    "INSERT INTO listings (id, category, title, url, price_eur, beds, "
                    "baths, property_type, area, county, lat, lng, raw_json, "
                    "first_seen, last_seen, active, missing_cycles, "
                    "source, currency, price_native, price_weekly, first_published, "
                    "last_updated, sharing_with, rooms_available, preferences, "
                    "owner_occupied, available_from, bathroom_type, description, "
                    "room_type, city, detail_json, detail_fetched, country) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,0,"
                    "?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (l.id, l.category, l.title, l.url, l.price_eur, l.beds, l.baths,
                     l.property_type, l.area, l.county, l.lat, l.lng,
                     json.dumps(l.raw, default=str), now, now,
                     l.source, l.currency, l.price_native, l.price_weekly,
                     l.first_published, l.last_updated, l.sharing_with,
                     l.rooms_available, l.preferences, _bit(l.owner_occupied),
                     l.available_from, l.bathroom_type, l.description,
                     l.room_type, l.city, detail_json, int(bool(l.detail_fetched)),
                     l.country),
                )
                events.append(self._record_event(l.id, "NEW", None, l.price_eur))
                continue

            old_price = row["price_eur"]
            was_active = row["active"]
            # previous_price records the last price this listing had before its
            # most recent change, so the dashboard can show "was €X ↑/↓". It is
            # left untouched while the price holds steady.
            price_moved = bool(l.price_eur and old_price and l.price_eur != old_price)
            previous_price = old_price if price_moved else row["previous_price"]
            # Only search-page-derived fields are refreshed here; detail columns
            # (sharing_with, ...), detail_json, detail_fetched and city are owned
            # by apply_detail / set_distances / set_city and must survive a
            # re-sync. preferences is the one exception: daft never sets it at
            # this stage (only apply_detail does, from propertyOverview), but
            # Kijiji's to_listing() derives it from title/description right
            # here every cycle (no structured field to enrich later) — so an
            # unconditional overwrite would have been fine for Kijiji and
            # correct for daft too (always None from daft's to_listing), EXCEPT
            # a plain re-sync of an EXISTING row is not a no-op: it would blow
            # away whatever apply_detail had already set for a daft listing.
            # COALESCE keeps a real incoming value (either source) and falls
            # back to whatever's already stored when this cycle has nothing.
            self._db.execute(
                "UPDATE listings SET title=?, url=?, price_eur=?, beds=?, baths=?, "
                "property_type=?, area=?, county=?, "
                # COALESCE: a later search result without `point` (daft omits
                # it for a big share of listings) must not overwrite the
                # coordinates an earlier one — or the detail page — gave us.
                "lat=COALESCE(?, lat), lng=COALESCE(?, lng), raw_json=?, "
                "last_seen=?, active=1, missing_cycles=0, "
                "source=?, currency=?, price_native=?, price_weekly=?, "
                "first_published=?, room_type=?, previous_price=?, country=?, "
                "preferences=COALESCE(?, preferences), archived_at=NULL WHERE id=?",
                (l.title, l.url, l.price_eur, l.beds, l.baths, l.property_type,
                 l.area, l.county, l.lat, l.lng, json.dumps(l.raw, default=str),
                 now, l.source, l.currency, l.price_native, l.price_weekly,
                 l.first_published, l.room_type, previous_price, l.country,
                 l.preferences, l.id),
            )
            if not was_active:
                events.append(self._record_event(l.id, "BACK", old_price, l.price_eur))
            elif price_moved:
                kind = "PRICE_DROP" if l.price_eur < old_price else "PRICE_UP"
                events.append(self._record_event(l.id, kind, old_price, l.price_eur))
        self._db.commit()
        return events

    def get_listing(self, listing_id: str) -> Listing | None:
        row = self._db.execute(
            "SELECT * FROM listings WHERE id = ?", (listing_id,)
        ).fetchone()
        if row is None:
            return None
        return _row_to_listing(row)

    def active_listings(self) -> list[Listing]:
        rows = self._db.execute(
            "SELECT * FROM listings WHERE active = 1 ORDER BY first_seen ASC, id ASC"
        ).fetchall()
        return [_row_to_listing(r) for r in rows]

    def export_listings(
        self, gone_within_days: int, keep_ids: frozenset[str] = frozenset()
    ) -> list[Listing]:
        """Active listings, plus ones that went off-market within
        *gone_within_days*, plus any off-market listing whose id is in
        *keep_ids* regardless of how long ago it went off-market — the
        dashboard's ♥ favourites, which the caller looks up via
        ``fetch_watchlist`` and which should never quietly vanish. Off-market
        rows carry ``status`` and ``off_market_since``.
        """
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=gone_within_days)
        ).isoformat()
        keep_clause = ""
        params: list[str] = [cutoff]
        if keep_ids:
            keep_clause = f" OR l.id IN ({','.join('?' * len(keep_ids))})"
            params.extend(keep_ids)
        rows = self._db.execute(
            "SELECT l.*, ("
            "  SELECT MAX(e.detected_at) FROM events e"
            "  WHERE e.listing_id = l.id AND e.type = 'GONE'"
            ") AS gone_at "
            "FROM listings l "
            "WHERE l.active = 1 OR ("
            "  SELECT MAX(e.detected_at) FROM events e"
            "  WHERE e.listing_id = l.id AND e.type = 'GONE'"
            ") >= ?" + keep_clause + " "
            "ORDER BY l.first_seen ASC, l.id ASC",
            params,
        ).fetchall()
        out: list[Listing] = []
        for r in rows:
            listing = _row_to_listing(r)
            if not r["active"]:
                listing = replace(
                    listing,
                    status="off_market",
                    off_market_since=r["gone_at"] or r["last_seen"],
                )
            out.append(listing)
        return out

    def archive_candidates(self, older_than_days: int) -> list[dict]:
        """Closed (off-market) listings last seen more than *older_than_days*
        ago that haven't been archived yet, each as a plain dict of its
        columns plus an ``events`` list (oldest first) — everything
        ``archive.build_record`` needs. ``raw_json``/``detail_json`` are left
        out on purpose: raw_json is never read back anywhere, and the one
        thing worth keeping from detail_json (distances) is passed as
        ``distances_km``.
        """
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=older_than_days)
        ).isoformat()
        rows = self._db.execute(
            "SELECT * FROM listings WHERE active = 0 AND archived_at IS NULL "
            "AND last_seen < ? ORDER BY last_seen, id",
            (cutoff,),
        ).fetchall()
        out = []
        for r in rows:
            d = {k: r[k] for k in r.keys() if k not in ("raw_json", "detail_json")}
            distances: dict = {}
            if r["detail_json"]:
                try:
                    parsed = json.loads(r["detail_json"])
                    if isinstance(parsed, dict) and isinstance(parsed.get("distances_km"), dict):
                        distances = parsed["distances_km"]
                except (ValueError, TypeError):
                    pass
            d["distances_km"] = distances
            d["events"] = []
            out.append(d)
        by_id = {d["id"]: d for d in out}
        ids = list(by_id)
        for i in range(0, len(ids), 500):  # stay under SQLite's bound-variable cap
            chunk = ids[i:i + 500]
            q = ",".join("?" * len(chunk))
            for e in self._db.execute(
                "SELECT listing_id, type, old_price, new_price, detected_at FROM events "
                f"WHERE listing_id IN ({q}) ORDER BY detected_at, id",
                chunk,
            ):
                by_id[e["listing_id"]]["events"].append({
                    "at": e["detected_at"], "type": e["type"],
                    "old": e["old_price"], "new": e["new_price"],
                })
        return out

    def mark_archived(self, listing_ids: list[str]) -> None:
        when = _now()
        for i in range(0, len(listing_ids), 500):
            chunk = listing_ids[i:i + 500]
            q = ",".join("?" * len(chunk))
            self._db.execute(
                f"UPDATE listings SET archived_at = ? WHERE id IN ({q})", [when, *chunk]
            )
        self._db.commit()

    def prune_raw_json(self) -> int:
        """Blank the stored raw adapter payload of every already-archived
        listing (the features, description and price path live in the
        archive and in their own columns). Returns how many rows changed.
        Pages freed here are reused by future inserts, so the file simply
        stops growing for a while — no VACUUM, which would rewrite the whole
        file and blow up the per-commit git delta on the db-state branch.
        """
        cur = self._db.execute(
            "UPDATE listings SET raw_json = '{}' "
            "WHERE archived_at IS NOT NULL AND raw_json IS NOT NULL AND raw_json != '{}'"
        )
        self._db.commit()
        return cur.rowcount

    def purge_candidates(self, older_than_days: int) -> list[str]:
        """Ids of archived, still-closed listings last seen more than
        *older_than_days* ago. Their final state is already in the archive
        file, and no export reads an off-market row except a ♥ favourite —
        the caller must leave those out before ``delete_listings``.
        """
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=older_than_days)
        ).isoformat()
        rows = self._db.execute(
            "SELECT id FROM listings WHERE active = 0 AND archived_at IS NOT NULL "
            "AND last_seen < ? ORDER BY last_seen, id",
            (cutoff,),
        ).fetchall()
        return [r["id"] for r in rows]

    def delete_listings(self, listing_ids: list[str]) -> int:
        """Delete closed listings' rows (a live one is never touched). Their
        events stay: events.json is built from the events table alone, and
        keeping the notified marks means nothing is re-sent. One that comes
        back later is simply NEW again. Returns how many rows were deleted.
        """
        n = 0
        for i in range(0, len(listing_ids), 500):  # stay under SQLite's bound-variable cap
            chunk = listing_ids[i:i + 500]
            q = ",".join("?" * len(chunk))
            cur = self._db.execute(
                f"DELETE FROM listings WHERE active = 0 AND id IN ({q})", chunk
            )
            n += cur.rowcount
        self._db.commit()
        return n

    def vacuum(self) -> None:
        """Rewrite the file to drop the free pages left behind by
        ``prune_raw_json``. Run occasionally (weekly), never every cycle —
        it rewrites the whole file and inflates the db-state git delta.
        """
        self._db.commit()
        self._db.execute("VACUUM")

    def events_history(self, days: int) -> dict[str, list[dict]]:
        """All events from the last *days*, grouped by listing id and ordered
        oldest-first: ``{id: [{type, old_price, new_price, at}, ...]}``.
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        rows = self._db.execute(
            "SELECT listing_id, type, old_price, new_price, detected_at "
            "FROM events WHERE detected_at >= ? ORDER BY id ASC",
            (cutoff,),
        ).fetchall()
        out: dict[str, list[dict]] = {}
        for r in rows:
            out.setdefault(r["listing_id"], []).append(
                {
                    "type": r["type"],
                    "old_price": r["old_price"],
                    "new_price": r["new_price"],
                    "at": r["detected_at"],
                }
            )
        return out

    def needs_detail(self, price_cap: int, limit: int | None = None) -> list[str]:
        sql = (
            "SELECT id FROM listings WHERE active = 1 AND detail_fetched = 0 "
            "AND price_eur > 0 AND price_eur <= ? ORDER BY first_seen ASC, id ASC"
        )
        params: list[object] = [price_cap]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [r[0] for r in self._db.execute(sql, params).fetchall()]

    def needs_coords(self, limit: int) -> list[str]:
        """Active daft listings with no coordinates that we haven't already
        tried to recover from their detail page (``coords_tried``) — so a
        detail page that also lacks them is asked once, not every cycle."""
        return [
            r[0] for r in self._db.execute(
                "SELECT id FROM listings WHERE active = 1 AND source = 'daft' "
                "AND (lat IS NULL OR lng IS NULL) AND coords_tried = 0 "
                "ORDER BY first_seen ASC, id ASC LIMIT ?",
                (limit,),
            ).fetchall()
        ]

    def apply_coords(
        self, listing_id: str, lat: float | None, lng: float | None
    ) -> None:
        """Record coordinates recovered from a detail page (never overwriting
        ones already there) and mark the attempt, found or not."""
        self._db.execute(
            "UPDATE listings SET lat = COALESCE(lat, ?), lng = COALESCE(lng, ?), "
            "coords_tried = 1 WHERE id = ?",
            (lat, lng, listing_id),
        )
        self._db.commit()

    def apply_detail(self, listing_id: str, fields: dict) -> None:
        self._db.execute(
            "UPDATE listings SET sharing_with=?, rooms_available=?, preferences=?, "
            "owner_occupied=?, available_from=?, bathroom_type=?, description=?, "
            "last_updated=?, agent_phone=?, agent_name=?, detail_fetched=1 WHERE id=?",
            (
                fields.get("sharing_with"),
                fields.get("rooms_available"),
                fields.get("preferences"),
                _bit(fields.get("owner_occupied")),
                fields.get("available_from"),
                fields.get("bathroom_type"),
                fields.get("description"),
                fields.get("last_updated"),
                fields.get("agent_phone"),
                fields.get("agent_name"),
                listing_id,
            ),
        )
        self._db.commit()

    def _set_distances_nocommit(
        self, listing_id: str, distances: dict[str, float]
    ) -> None:
        row = self._db.execute(
            "SELECT detail_json FROM listings WHERE id = ?", (listing_id,)
        ).fetchone()
        if row is None:
            return
        data: dict = {}
        if row["detail_json"]:
            try:
                loaded = json.loads(row["detail_json"])
                if isinstance(loaded, dict):
                    data = loaded
            except (ValueError, TypeError):
                data = {}
        merged = dict(data.get("distances_km") or {})
        merged.update(distances)
        data["distances_km"] = merged
        self._db.execute(
            "UPDATE listings SET detail_json = ? WHERE id = ?",
            (json.dumps(data), listing_id),
        )

    def set_distances(self, listing_id: str, distances: dict[str, float]) -> None:
        self._set_distances_nocommit(listing_id, distances)
        self._db.commit()

    def _set_city_nocommit(self, listing_id: str, city: str | None) -> None:
        self._db.execute(
            "UPDATE listings SET city = ? WHERE id = ?", (city, listing_id)
        )

    def set_city(self, listing_id: str, city: str | None) -> None:
        self._set_city_nocommit(listing_id, city)
        self._db.commit()

    def set_cities_and_distances(
        self, mapping: dict[str, tuple[str | None, float | None]]
    ) -> None:
        """Persist ``{listing_id: (city, centre_distance_km)}`` in one commit.

        A ``None`` distance updates only the city (no centre distance known).
        """
        for listing_id, (city, dist) in mapping.items():
            self._set_city_nocommit(listing_id, city)
            if dist is not None:
                self._set_distances_nocommit(listing_id, {"centre": dist})
        self._db.commit()

    def finish_cycle(
        self, gone_after_cycles: int, confirm_sources: frozenset[str] = frozenset()
    ) -> list[Event]:
        """GONE sweep: an active listing missing from *gone_after_cycles*
        cycles in a row is marked GONE — except for *confirm_sources*, whose
        searches are read only one page deep (Kijiji: ~45 newest ads per
        city). There, missing from the search only means newer ads pushed it
        down, so it just counts the miss; the runner confirms a real removal
        on the ad's own page (needs_gone_check / mark_gone)."""
        events: list[Event] = []
        rows = self._db.execute(
            "SELECT id, price_eur, missing_cycles, source FROM listings WHERE active = 1"
        ).fetchall()
        for row in rows:
            if row["id"] in self._seen:
                continue
            new_missing = row["missing_cycles"] + 1
            if new_missing >= gone_after_cycles and row["source"] not in confirm_sources:
                self._db.execute(
                    "UPDATE listings SET active = 0, missing_cycles = ? WHERE id = ?",
                    (new_missing, row["id"]),
                )
                events.append(
                    self._record_event(row["id"], "GONE", row["price_eur"], None)
                )
            else:
                self._db.execute(
                    "UPDATE listings SET missing_cycles = ? WHERE id = ?",
                    (new_missing, row["id"]),
                )
        self._db.commit()
        return events

    def needs_gone_check(
        self, source: str, unseen_before: str, limit: int
    ) -> list[tuple[str, str]]:
        """``(id, url)`` of active *source* listings last seen live before
        *unseen_before* (ISO timestamp), longest-unseen first — the ones
        whose ad page should be checked for a removal. A check that finds
        the ad still live re-syncs it (last_seen = now), so the queue rotates."""
        rows = self._db.execute(
            "SELECT id, url FROM listings WHERE active = 1 AND source = ? "
            "AND last_seen < ? ORDER BY last_seen ASC, id ASC LIMIT ?",
            (source, unseen_before, limit),
        ).fetchall()
        return [(r["id"], r["url"] or "") for r in rows]

    def mark_gone(self, listing_id: str) -> Event:
        """Mark one listing GONE now (its ad page confirmed the removal)."""
        row = self._db.execute(
            "SELECT price_eur FROM listings WHERE id = ?", (listing_id,)
        ).fetchone()
        self._db.execute("UPDATE listings SET active = 0 WHERE id = ?", (listing_id,))
        ev = self._record_event(listing_id, "GONE", row["price_eur"] if row else None, None)
        self._db.commit()
        return ev

    def pending_events(self) -> list[Event]:
        rows = self._db.execute(
            "SELECT e.id, e.listing_id, e.type, e.old_price, e.new_price "
            "FROM events e LEFT JOIN notified n ON n.event_id = e.id "
            "WHERE n.event_id IS NULL ORDER BY e.id"
        ).fetchall()
        return [
            Event(r["id"], r["listing_id"], r["type"], r["old_price"], r["new_price"])
            for r in rows
        ]

    def snapshot_prices(
        self,
        date_str: str,
        fx_usd: dict[str, float],
        exclude_ids: frozenset[str] = frozenset(),
    ) -> None:
        """Record today's price distribution (USD) per (city, category) from
        the active set. Idempotent for a given date — a re-run overwrites it.

        Uses price_native/currency converted through *fx_usd*, not the
        legacy price_eur column: for a Kijiji listing, price_eur actually
        holds the raw CAD price unconverted (a holdover field name from
        before Canada existed) — bucketing by it mixed CAD numbers into
        what the dashboard's Market chart labelled as EUR. A row whose
        currency isn't in fx_usd is skipped, same as compute_comparison, and
        so is any id in *exclude_ids* (listings flagged as price outliers —
        one €9,100 "room" would otherwise drag its city's p75 up).
        """
        rows = self._db.execute(
            "SELECT id, city, category, price_native, currency FROM listings "
            "WHERE active = 1 AND price_native > 0 AND city IS NOT NULL"
        ).fetchall()
        buckets: dict[tuple[str, str], list[int]] = {}
        for r in rows:
            rate = fx_usd.get(r["currency"])
            if rate is None or r["id"] in exclude_ids:
                continue
            buckets.setdefault((r["city"], r["category"]), []).append(
                round(r["price_native"] * rate)
            )
        for (city, category), prices in buckets.items():
            prices.sort()
            n = len(prices)

            def _pct(q: float) -> int:
                return prices[min(n - 1, int(n * q))]

            self._db.execute(
                "INSERT OR REPLACE INTO price_history "
                "(date, city, category, count, p25, median, p75) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (date_str, city, category, n, _pct(0.25), _pct(0.5), _pct(0.75)),
            )
        self._db.commit()

    def price_history_rows(self, days: int) -> list[dict]:
        cutoff = (
            datetime.now(timezone.utc).date() - timedelta(days=days)
        ).isoformat()
        rows = self._db.execute(
            "SELECT date, city, category, count, p25, median, p75 "
            "FROM price_history WHERE date >= ? ORDER BY date ASC, city ASC",
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]

    def dump_sql(self, path: str) -> None:
        """Write a plain-SQL dump of the whole DB (``sqlite3 db < dump`` to
        restore). Atomic: goes to ``path + '.tmp'`` then ``os.replace``.
        """
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                for line in self._db.iterdump():
                    fh.write(line + "\n")
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def mark_notified(self, event_ids: list[int]) -> None:
        now = _now()
        self._db.executemany(
            "INSERT OR IGNORE INTO notified (event_id, sent_at) VALUES (?, ?)",
            [(eid, now) for eid in event_ids],
        )
        self._db.commit()
