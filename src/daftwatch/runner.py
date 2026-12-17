from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from daftwatch import export, filters, geo
from daftwatch.archive import archive_closed
from daftwatch.adapter import (
    _DAFT_BASE,
    AdapterError,
    RateLimited,
    SearchAdapter,
    parse_detail,
)
from daftwatch.config import Config
from daftwatch.export import _date_desc_key
from daftwatch.fx import fetch_rates_usd
from daftwatch.kijiji_adapter import parse_detail as parse_kijiji_detail
from daftwatch.kijiji_adapter import to_listing as kijiji_to_listing
from daftwatch.notify import EmailNotifier
from daftwatch.outliers import flag_outliers
from daftwatch.regression import compute_comparison
from daftwatch.store import Store
from daftwatch.watchlist import fetch_watchlist, fetch_watchlist_strict


@dataclass
class CycleResult:
    events_sent: int = 0
    searches_failed: list[str] = field(default_factory=list)
    adapter_broken: bool = False
    # None when publishing is not configured; True/False = did this cycle's
    # export.write_json + git_publish succeed.
    publish_ok: bool | None = None


def export_and_publish(
    config: Config,
    store: Store,
    logger: logging.Logger,
    fx_fetcher: Callable[[list[str]], dict[str, float]] | None = None,
) -> bool | None:
    """Read whatever is already in *store* and (re)compute + publish every
    dashboard export: listings.json, events.json, history.json, compare.json.
    Touches no adapter and does no scraping — DB read + numpy/JSON work only,
    sub-second even at ~1300 listings. This is the fast path: rerun after a
    change to export.py/regression.py/the frontend without waiting on a
    fresh, rate-limited scrape. A request for a field the DB doesn't have yet
    still needs a real ``run``/``loop`` cycle first — this only republishes
    what scraping has already put in the DB.

    None when publishing is not configured; True/False otherwise (mirrors
    ``CycleResult.publish_ok``).
    """
    if config.publish is None:
        return None
    try:
        now = datetime.now(timezone.utc)
        # ♥ favourites (the dashboard's Archive tab: off-market rooms you
        # starred, kept forever instead of falling off after
        # export_gone_within_days) must survive every filter below too, not
        # just the day cutoff — an old favourite whose last known price
        # happens to sit above max_price, or whose title trips
        # keywords_exclude, would otherwise still quietly vanish. Filter
        # everything else as normal, then add the favourites back
        # unconditionally.
        watched = fetch_watchlist(config.watchlist_api, config.watchlist_key)
        raw_listings = store.export_listings(
            config.export_gone_within_days, keep_ids=frozenset(watched)
        )
        kept = [l for l in raw_listings if l.id in watched]
        rest = [l for l in raw_listings if l.id not in watched]
        # daft's rentalPrice_to URL param filters on the NATIVE (often
        # weekly) price, so price-ineligible listings come back. Apply the
        # monthly max_price / keyword cut to the JSON too — but NOT
        # max_sharing_with: the dashboard has its own adjustable house-size
        # control and wants every price-eligible listing.
        export_listings = kept + filters.apply(
            rest,
            {k: v for k, v in config.filters.items() if k != "max_sharing_with"},
        )
        # Flag (never drop) listings priced far above their city's median —
        # they stay in listings.json for the dashboard to grey out, but the
        # regression, city ranges and price history all skip them.
        export_listings = flag_outliers(
            export_listings, config.outlier_multiplier, config.outlier_min_sample
        )
        outlier_ids = frozenset(l.id for l in export_listings if l.outlier_x is not None)
        # not a bound default (`= fetch_rates_usd`): resolving the bare
        # name here, at call time, off this module's globals lets tests
        # monkeypatch daftwatch.runner.fetch_rates_usd once instead of
        # threading a fake through every publish-exercising call site.
        fx_usd = (fx_fetcher or fetch_rates_usd)(
            sorted({l.currency for l in export_listings})
        )
        wrote = export.write_json(
            config.publish.json_path, export_listings, now.isoformat(),
            fx_usd=fx_usd,
        )

        rels = [config.publish.file_rel]
        if config.publish.events_path and config.publish.events_rel:
            history = store.events_history(config.events_history_days)
            if export.write_events_json(
                config.publish.events_path, history, now.isoformat(),
                only_ids=[l.id for l in export_listings],
            ):
                wrote = True
            rels.append(config.publish.events_rel)

        if config.publish.history_path and config.publish.history_rel:
            store.snapshot_prices(now.date().isoformat(), fx_usd, exclude_ids=outlier_ids)
            rows = store.price_history_rows(config.price_history_days)
            if export.write_history_json(
                config.publish.history_path, rows, now.isoformat()
            ):
                wrote = True
            rels.append(config.publish.history_rel)

        if config.publish.compare_path and config.publish.compare_rel:
            comparison = compute_comparison(
                export_listings, fx_usd, outlier_multiplier=config.outlier_multiplier
            )
            if export.write_compare_json(config.publish.compare_path, comparison):
                wrote = True
            rels.append(config.publish.compare_rel)

        if not wrote:
            # nothing changed on disk -> no commit needed, not a failure
            return True
        return export.git_publish(
            config.publish.repo_dir,
            rels,
            f"data: rentals listings {now:%Y-%m-%d %H:%M}",
            config.publish.git_push,
        )
    except Exception:
        logger.exception("export/publish failed")
        return False


# Sources whose search is read only one page deep, so "missing from the
# search" is not evidence of removal. Measured 2026-12-17: 17 of 23 Kijiji
# ads freshly marked GONE by the old absence rule were still live on
# kijiji.ca, just pushed off page 1 by newer ads; most came "BACK" hours
# later when the poster bumped them.
_CONFIRM_GONE_SOURCES = frozenset({"kijiji"})


def _confirm_kijiji_gone(
    config: Config, store: Store, adapter: SearchAdapter, logger: logging.Logger
) -> None:
    """Check the ad page of Kijiji listings not seen live for
    kijiji_recheck_hours, longest-unseen first, up to kijiji_check_per_cycle.
    Gone on Kijiji -> GONE. Still live -> re-synced from the page, which
    refreshes last_seen (so it rotates to the back of the queue) and records a
    price change like a search hit would. A 429 / challenge page stops the
    checks for this cycle; anything unchecked simply waits for the next one."""
    check = getattr(adapter, "check", None)
    if check is None or config.kijiji_check_per_cycle <= 0:
        return
    cutoff = (
        datetime.now(timezone.utc) - timedelta(hours=config.kijiji_recheck_hours)
    ).isoformat()
    failures = 0
    for lid, url in store.needs_gone_check("kijiji", cutoff, config.kijiji_check_per_cycle):
        if not url:
            continue
        try:
            entity = check("kijiji", url)
        except RateLimited:
            logger.warning("kijiji gone-check rate-limited; stopping for this cycle")
            break
        except AdapterError:
            logger.exception("kijiji gone-check failed for %s", lid)
            failures += 1
            if failures >= 3:
                break
            continue
        failures = 0
        listing = kijiji_to_listing(entity) if entity is not None else None
        if listing is None:
            # removed on Kijiji — or the page now shows something that isn't
            # a room (to_listing drops parking spots / for-sale ads)
            store.mark_gone(lid)
            continue
        store.sync("kijiji ad page", [listing])


def run_cycle(
    config: Config,
    store: Store,
    adapter: SearchAdapter,
    notifier: EmailNotifier,
    logger: logging.Logger,
    fx_fetcher: Callable[[list[str]], dict[str, float]] | None = None,
) -> CycleResult:
    result = CycleResult()
    store.begin_cycle()

    fetched: list = []
    city_by_id: dict[str, str | None] = {}
    # A Kijiji search-level AdapterError already means its own backoff ladder
    # is exhausted (up to ~12.5 min, see kijiji_adapter._BACKOFF) — that's a
    # systemic block on kijiji.ca, not a one-off on that one region. Without
    # this breaker, a blocked run with 20 Kijiji regions could burn the whole
    # 25-min job timeout on backoff alone (2 regions ~= the entire budget)
    # and starve export/publish/email for every source, not just Kijiji's.
    # Same reasoning as the 3-strike breaker on the detail loop below, just
    # applied per source instead of per listing — but daft is deliberately
    # exempt: its searches are independent per-city HTTP calls with no such
    # backoff cost, and one city 404ing must not skip the rest (see
    # test_adapter_error_is_isolated).
    blocked_sources: set[str] = set()
    for search in config.searches:
        if search.source in blocked_sources:
            result.searches_failed.append(search.name)
            continue
        try:
            listings = adapter.fetch(search)
        except AdapterError as exc:
            logger.exception("search %r failed: %r", search.name, exc)
            result.searches_failed.append(search.name)
            result.adapter_broken = True
            if search.source != "daft":
                blocked_sources.add(search.source)
            continue
        city = geo.city_of(search.name)
        for l in listings:
            city_by_id[l.id] = city
        fetched.extend(listings)
        store.sync(search.name, listings)

    # finish_cycle (the GONE sweep) is skipped WHOLESALE when any search failed,
    # not just for that search's listings: the shipped schema has no
    # listing<->search table, so "a listing absent from all its searches" (the
    # spec's GONE rule) is unimplementable. We err toward never emitting a false
    # GONE; a sustained scraper stall is covered by the broken-scraper alert.
    if not result.adapter_broken:
        store.finish_cycle(config.gone_after_cycles, confirm_sources=_CONFIRM_GONE_SOURCES)
        _confirm_kijiji_gone(config, store, adapter, logger)

    # 1. persist resolved city + centre distance for every synced listing, in
    #    ONE transaction. Skip a listing whose stored city and centre distance
    #    already match; use the Listing objects from this cycle's fetch rather
    #    than re-reading each row.
    fetched_by_id = {l.id: l for l in fetched}
    geo_updates: dict[str, tuple[str | None, float | None]] = {}
    for lid, city in city_by_id.items():
        src = fetched_by_id.get(lid)
        if src is None:
            continue
        dist = geo.distance_to_centre(src.lat, src.lng, city)
        current = store.get_listing(lid)
        if (
            current is not None
            and current.city == city
            and current.distances_km.get("centre") == dist
        ):
            continue
        geo_updates[lid] = (city, dist)
    if geo_updates:
        store.set_cities_and_distances(geo_updates)

    # 2. detail-fetch cheap, not-yet-enriched candidates (enriches the DB
    #    regardless of whether publishing is configured)
    consecutive_failures = 0
    todo: list[tuple[str, bool]] = [
        (lid, False)
        for lid in store.needs_detail(config.detail_price_cap, config.detail_max_per_cycle)
    ]
    # Plus daft listings that lost / never had coordinates (the search results
    # often omit `point`; the detail page has it). "coords_only": they are
    # already enriched, so only the coordinates are taken from the page — the
    # rest of their detail is left exactly as it is.
    queued = {lid for lid, _ in todo}
    todo += [
        (lid, True) for lid in store.needs_coords(config.coords_max_per_cycle)
        if lid not in queued
    ]
    for lid, coords_only in todo:
        listing = store.get_listing(lid)
        url = (listing.url if listing else "") or ""
        src = listing.source if listing else "daft"
        # daft's detail() wants a path relative to its own base; every other
        # source's detail() takes the listing's full URL, which this leaves
        # untouched since it never starts with _DAFT_BASE.
        path = url[len(_DAFT_BASE):] if url.startswith(_DAFT_BASE) else url
        if not path:
            logger.warning("no url for listing %s; skipping detail fetch", lid)
            continue
        try:
            detail = adapter.detail(path)
        # rate limiting surfaces as AdapterError here (see adapter._with_backoff);
        # the 3-strike breaker below handles a sustained block.
        except AdapterError:
            logger.exception("detail fetch failed for %s", lid)
            consecutive_failures += 1
            if consecutive_failures >= 3:
                # A systemic Cloudflare block is not a per-listing problem, and
                # each AdapterError has already burned the full backoff ladder
                # (~750s). Stop before the loop overruns the cycle cadence.
                logger.warning(
                    "detail loop: 3 consecutive failures, stopping this cycle"
                )
                break
            continue
        consecutive_failures = 0
        if detail is None:
            # Delisted between the fetch that surfaced it and now. Mark it
            # enriched-with-nothing so needs_detail stops returning it; the
            # active/gone sweep drops it from listings.json within
            # gone_after_cycles.
            logger.info("listing %s has no detail page (delisted); skipping", lid)
            if coords_only:
                store.apply_coords(lid, None, None)   # don't wipe what it already has
            else:
                store.apply_detail(lid, {})
            continue
        parse_fn = parse_detail if src == "daft" else parse_kijiji_detail
        fields = parse_fn(detail)
        if not coords_only:
            store.apply_detail(lid, fields)
        if src == "daft":
            lat, lng = fields.get("lat"), fields.get("lng")
            store.apply_coords(lid, lat, lng)
            if lat is not None and listing is not None and listing.city:
                dist = geo.distance_to_centre(lat, lng, listing.city)
                if dist is not None:
                    store.set_cities_and_distances({lid: (listing.city, dist)})

    # 3. export listings.json (+ events.json) and commit them (publish only)
    result.publish_ok = export_and_publish(config, store, logger, fx_fetcher)

    # The email is deliberately narrower than the dashboard: on top of every
    # configured filter it also honours email.max_price (the dashboard shows
    # every price; the digest stays focused on affordable rooms). That cap is
    # authored in EUR, so comparing it against a listing in another currency
    # (e.g. Kijiji's CAD) would silently be wrong. Rather than let non-EUR
    # listings through uncapped — which is exactly what flooded a single
    # digest with ~700 rows the first time Kijiji's 19 regions were added,
    # since every one of them was "NEW" on that first sync — every currency
    # but EUR is excluded from the digest entirely until it has its own
    # configured threshold. GONE events are unaffected (they bypass this set
    # below regardless of source).
    email_filters = dict(config.filters)
    if config.email_max_price is not None:
        email_filters["max_price"] = config.email_max_price
    eur_fetched = [l for l in fetched if l.currency == "EUR"]
    allowed_ids = {l.id for l in filters.apply(eur_fetched, email_filters)}

    # CAD (Kijiji): its own cap, both narrower and stricter than the EUR path
    # above. A city outside config.email_cad_cities is dropped outright (not
    # kept, as within_distance would for an unconfigured EUR city) — the
    # point of this list is a short, deliberately narrow digest, not "every
    # Kijiji city until it earns a limit". Off by default (email_max_price_cad
    # is None) so this never resurrects the ~700-row flood above.
    if config.email_max_price_cad is not None and config.email_cad_cities:
        for l in fetched:
            if l.currency != "CAD":
                continue
            if l.price_native is None or not (0 < l.price_native <= config.email_max_price_cad):
                continue
            # l.city / l.distances_km are empty on the raw fetch (Kijiji's
            # to_listing() leaves city None — step 1 above is what resolves
            # and persists it); read the enriched copy back from the store.
            stored = store.get_listing(l.id)
            city = stored.city if stored else None
            if city not in config.email_cad_cities:
                continue
            dist = stored.distances_km.get("centre") if stored else None
            limit = config.email_distance_km.get(city)
            if dist is None or limit is None or dist > limit:
                continue
            allowed_ids.add(l.id)
    min_types = set(config.notify.min_event_types)

    to_send: list[tuple] = []
    for event in store.pending_events():
        if event.type not in min_types:
            continue
        if event.type != "GONE" and event.listing_id not in allowed_ids:
            continue
        listing = store.get_listing(event.listing_id)
        if listing is None:
            continue
        to_send.append((event, listing))

    # 4. curate: drop what is too far from its city centre, sort price-asc
    #    then newest-first.
    if to_send:
        kept = {
            l.id
            for l in filters.within_distance(
                [l for _, l in to_send], config.email_distance_km
            )
        }
        to_send = [(e, l) for (e, l) in to_send if l.id in kept]
        to_send.sort(
            key=lambda p: (p[1].price_eur, _date_desc_key(p[1].first_published))
        )

    # 4b. watchlist: any change on a room the user is watching (♥ on the
    #     dashboard), regardless of the price / distance / min_event_types
    #     filters — this is the "the room I liked is available again" signal.
    watch_send: list[tuple] = []
    watched = fetch_watchlist(config.watchlist_api, config.watchlist_key)
    if watched:
        _WATCH_TYPES = {"NEW", "PRICE_DROP", "PRICE_UP", "BACK", "GONE"}
        in_normal = {l.id for _, l in to_send}
        for event in store.pending_events():
            if (
                event.listing_id not in watched
                or event.type not in _WATCH_TYPES
                or event.listing_id in in_normal
            ):
                continue
            listing = store.get_listing(event.listing_id)
            if listing is not None:
                watch_send.append((event, listing))
        watch_send.sort(
            key=lambda p: (p[1].price_eur, _date_desc_key(p[1].first_published))
        )

    sent_ids: list[int] = []
    if to_send or watch_send:
        try:
            notifier.send_digest(to_send, watchlist_items=watch_send)
        except Exception:
            logger.exception("send_digest failed; events stay pending")
            raise
        sent_ids = [e.id for e, _ in to_send] + [e.id for e, _ in watch_send]
        result.events_sent = len(to_send) + len(watch_send)

    # Resolve every pending event whose listing was part of this cycle's fetched
    # set: it was either sent above or intentionally dropped (wrong type, filter,
    # or distance). Leaving the dropped ones pending would flood a later email
    # when a filter/distance/min_event_types setting is widened. Events whose
    # listing was not seen this cycle stay pending — including GONE, whose
    # listing is by definition absent from seen_this_cycle().
    seen = store.seen_this_cycle()
    sent_set = set(sent_ids)
    suppressed_ids = [
        ev.id
        for ev in store.pending_events()
        if ev.id not in sent_set and ev.listing_id in seen
    ]
    store.mark_notified(sent_ids + suppressed_ids)

    # 5. once a day, commit a plain-SQL dump of the DB somewhere durable (the
    #    live DB is laptop-only and not in git). Never fails the cycle.
    if config.backup is not None:
        try:
            p = config.backup.sql_path
            stale = (not os.path.exists(p)) or (
                time.time() - os.path.getmtime(p)
                > config.backup.every_hours * 3600
            )
            if stale:
                store.dump_sql(p)
                rel = os.path.relpath(p, config.backup.repo_dir).replace(os.sep, "/")
                now = datetime.now(timezone.utc)
                export.git_publish(
                    config.backup.repo_dir,
                    [rel],
                    f"backup: db dump {now:%Y-%m-%d}",
                    config.backup.git_push,
                )
        except Exception:
            logger.exception("db backup failed (non-fatal)")

    # 6. archive listings that have been closed a while (an append-only
    #    quarterly .jsonl.gz next to the DB) and blank their raw payload.
    #    Never fails the cycle.
    if config.archive is not None:
        try:
            n = archive_closed(store, config.archive.dir, config.archive.after_days)
            if n:
                logger.info("archived %d closed listing(s) to %s", n, config.archive.dir)
        except Exception:
            logger.exception("archive failed (non-fatal)")

    # 7. delete the rows of listings archived and closed long ago, so the DB
    #    (and the db-state branch, capped at 100 MB per file) stops growing
    #    with every listing ever seen. ♥ favourites are kept; when the
    #    watchlist can't be read, nothing is deleted. Never fails the cycle.
    if config.archive is not None and config.archive.purge_after_days is not None:
        try:
            stale = store.purge_candidates(config.archive.purge_after_days)
            if stale:
                watched = fetch_watchlist_strict(config.watchlist_api, config.watchlist_key)
                if watched is None:
                    logger.warning(
                        "watchlist unreachable; not purging %d archived listing(s)",
                        len(stale),
                    )
                else:
                    n = store.delete_listings([i for i in stale if i not in watched])
                    logger.info("purged %d archived listing(s)", n)
        except Exception:
            logger.exception("purge failed (non-fatal)")

    return result


_ALERT_THROTTLE_SECONDS = 6 * 3600


def loop(
    config: Config,
    store: Store,
    adapter: SearchAdapter,
    notifier: EmailNotifier,
    logger: logging.Logger,
    *,
    heartbeat_path: str | None = None,
    sleeper=time.sleep,
    clock=time.monotonic,
    max_cycles: int | None = None,
    fx_fetcher: Callable[[list[str]], dict[str, float]] | None = None,
) -> None:
    last_alert: float | None = None
    last_publish_alert: float | None = None
    publish_failures = 0
    cycles = 0
    while max_cycles is None or cycles < max_cycles:
        cycles += 1
        try:
            result = run_cycle(config, store, adapter, notifier, logger, fx_fetcher)
            if result.adapter_broken:
                now = clock()
                if last_alert is None or now - last_alert >= _ALERT_THROTTLE_SECONDS:
                    notifier.send_alert(
                        "scraper may be broken",
                        "Failed searches: " + ", ".join(result.searches_failed),
                    )
                    last_alert = now
            if result.publish_ok is True:
                publish_failures = 0
            elif result.publish_ok is False:
                publish_failures += 1
                if publish_failures >= 3:
                    now = clock()
                    if (
                        last_publish_alert is None
                        or now - last_publish_alert >= _ALERT_THROTTLE_SECONDS
                    ):
                        notifier.send_alert(
                            "rentals publish failing",
                            f"{publish_failures} consecutive export/publish "
                            "failures; the dashboard listings.json is not "
                            "updating (check the git checkout / remote).",
                        )
                        last_publish_alert = now
        except Exception:
            logger.exception("run_cycle raised; continuing after sleep")
        finally:
            # Tear the adapter's browser down between cycles so a hung Chromium
            # never persists; the next run_cycle lazily recreates it.
            close = getattr(adapter, "close", None)
            if callable(close):
                close()

        if heartbeat_path:
            Path(heartbeat_path).write_text(
                datetime.now(timezone.utc).isoformat(), encoding="utf-8"
            )
        sleeper(config.interval_minutes * 60)
